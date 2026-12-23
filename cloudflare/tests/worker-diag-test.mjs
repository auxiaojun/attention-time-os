// Run: node tests/worker-diag-test.mjs  (Node 18+, mock D1)
// Gate diagnostics (agent v0.2.8): heartbeat diag is stored as JSON on
// the device row (self-healing ALTER), /parent/status returns it parsed,
// invalid/oversized/absent diag never fails the heartbeat.
import { createHash } from "node:crypto";
const { default: worker } = await import("/home/hatch/workspace/attention-time-os/windows-phase1/cloudflare/src/index.ts");

const sha256 = (s) => createHash("sha256").update(s).digest("hex");
const PARENT = "parent-secret", DEVICE = "device-secret";
const parentHash = sha256(PARENT), deviceHash = sha256(DEVICE);
let hasDiagColumn = false;
let storedDiag = null;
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
            if (sql.includes("FROM family_settings")) return { charlie_username: "charl", parent_usernames: '["xiaoj"]' };
            if (sql.includes("FROM daily_pool")) return { base_minutes: 90, locked: 0 };
            if (sql.includes("FROM pool_adjustments")) return { s: 0 };
            if (sql.includes("FROM usage_events")) return { s: 0 };
            if (sql.includes("FROM leases")) return null;
            return null;
          },
          async run() {
            if (sql.includes("ALTER TABLE devices ADD COLUMN diag")) { hasDiagColumn = true; return { meta: {} }; }
            if (sql.includes("ALTER TABLE devices ADD COLUMN agent_version")) return { meta: {} };
            if (sql.includes("UPDATE devices SET diag")) {
              if (!hasDiagColumn) throw new Error("no such column: diag");
              storedDiag = args[0]; return { meta: {} };
            }
            if (sql.includes("INSERT INTO leases")) { leaseSeq += 1; return { meta: { last_row_id: leaseSeq } }; }
            return { meta: {} };
          },
          async all() {
            if (sql.includes("FROM devices")) {
              if (sql.includes("diag")) {
                if (!hasDiagColumn) throw new Error("no such column: diag");
                return { results: [{ device_id: "win-1", platform: "windows", label: "L", last_seen_at: 123, agent_version: "0.2.8", diag: storedDiag }] };
              }
              return { results: [{ device_id: "win-1", platform: "windows", label: "L", last_seen_at: 123, agent_version: "0.2.8" }] };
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
const hb = (diag) => call("/heartbeat", { method: "POST", token: DEVICE,
  body: { device_id: "win-1", used_seconds: 0, display_on: true, monotonic_ms: 1000, lease_id: null, agent_version: "0.2.8", ...(diag === undefined ? {} : { diag }) } });

let r = await call("/parent/status", { parentToken: PARENT });
assert("status before diag column: diag null", r.status === 200 && r.data.devices[0].diag === null);

const diag = { console_username: "charl", session_flags: 0, workstation_locked: true, display_on: false, is_charlie: true };
r = await hb(diag);
assert("heartbeat with diag -> 200", r.status === 200 && r.data.ok === true);
assert("diag column self-healed", hasDiagColumn === true);
assert("diag stored as JSON", JSON.parse(storedDiag).console_username === "charl");
r = await call("/parent/status", { parentToken: PARENT });
assert("status returns parsed diag", r.data.devices[0].diag.session_flags === 0
  && r.data.devices[0].diag.workstation_locked === true);

r = await hb(undefined);
assert("heartbeat without diag -> 200, stored unchanged", r.status === 200
  && JSON.parse(storedDiag).console_username === "charl");

for (const bad of ["text", 123, null, [1, 2], { blob: "x".repeat(3000) }]) {
  r = await hb(bad);
  assert(`invalid diag ${typeof bad} ignored, heartbeat 200`, r.status === 200
    && JSON.parse(storedDiag).console_username === "charl");
}
