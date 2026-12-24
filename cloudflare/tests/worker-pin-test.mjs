// Run: node tests/worker-pin-test.mjs  (Node 18+, no wrangler needed; uses a mock D1)
// End-to-end test of the actual Worker code (src/index.ts) with a tiny
// in-memory mock D1. Verifies: change-pin validation/auth, PBKDF2 output,
// heartbeat carries the PIN hash, /parent/status does NOT.
import { createHash } from "node:crypto";
const { default: worker } = await import("/home/hatch/workspace/attention-time-os/windows-phase1/cloudflare/src/index.ts");

const sha256 = (s) => createHash("sha256").update(s).digest("hex");
const PARENT = "parent-secret", DEVICE = "device-secret";
const parentHash = sha256(PARENT), deviceHash = sha256(DEVICE);
let pinStore = null;
const actions = [];
let leaseSeq = 0;
const db = {
  prepare(sql) {
    const stmt = {
      bind(...args) {
        const self = this;
        return {
          async first() {
            if (sql.includes("FROM families")) return args[0] === parentHash ? { "1": 1 } : null;
            if (sql.includes("FROM devices")) return (args[0] === "win-1" && args[1] === deviceHash) ? { "1": 1 } : null;
            if (sql.includes("FROM pin_settings")) return pinStore;
            if (sql.includes("FROM family_settings")) return { charlie_username: "charlie", parent_usernames: '["xiaojun"]' };
            if (sql.includes("FROM daily_pool")) return { base_minutes: 90, locked: 0 };
            if (sql.includes("FROM pool_adjustments")) return { s: 0 };
            if (sql.includes("FROM usage_events")) return { s: 0 };
            if (sql.includes("FROM leases")) return null;
            return null;
          },
          async run() {
            if (sql.includes("INSERT INTO pin_settings")) { pinStore = { pin_salt_hex: args[0], pin_hash_hex: args[1], updated_at: args[2] }; return { meta: {} }; }
            if (sql.includes("INSERT INTO parent_actions")) { actions.push(args[1]); return { meta: {} }; }
            if (sql.includes("INSERT INTO leases")) { leaseSeq += 1; return { meta: { last_row_id: leaseSeq } }; }
            return { meta: {} };
          },
          async all() { return { results: [] }; },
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

let r = await call("/parent/change-pin", { method: "POST", body: { pin: "2222" } });
assert("change-pin without token -> 401", r.status === 401);
r = await call("/parent/change-pin", { method: "POST", parentToken: PARENT, body: { pin: "123" } });
assert("change-pin 3-digit -> 400", r.status === 400 && /4-8 digits/.test(r.data.error));
r = await call("/parent/change-pin", { method: "POST", parentToken: PARENT, body: { pin: "12a4" } });
assert("change-pin non-digit -> 400", r.status === 400);
r = await call("/parent/change-pin", { method: "POST", parentToken: PARENT, body: { pin: "2222" } });
assert("change-pin 2222 -> 200 ok", r.status === 200 && r.data.ok === true);
assert("parent_actions logged change_pin", actions.includes("change_pin"));

r = await call("/heartbeat", { method: "POST", token: DEVICE, body: { device_id: "win-1", used_seconds: 0, display_on: true, monotonic_ms: 1, lease_id: null } });
assert("heartbeat 200", r.status === 200 && r.data.ok === true);
const s = r.data.settings;
assert("heartbeat settings carry pin hash", typeof s.pin_salt_hex === "string" && s.pin_salt_hex.length === 32 && typeof s.pin_hash_hex === "string" && s.pin_hash_hex.length === 64);
assert("heartbeat settings still carry usernames", s.charlie_username === "charlie");
// Verify the Worker-computed hash independently with WebCrypto.
const key = await crypto.subtle.importKey("raw", new TextEncoder().encode("2222"), "PBKDF2", false, ["deriveBits"]);
const saltBytes = new Uint8Array(s.pin_salt_hex.match(/../g).map(h => parseInt(h, 16)));
const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", salt: saltBytes, iterations: 200000, hash: "SHA-256" }, key, 256);
const recomputed = [...new Uint8Array(bits)].map(b => b.toString(16).padStart(2, "0")).join("");
assert("worker hash == independent PBKDF2('2222')", recomputed === s.pin_hash_hex);

r = await call("/parent/status", { parentToken: PARENT });
assert("parent/status 200", r.status === 200 && r.data.ok === true);
assert("parent/status settings have NO pin hash", !("pin_salt_hex" in r.data.settings) && !("pin_hash_hex" in r.data.settings));
r = await call("/pool?device_id=win-1", { token: DEVICE });
assert("pool settings carry pin hash (device auth)", r.status === 200 && typeof r.data.settings.pin_hash_hex === "string");

const oldHash = s.pin_hash_hex;
r = await call("/parent/change-pin", { method: "POST", parentToken: PARENT, body: { pin: "3333" } });
assert("second change-pin 3333 -> 200", r.status === 200);
r = await call("/heartbeat", { method: "POST", token: DEVICE, body: { device_id: "win-1", used_seconds: 0, display_on: true, monotonic_ms: 2, lease_id: null } });
assert("heartbeat after 2nd change carries NEW hash", r.data.settings.pin_hash_hex !== oldHash);
console.log("worker-pin-test done");
