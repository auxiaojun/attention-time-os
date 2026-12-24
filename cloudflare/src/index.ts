// Attention Time OS — Cloudflare Worker (Phase 1: Windows)
// Shared daily pool + per-device leases + parent actions. D1-backed.
// Auth: parent token -> X-Parent-Token header (sha256 compared to families.parent_token_hash)
//       device token -> X-Device-Token header (sha256 compared to devices.device_token_hash)
// No token is ever logged or committed. Set tokens with the setup script
// (see cloudflare/README.md) — they are stored hashed in D1 only.
//
// Parent PIN change (POST /parent/change-pin): the PIN itself is never
// stored or logged — only its PBKDF2 salt+hash (same parameters as the
// agent's core.hash_pin), kept in the pin_settings table and pushed to
// the device in the heartbeat settings. The panel never receives the
// hash (GET /parent/status returns usernames only).
//
// Pause (POST /parent/pause {paused: bool}): stops metering only — the
// computer stays usable, this is NOT a lock. Per-day, stored in the
// pause_state table keyed by NY date; a new day starts unpaused.
// /pool, /heartbeat and /parent/status all report paused for the
// current date; the agent adopts it on its next heartbeat (~60 s) and
// keeps its last-known value while offline.
//
// Time rules (confirmed 2026-12-06):
// - Pool day is America/New_York calendar date, reset at midnight NY time.
// - Default base: Mon-Fri 90 min, Sat-Sun 180 min (admin-adjustable in D1).
// - A device may only spend while holding a lease; lease size is 30 min
//   (LEASE_MINUTES) or the remaining pool, whichever is smaller.
// - Heartbeat renews the lease every 60 s while online and reports usage;
//   usage is the single source of truth for the shared balance.
// - The server NEVER trusts the device's wall clock for billing:
//   it uses its own clock for expiry, and the device reports monotonic ms
//   (GetTickCount64) only as an audit field.

export interface Env {
  DB: D1Database;
  WEEKDAY_LIMIT_MINUTES?: string;
  WEEKEND_LIMIT_MINUTES?: string;
  LEASE_MINUTES?: string;
  HEARTBEAT_INTERVAL_SECONDS?: string;
}

const NY = "America/New_York";

function todayNY(now = new Date()): string {
  // en-CA gives YYYY-MM-DD.
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: NY, year: "numeric", month: "2-digit", day: "2-digit",
  }).format(now);
}

function isWeekendNY(now = new Date()): boolean {
  const dow = new Intl.DateTimeFormat("en-US", { timeZone: NY, weekday: "short" }).format(now);
  return dow === "Sat" || dow === "Sun";
}

async function sha256Hex(s: string): Promise<string> {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// ---- Parent PIN ----
// PINs are 4–8 ASCII digits. The Worker hashes a new PIN with
// PBKDF2-HMAC-SHA256, 200_000 iterations, 16-byte random salt — byte-for-byte
// the same as the Windows agent's core.hash_pin (verified against Python's
// hashlib), so the agent's verify_pin accepts the Worker-computed hash.
const PIN_RE = /^\d{4,8}$/;

async function hashPin(pin: string, salt: Uint8Array): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(pin), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt: salt.buffer.slice(salt.byteOffset, salt.byteOffset + salt.byteLength), iterations: 200000, hash: "SHA-256" },
    key, 256);
  return [...new Uint8Array(bits)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

interface PinSettings {
  pin_salt_hex: string;
  pin_hash_hex: string;
}

async function getPin(env: Env): Promise<PinSettings | null> {
  try {
    const row = await env.DB.prepare(
      "SELECT pin_salt_hex, pin_hash_hex, updated_at FROM pin_settings WHERE family_id = 'family-1'",
    ).first<{ pin_salt_hex: string; pin_hash_hex: string; updated_at: number }>();
    if (!row || !row.pin_salt_hex || !row.pin_hash_hex) return null;
    // Only downlink PIN hash shortly after a panel change (1h window),
    // not on every heartbeat forever (offline-bruteforce surface).
    const age = Math.floor(Date.now() / 1000) - (row.updated_at || 0);
    if (age < 0 || age > 7 * 86400) return null;
    return { pin_salt_hex: row.pin_salt_hex, pin_hash_hex: row.pin_hash_hex };
  } catch {
    // Table does not exist yet on a database created before PIN change.
    return null;
  }
}

async function savePin(env: Env, pin: PinSettings, nowSec: number): Promise<void> {
  // Self-healing: create the table if this database predates PIN change,
  // so change-pin works even before the schema migration is applied.
  await env.DB.prepare(
    "CREATE TABLE IF NOT EXISTS pin_settings (family_id TEXT PRIMARY KEY, pin_salt_hex TEXT NOT NULL, pin_hash_hex TEXT NOT NULL, updated_at INTEGER NOT NULL)",
  ).run();
  await env.DB.prepare(
    "INSERT INTO pin_settings (family_id, pin_salt_hex, pin_hash_hex, updated_at) VALUES ('family-1', ?, ?, ?) " +
    "ON CONFLICT(family_id) DO UPDATE SET pin_salt_hex = excluded.pin_salt_hex, pin_hash_hex = excluded.pin_hash_hex, updated_at = excluded.updated_at",
  ).bind(pin.pin_salt_hex, pin.pin_hash_hex, nowSec).run();
}

// ---- Pause ----
// Per-day pause flag: parent-only, stored in pause_state keyed by NY
// date. A row exists only after the parent pauses that day; absence
// means unpaused, and a new date therefore always starts unpaused — a
// pause can never leak into tomorrow. Same self-healing pattern as
// pin_settings: the table is created on first use, so a live database
// created before Pause works without a manual migration (running
// schema.sql once is still the supported migration path).
async function getPaused(env: Env, date: string): Promise<boolean> {
  try {
    // Per-day pause OR permanent stop (date='*', user 2026-12-24:
    // 彻底停止 until manually restarted, survives midnight).
    const row = await env.DB.prepare(
      "SELECT MAX(paused) AS paused FROM pause_state WHERE date = ? OR date = '*'",
    ).bind(date).first<{ paused: number | null }>();
    return row !== null && row.paused === 1;
  } catch {
    // Table does not exist yet on a database created before Pause.
    return false;
  }
}

async function setPaused(env: Env, date: string, paused: boolean, nowSec: number): Promise<void> {
  await env.DB.prepare(
    "CREATE TABLE IF NOT EXISTS pause_state (date TEXT PRIMARY KEY, paused INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
  ).run();
  await env.DB.prepare(
    "INSERT INTO pause_state (date, paused, updated_at) VALUES (?, ?, ?) " +
    "ON CONFLICT(date) DO UPDATE SET paused = excluded.paused, updated_at = excluded.updated_at",
  ).bind(date, paused ? 1 : 0, nowSec).run();
}

// ---- Agent version (2026-12-06) ----
// The Windows agent sends agent_version on every heartbeat
// (version.py APP_VERSION, single source of truth). The Worker stores
// it on the devices row so the parent panel can show which build is
// actually running on the laptop ("笔记本版本 vX.Y.Z"); a device that
// never reported one (old exe) shows "未知（旧版）". This is telemetry
// only: a missing/invalid version never fails the heartbeat, and the
// column is added self-healing (ALTER on first use) so a live database
// created before v0.2.0 works without a manual migration — running
// schema.sql once is still the supported migration path.
const VERSION_RE = /^\d+\.\d+\.\d+$/;

async function recordDeviceVersion(env: Env, deviceId: string,
                                   version: unknown, nowSec: number): Promise<void> {
  if (typeof version !== "string" || !VERSION_RE.test(version) || version.length > 32) return;
  try {
    await env.DB.prepare(
      "UPDATE devices SET agent_version = ?, last_seen_at = ? WHERE device_id = ?",
    ).bind(version, nowSec, deviceId).run();
  } catch {
    try {
      await env.DB.prepare(
        "ALTER TABLE devices ADD COLUMN agent_version TEXT",
      ).run();
      await env.DB.prepare(
        "UPDATE devices SET agent_version = ?, last_seen_at = ? WHERE device_id = ?",
      ).bind(version, nowSec, deviceId).run();
    } catch {
      // Telemetry must never break the heartbeat: give up silently.
      // The panel then shows "未知（旧版）" for this device.
    }
  }
}

// ---- Gate diagnostics (2026-12-23, agent v0.2.8) ----
// The agent reports what its metering gates see on every heartbeat
// (console username, raw SessionFlags, display report state, ...)
// after the installed countdown froze in Charlie's session and code
// reading could not distinguish which gate was closed. Stored as
// JSON on the device row, returned by /parent/status. Telemetry
// only: invalid/oversized diag never fails the heartbeat; the column
// is added self-healing like agent_version.
async function recordDeviceDiag(env: Env, deviceId: string,
                                diag: unknown, nowSec: number): Promise<void> {
  if (!diag || typeof diag !== "object" || Array.isArray(diag)) return;
  let text: string;
  try {
    text = JSON.stringify(diag);
  } catch {
    return;
  }
  if (text.length > 2000) return;
  try {
    await env.DB.prepare(
      "UPDATE devices SET diag = ?, last_seen_at = ? WHERE device_id = ?",
    ).bind(text, nowSec, deviceId).run();
  } catch {
    try {
      await env.DB.prepare(
        "ALTER TABLE devices ADD COLUMN diag TEXT",
      ).run();
      await env.DB.prepare(
        "UPDATE devices SET diag = ?, last_seen_at = ? WHERE device_id = ?",
      ).bind(text, nowSec, deviceId).run();
    } catch {
      // Telemetry must never break the heartbeat.
    }
  }
}

async function listDevices(env: Env): Promise<Array<{ device_id: string; platform: string; label: string | null; last_seen_at: number | null; agent_version: string | null; diag: unknown }>> {
  const parseDiag = (raw: unknown): unknown => {
    if (typeof raw !== "string" || !raw) return null;
    try { return JSON.parse(raw); } catch { return null; }
  };
  try {
    const rows = await env.DB.prepare(
      "SELECT device_id, platform, label, last_seen_at, agent_version, diag FROM devices ORDER BY device_id",
    ).all();
    return ((rows.results ?? []) as Array<{ device_id: string; platform: string; label: string | null; last_seen_at: number | null; agent_version: string | null; diag: string | null }>).map(
      (r) => ({ ...r, diag: parseDiag(r.diag) }));
  } catch {
    // Database predates the diag/agent_version columns: fall back.
    try {
      const rows = await env.DB.prepare(
        "SELECT device_id, platform, label, last_seen_at, agent_version FROM devices ORDER BY device_id",
      ).all();
      return ((rows.results ?? []) as Array<{ device_id: string; platform: string; label: string | null; last_seen_at: number | null; agent_version: string | null }>).map(
        (r) => ({ ...r, diag: null }));
    } catch {
      const rows = await env.DB.prepare(
        "SELECT device_id, platform, label, last_seen_at FROM devices ORDER BY device_id",
      ).all();
      return ((rows.results ?? []) as Array<{ device_id: string; platform: string; label: string | null; last_seen_at: number | null }>).map(
        (r) => ({ ...r, agent_version: null, diag: null }));
    }
  }
}

// Settings payload sent to the DEVICE (heartbeat / pool). Includes the PIN
// salt+hash when the panel has set one — the agent needs it to verify the
// parent PIN. Never used for the panel: /parent/status returns usernames only.
async function deviceSettings(env: Env): Promise<UsernameSettings & Partial<PinSettings>> {
  const s = await getSettings(env);
  const pin = await getPin(env);
  return pin ? { ...s, ...pin } : s;
}

// CORS: the parent panel is served from vercel.app and calls this
// Worker cross-origin with X-Parent-Token; without preflight +
// allow headers the browser blocks every panel request silently
// (login button "does nothing", found live 2026-12-23).
const CORS_HEADERS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "GET, POST, OPTIONS",
  "access-control-allow-headers": "X-Parent-Token, X-Device-Token, Content-Type",
};

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json", ...CORS_HEADERS },
  });
}
function err(message: string, status = 400): Response {
  return json({ ok: false, error: message }, status);
}

async function requireParent(env: Env, req: Request): Promise<boolean> {
  const token = req.headers.get("X-Parent-Token");
  if (!token) return false;
  const row = await env.DB.prepare(
    "SELECT 1 FROM families WHERE parent_token_hash = ? LIMIT 1",
  ).bind(await sha256Hex(token)).first();
  return row !== null;
}

async function requireDevice(env: Env, req: Request, deviceId: string): Promise<boolean> {
  const token = req.headers.get("X-Device-Token");
  if (!token || !deviceId) return false;
  const row = await env.DB.prepare(
    "SELECT 1 FROM devices WHERE device_id = ? AND device_token_hash = ? LIMIT 1",
  ).bind(deviceId, await sha256Hex(token)).first();
  return row !== null;
}

// ---- Configurable usernames ----
// Usernames are NOT fixed at install time: the installer only supplies
// initial values. The parent panel edits family_settings, and the agent
// picks the new mapping up on its next heartbeat (~60 s, no reinstall).
// The shared pool is family-level, so a username change never resets it.
interface UsernameSettings {
  charlie_username: string;
  parent_usernames: string[];
}

const USERNAME_RE = /^[^\/\\:\*\?"<>\|\x00-\x1F]{1,64}$/;

function normalizeUsername(v: unknown): string | null {
  if (typeof v !== "string") return null;
  const s = v.trim();
  return USERNAME_RE.test(s) ? s : null;
}

function parseParentUsernames(v: unknown): string[] | null {
  // Accept a JSON array or a comma-separated string (panel sends an array;
  // the comma form is accepted so a curl/SQL user is not locked out).
  let raw: unknown[] | null = null;
  if (Array.isArray(v)) raw = v;
  else if (typeof v === "string") raw = v.split(",");
  else return null;
  if (raw.length === 0 || raw.length > 4) return null;
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    const n = normalizeUsername(item);
    if (n === null) return null;
    const key = n.toLowerCase();
    if (!seen.has(key)) { seen.add(key); out.push(n); }
  }
  if (out.length === 0) return null;
  return out;
}

async function getSettings(env: Env): Promise<UsernameSettings> {
  const row = await env.DB.prepare(
    "SELECT charlie_username, parent_usernames FROM family_settings WHERE family_id = 'family-1'",
  ).first<{ charlie_username: string; parent_usernames: string }>();
  if (!row) return { charlie_username: "charlie", parent_usernames: [] };
  let parents: string[] = [];
  try {
    const parsed = JSON.parse(row.parent_usernames ?? "[]");
    if (Array.isArray(parsed)) parents = parsed.filter((x): x is string => typeof x === "string");
  } catch { parents = []; }
  return { charlie_username: row.charlie_username || "charlie", parent_usernames: parents };
}

async function saveSettings(env: Env, s: UsernameSettings, nowSec: number): Promise<void> {
  await env.DB.prepare(
    "INSERT INTO family_settings (family_id, charlie_username, parent_usernames, updated_at) VALUES ('family-1', ?, ?, ?) " +
    "ON CONFLICT(family_id) DO UPDATE SET charlie_username = excluded.charlie_username, parent_usernames = excluded.parent_usernames, updated_at = excluded.updated_at",
  ).bind(s.charlie_username, JSON.stringify(s.parent_usernames), nowSec).run();
}

function baseMinutes(env: Env, date: string, now = new Date()): number {
  const dow = new Date(date + "T12:00:00Z").getUTCDay();
  const weekend = dow === 0 || dow === 6;
  const fallback = weekend
    ? Number(env.WEEKEND_LIMIT_MINUTES ?? 180)
    : Number(env.WEEKDAY_LIMIT_MINUTES ?? 90);
  return fallback;
}

async function ensurePoolRow(env: Env, date: string, now = new Date()): Promise<void> {
  await env.DB.prepare(
    "INSERT OR IGNORE INTO daily_pool (date, base_minutes, locked, created_at) VALUES (?, ?, 0, ?)",
  ).bind(date, baseMinutes(env, date, now), Math.floor(now.getTime() / 1000)).run();
}

interface PoolState {
  date: string;
  base_seconds: number;
  adjustments_seconds: number;
  consumed_seconds: number;
  remaining_seconds: number;
  locked: boolean;
  // Unix seconds when the current forced lock was set (0 = none/legacy).
  // Lets the agent tell "the lock the parent PIN-unlocked" apart from
  // "a new lock pressed afterwards" (live bug 2026-12-23: PIN
  // suppression swallowed every later panel lock).
  locked_at: number;
  rest_test_at: number;
  reminder_test_at: number;
  emergency_at: number;
  paused: boolean;  // parent paused metering today (computer stays usable)
  stopped: boolean;  // permanent stop until manually restarted
}

async function poolState(env: Env, date: string): Promise<PoolState> {
  await ensurePoolRow(env, date);
  let pool: { base_minutes: number; locked: number; locked_at?: number;
              rest_test_at?: number; reminder_test_at?: number; emergency_at?: number } | null;
  try {
    pool = await env.DB.prepare(
      "SELECT base_minutes, locked, locked_at, rest_test_at, reminder_test_at, emergency_at FROM daily_pool WHERE date = ?",
    ).bind(date).first<{ base_minutes: number; locked: number; locked_at: number; rest_test_at: number; reminder_test_at: number; emergency_at: number }>();
  } catch {
    for (const col of ["locked_at", "rest_test_at", "reminder_test_at", "emergency_at"]) {
      try {
        await env.DB.prepare(
          `ALTER TABLE daily_pool ADD COLUMN ${col} INTEGER DEFAULT 0`,
        ).run();
      } catch { /* column may already exist */ }
    }
    pool = await env.DB.prepare(
      "SELECT base_minutes, locked FROM daily_pool WHERE date = ?",
    ).bind(date).first<{ base_minutes: number; locked: number }>();
  }
  const adj = await env.DB.prepare(
    "SELECT COALESCE(SUM(delta_seconds), 0) AS s FROM pool_adjustments WHERE date = ?",
  ).bind(date).first<{ s: number }>();
  const used = await env.DB.prepare(
    "SELECT COALESCE(SUM(used_seconds), 0) AS s FROM usage_events WHERE date = ?",
  ).bind(date).first<{ s: number }>();
  const base = (pool?.base_minutes ?? 90) * 60;
  const adjustments = adj?.s ?? 0;
  const consumed = used?.s ?? 0;
  const remaining = Math.max(0, base + adjustments - consumed);
  return {
    date, base_seconds: base, adjustments_seconds: adjustments,
    consumed_seconds: consumed, remaining_seconds: remaining,
    locked: (pool?.locked ?? 0) === 1,
    locked_at: pool?.locked_at ?? 0,
    rest_test_at: pool?.rest_test_at ?? 0,
    reminder_test_at: pool?.reminder_test_at ?? 0,
    emergency_at: pool?.emergency_at ?? 0,
    paused: await getPaused(env, date),
    stopped: await getPaused(env, '*'),
  };
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    if (req.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }
    const url = new URL(req.url);
    const path = url.pathname;
    const now = new Date();
    const nowSec = Math.floor(now.getTime() / 1000);
    const date = todayNY(now);  // client date ignored (review 2026-12-24)

    try {
      // ---- GET /pool?device_id=... — device view of the shared pool ----
      if (path === "/pool" && req.method === "GET") {
        const deviceId = url.searchParams.get("device_id") ?? "";
        if (!(await requireDevice(env, req, deviceId))) return err("unauthorized", 401);
        const state = await poolState(env, date);
        const settings = await deviceSettings(env);
        return json({ ok: true, ...state, settings });
      }

      // ---- POST /heartbeat — lease issue/renew + usage report ----
      if (path === "/heartbeat" && req.method === "POST") {
        const body = await req.json() as {
          device_id?: string; used_seconds?: number; display_on?: boolean;
          monotonic_ms?: number; lease_id?: number | null;
          agent_version?: unknown; diag?: unknown;
        };
        const deviceId = body.device_id ?? "";
        if (!(await requireDevice(env, req, deviceId))) return err("unauthorized", 401);
        const used = Math.min(3600, Math.max(0, Math.floor(body.used_seconds ?? 0)));
        const state = await poolState(env, date);
        const leaseMinutes = Number(env.LEASE_MINUTES ?? 30);
        const heartbeatSec = Number(env.HEARTBEAT_INTERVAL_SECONDS ?? 60);

        // 1) Record usage first, so the balance this response returns is fresh.
        //    used_seconds must be >= 0; display_off slices must be reported as 0
        //    by the agent (the server also ignores display_on=false slices).
        if (used > 0) {
          await env.DB.prepare(
            "INSERT INTO usage_events (device_id, date, used_seconds, display_on, monotonic_ms, lease_id, created_at) VALUES (?, ?, ?, 1, ?, ?, ?)",
          ).bind(deviceId, date, used, body.monotonic_ms ?? null, body.lease_id ?? null, nowSec).run();
          await env.DB.prepare(
            "UPDATE leases SET remaining_seconds = MAX(0, remaining_seconds - ?) WHERE id = ?",
          ).bind(used, body.lease_id ?? -1).run();
          await env.DB.prepare(
            "UPDATE devices SET last_seen_at = ? WHERE device_id = ?",
          ).bind(nowSec, deviceId).run();
        }
        const fresh = await poolState(env, date);

        // Agent version (telemetry): record which build is running so
        // the panel can show it. Never affects billing; failures are
        // swallowed inside recordDeviceVersion.
        await recordDeviceVersion(env, deviceId, body.agent_version, nowSec);
        await recordDeviceDiag(env, deviceId, body.diag, nowSec);

        // 2) Lease: reuse a live lease if it still has credit and time left,
        //    otherwise issue a new one capped at remaining pool / lease size.
        //    remaining <= 0 or parent-locked -> lease of 0 (device must lock).
        let leaseId: number | null = null;
        let leaseRemaining = 0;
        let leaseExpiresAt = nowSec;
        if (!fresh.locked && fresh.remaining_seconds > 0) {
          const live = await env.DB.prepare(
            "SELECT id, remaining_seconds, expires_at FROM leases WHERE device_id = ? AND date = ? AND remaining_seconds > 0 AND expires_at > ? ORDER BY id DESC LIMIT 1",
          ).bind(deviceId, date, nowSec).first<{ id: number; remaining_seconds: number; expires_at: number }>();
          if (live) {
            leaseId = live.id;
            // Top up to a full lease on every heartbeat: reusing the
            // draining balance meant the lease hit 0 after ~30 min of
            // continuous use and the agent locked mid-session before
            // the next heartbeat could issue a new lease (live bug
            // 2026-12-24 ~00:30 lock/login loop).
            leaseRemaining = Math.min(leaseMinutes * 60, fresh.remaining_seconds);
            leaseExpiresAt = nowSec + heartbeatSec * 2; // renewed on every heartbeat
            await env.DB.prepare(
              "UPDATE leases SET expires_at = ?, remaining_seconds = ? WHERE id = ?",
            ).bind(leaseExpiresAt, leaseRemaining, leaseId).run();
          } else {
            const grant = Math.min(leaseMinutes * 60, fresh.remaining_seconds);
            leaseExpiresAt = nowSec + heartbeatSec * 2;
            const ins = await env.DB.prepare(
              "INSERT INTO leases (device_id, date, granted_seconds, remaining_seconds, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ).bind(deviceId, date, grant, grant, leaseExpiresAt, nowSec).run();
            leaseId = Number(ins.meta.last_row_id);
            leaseRemaining = grant;
          }
        }
        const settings = await deviceSettings(env);
        return json({
          ok: true, date, remaining_seconds: fresh.remaining_seconds,
          consumed_seconds: fresh.consumed_seconds, locked: fresh.locked,
          locked_at: fresh.locked_at,
          rest_test_at: fresh.rest_test_at,
          reminder_test_at: fresh.reminder_test_at,
          emergency_at: fresh.emergency_at,
          paused: fresh.paused,
          stopped: fresh.stopped,
          lease_id: leaseId, lease_remaining_seconds: leaseRemaining,
          lease_expires_at: leaseExpiresAt,
          server_time_unix: nowSec,
          settings,
        });
      }

      // ---- POST /parent/add-time { date, delta_minutes, reason } ----
      if (path === "/parent/add-time" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const body = await req.json() as { date?: string; delta_minutes?: number; reason?: string };
        const d = todayNY(now);
        const deltaSec = Math.floor((body.delta_minutes ?? 0) * 60);
        if (!Number.isFinite(deltaSec) || deltaSec === 0) return err("delta_minutes must be a non-zero number");
        await ensurePoolRow(env, d);
        await env.DB.prepare(
          "INSERT INTO pool_adjustments (date, delta_seconds, reason, actor, created_at) VALUES (?, ?, ?, 'parent', ?)",
        ).bind(d, deltaSec, body.reason ?? "", nowSec).run();
        await env.DB.prepare(
          "INSERT INTO parent_actions (date, action, detail, actor, created_at) VALUES (?, ?, ?, 'parent', ?)",
        ).bind(d, deltaSec > 0 ? "add_time" : "subtract_time", `${deltaSec / 60} min (${body.reason ?? ""})`, nowSec).run();
        return json({ ok: true, ...(await poolState(env, d)) });
      }

      // ---- POST /parent/lock { date, locked } ----
      if (path === "/parent/lock" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const body = await req.json() as { date?: string; locked?: boolean };
        const d = todayNY(now);
        await ensurePoolRow(env, d);
        await poolState(env, d);  // self-heal locked_at column first
        await env.DB.prepare(
          "UPDATE daily_pool SET locked = ?, locked_at = ? WHERE date = ?")
          .bind(body.locked ? 1 : 0, body.locked ? nowSec : 0, d).run();
        await env.DB.prepare(
          "INSERT INTO parent_actions (date, action, detail, actor, created_at) VALUES (?, ?, ?, 'parent', ?)",
        ).bind(d, body.locked ? "lock" : "unlock", "", nowSec).run();
        return json({ ok: true, ...(await poolState(env, d)) });
      }

      // ---- POST /parent/rest-test {kind: "rest"|"reminder"} ----
      // Parent-triggered test of the forced-rest lock / reminder
      // toast, so the 90-minute rule can be verified in seconds.
      if (path === "/parent/rest-test" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const body = await req.json() as { kind?: string };
        const d = todayNY(now);
        await ensurePoolRow(env, d);
        await poolState(env, d);  // self-heal columns
        const col = body.kind === "reminder"
          ? "reminder_test_at" : "rest_test_at";
        await env.DB.prepare(
          `UPDATE daily_pool SET ${col} = ? WHERE date = ?`)
          .bind(nowSec, d).run();
        return json({ ok: true, kind: body.kind ?? "rest" });
      }

      // ---- POST /parent/emergency-reset ----
      // Remote recovery (user 2026-12-23): stamp emergency_at; the
      // agent clears rest/lock state and kills overlay processes in
      // every session on its next heartbeat (~15 s).
      if (path === "/parent/emergency-reset" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const d = todayNY(now);
        await ensurePoolRow(env, d);
        await poolState(env, d);  // self-heal columns
        await env.DB.prepare(
          "UPDATE daily_pool SET emergency_at = ?, locked = 0, locked_at = 0 WHERE date = ?")
          .bind(nowSec, d).run();
        return json({ ok: true, emergency_at: nowSec });
      }

      // ---- POST /parent/pause { paused } ----
      // Pause = metering stops, computer stays usable. This is NOT a lock:
      // no Win+L, no lock overlay. Per-day: stored in pause_state for the
      // current NY date; a new date has no row and therefore starts
      // unpaused. The agent adopts the flag on its next heartbeat (~60 s);
      // offline it keeps its last-known flag. Remote add-time / lock still
      // work while paused. A machine already locked (balance 0) is NOT
      // unlocked by pausing — pause only freezes the remaining balance.
      if (path === "/parent/pause" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const body = await req.json() as { date?: string; paused?: unknown; stopped?: unknown };
        const d = todayNY(now);
        if (typeof body.stopped === "boolean") {
          await setPaused(env, "*", body.stopped, nowSec);
          return json({ ok: true, ...(await poolState(env, d)) });
        }
        if (typeof body.paused !== "boolean") return err("paused must be a boolean");
        await setPaused(env, d, body.paused, nowSec);
        await env.DB.prepare(
          "INSERT INTO parent_actions (date, action, detail, actor, created_at) VALUES (?, ?, ?, 'parent', ?)",
        ).bind(d, body.paused ? "pause" : "resume", "", nowSec).run();
        return json({ ok: true, ...(await poolState(env, d)) });
      }

      // ---- GET /parent/settings — current username mapping ----
      if (path === "/parent/settings" && req.method === "GET") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        return json({ ok: true, settings: await getSettings(env) });
      }

      // ---- POST /parent/settings { charlie_username, parent_usernames } ----
      // parent_usernames accepts an array or a comma-separated string.
      // Validates both fields; on success the agent picks the new mapping
      // up on its next heartbeat (~60 s) with no reinstall, and the pool
      // is NOT reset (it is family-level, keyed by device_id in usage_events).
      if (path === "/parent/settings" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const body = await req.json() as { charlie_username?: unknown; parent_usernames?: unknown };
        const charlie = normalizeUsername(body.charlie_username);
        const parents = parseParentUsernames(body.parent_usernames);
        if (charlie === null) return err("charlie_username must be a non-empty Windows username (1-64 chars, no / \\ : * ? \" < > |)");
        if (parents === null) return err("parent_usernames must be 1-4 non-empty Windows usernames (array or comma-separated)");
        const settings: UsernameSettings = { charlie_username: charlie, parent_usernames: parents };
        await saveSettings(env, settings, nowSec);
        await env.DB.prepare(
          "INSERT INTO parent_actions (date, action, detail, actor, created_at) VALUES (?, ?, ?, 'parent', ?)",
        ).bind(date, "set_usernames", `charlie=${charlie}; parents=${parents.join(", ")}`, nowSec).run();
        return json({ ok: true, settings });
      }

      // ---- POST /parent/change-pin { pin } ----
      // The PIN itself is never stored or logged — only its PBKDF2
      // salt+hash (same parameters as the agent's core.hash_pin). The
      // agent picks it up on its next heartbeat (~60 s); the old PIN
      // stops working then. No recovery: a forgotten PIN can only be
      // replaced by setting a new one here (while logged into the
      // panel) or by reinstalling (which sets a new install-time PIN).
      if (path === "/parent/change-pin" && req.method === "POST") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const body = await req.json() as { pin?: unknown };
        if (typeof body.pin !== "string" || !PIN_RE.test(body.pin)) return err("pin must be 4-8 digits");
        const salt = crypto.getRandomValues(new Uint8Array(16));
        const saltHex = [...salt].map((b) => b.toString(16).padStart(2, "0")).join("");
        const pinHash = await hashPin(body.pin, salt);
        await savePin(env, { pin_salt_hex: saltHex, pin_hash_hex: pinHash }, nowSec);
        await env.DB.prepare(
          "INSERT INTO parent_actions (date, action, detail, actor, created_at) VALUES (?, ?, ?, 'parent', ?)",
        ).bind(date, "change_pin", "", nowSec).run();
        return json({ ok: true });
      }

      // ---- GET /parent/status?date=... — panel view ----
      if (path === "/parent/status" && req.method === "GET") {
        if (!(await requireParent(env, req))) return err("unauthorized", 401);
        const state = await poolState(env, date);
        const devices = await listDevices(env);
        const perDevice = await env.DB.prepare(
          "SELECT device_id, COALESCE(SUM(used_seconds), 0) AS s FROM usage_events WHERE date = ? GROUP BY device_id",
        ).bind(date).all<{ device_id: string; s: number }>();
        const whitelist = await env.DB.prepare(
          "SELECT device_id, app_id, app_label FROM whitelist ORDER BY device_id, app_id",
        ).all();
        const actions = await env.DB.prepare(
          "SELECT action, detail, created_at FROM parent_actions WHERE date = ? ORDER BY id DESC LIMIT 20",
        ).bind(date).all();
        return json({ ok: true, pool: state, settings: await getSettings(env), devices, per_device: perDevice.results ?? [], whitelist: whitelist.results ?? [], recent_actions: actions.results ?? [] });
      }

      return err("not found", 404);
    } catch (e) {
      return err(`server error: ${e instanceof Error ? e.message : String(e)}`, 500);
    }
  },
};
