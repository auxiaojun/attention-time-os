// Run: node tests/worker-version-test.mjs  (Node 18+, no wrangler needed; uses a mock D1)
// End-to-end test of the actual Worker code (src/index.ts) with a tiny
// in-memory mock D1. Verifies: heartbeat stores agent_version on the
// devices row (self-healing ALTER when the column does not exist yet),
// /parent/status returns it per device, invalid/absent versions are
// ignored (heartbeat still 200), and a database without the column
// falls back to agent_version null ("未知（旧版）" in the panel).
import { createHash } from "node:crypto";
const { default: worker } = await import("/home/hatch/workspace/attention-time-os/windows-phase1/cloudflare/src/index.ts");

const sha256 = (s) => createHash("sha256").update(s).digest("hex");
const PARENT = "parent-secret", DEVICE = "device-secret";
const parentHash = sha256(PARENT), deviceHash = sha256(DEVICE);
let hasColumn = false;   // the mock DB starts WITHOUT agent_version (pre-v0.2.0)
let storedVersion = null;
const actions = [];
let leaseSeq = 0;
const db = {
  prepare(sql) {
    const stmt = {
      bind(...args) {
        return {
          async first() {
            if (sql.includes("FROM families")) return args[0] === parentHash ? { "1": 1 } : null;
            if (sql.includes("FROM devices")) return (args[0] === "win-1" && args[1] === deviceHash) ? { "1": 1 } : null;
            if (sql.includes("FROM pin_settings")) return null;
            if (sql.includes("FROM pause_state")) return null;
            if (sql.includes("FROM family_settings")) return { charlie_username: "charlie", parent_usernames: '["xiaojun"]' };
            if (sql.includes("FROM daily_pool")) return { base_minutes: 90, locked: 0 };
            if (sql.includes("FROM pool_adjustments")) return { s: 0 };
            if (sql.includes("FROM usage_events")) return { s: 0 };
            if (sql.includes("FROM leases")) return null;
            return null;
          },
          async run() {
            if (sql.includes("ALTER TABLE devices ADD COLUMN agent_version")) { hasColumn = true; return { meta: {} }; }
            if (sql.includes("UPDATE devices SET agent_version")) {
              if (!hasColumn) throw new Error("no such column: agent_version");
              storedVersion = args[0]; return { meta: {} };
            }
            if (sql.includes("INSERT INTO parent_actions")) { actions.push(args[1]); return { meta: {} }; }
            if (sql.includes("INSERT INTO leases")) { leaseSeq += 1; return { meta: { last_row_id: leaseSeq } }; }
            return { meta: {} };
          },
          async all() {
            if (sql.includes("FROM devices")) {
              if (sql.includes("agent_version")) {
                if (!hasColumn) throw new Error("no such column: agent_version");
                return { results: [{ device_id: "win-1", platform: "windows", label: "Charlie laptop", last_seen_at: 123, agent_version: storedVersion }] };
              }
              return { results: [{ device_id: "win-1", platform: "windows", label: "Charlie laptop", last_seen_at: 123 }] };
            }
            return { results: [] };
          },
        };
      },
    };
    stmt.run = (...a) => stmt.bind().run(...a);
    stmt.first = (...a) => stmt.bind().first(...a);
    stmt.all = (...a) => stmt.bind().all(...a);
    return stmt;
  },
};
const env = { DB: db };
const call = async (path, { method = "GET", token, parentToken, body } = {}) => {
  const headers = { "Content-Type": "application/json" };
  if (token) headers["X-Device-Token"] = token;
  if (parentToken) headers["X-Parent-Token"] = parentToken;
  const req = new Request("https://w.test" + path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  const res = await worker.fetch(req, env);
  return { status: res.status, data: await res.json() };
};
const assert = (name, cond) => { console.log((cond ? "PASS" : "FAIL") + " " + name); if (!cond) process.exitCode = 1; };

const hb = (version) => call("/heartbeat", { method: "POST", token: DEVICE,
  body: { device_id: "win-1", used_seconds: 0, display_on: true, monotonic_ms: 1000, lease_id: null, ...(version === undefined ? {} : { agent_version: version }) } });

// 1) Status before any heartbeat: DB has no column -> fallback, version null.
let r = await call("/parent/status", { parentToken: PARENT });
assert("status on pre-v0.2.0 DB: devices present, agent_version null", r.status === 200
  && r.data.devices.length === 1 && r.data.devices[0].agent_version === null);

// 2) Heartbeat with a valid version self-heals the column and stores it.
r = await hb("0.2.0");
assert("heartbeat with agent_version 0.2.0 -> 200", r.status === 200 && r.data.ok === true);
assert("column was created by self-healing ALTER", hasColumn === true);
assert("version stored", storedVersion === "0.2.0");
r = await call("/parent/status", { parentToken: PARENT });
assert("status returns agent_version 0.2.0", r.data.devices[0].agent_version === "0.2.0");

// 3) Heartbeat without a version: still 200, stored version unchanged.
r = await hb(undefined);
assert("heartbeat without version -> 200", r.status === 200);
assert("stored version unchanged", storedVersion === "0.2.0");

// 4) Invalid versions are ignored, never fail the heartbeat.
for (const bad of ["abc", "v0.2.0", "0.2", "0.2.0.1", "", 123, null, "9".repeat(40)]) {
  r = await hb(bad);
  assert(`heartbeat with invalid version ${JSON.stringify(bad)} -> 200, stored unchanged`, r.status === 200 && storedVersion === "0.2.0");
}

// 5) A newer version overwrites the old one.
r = await hb("0.2.2");
assert("heartbeat with 0.2.2 overwrites stored version", r.status === 200 && storedVersion === "0.2.2");
r = await call("/parent/status", { parentToken: PARENT });
assert("status returns agent_version 0.2.2", r.data.devices[0].agent_version === "0.2.2");

// 6) Heartbeat without a device token still 401s (version never bypasses auth).
r = await call("/heartbeat", { method: "POST", body: { device_id: "win-1", agent_version: "0.2.0" } });
assert("heartbeat without token -> 401", r.status === 401);
