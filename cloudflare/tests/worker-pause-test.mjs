// Run: node tests/worker-pause-test.mjs  (Node 18+, no wrangler needed; uses a mock D1)
// End-to-end test of the actual Worker code (src/index.ts) with a tiny
// in-memory mock D1. Verifies: POST /parent/pause validation/auth,
// pause_state storage, /parent/status + /pool + /heartbeat reporting
// paused, resume, and pause/resume logging in parent_actions.
import { createHash } from "node:crypto";
const { default: worker } = await import("/home/hatch/workspace/attention-time-os/windows-phase1/cloudflare/src/index.ts");

const sha256 = (s) => createHash("sha256").update(s).digest("hex");
const PARENT = "parent-secret", DEVICE = "device-secret";
const parentHash = sha256(PARENT), deviceHash = sha256(DEVICE);
let pauseStore = null; // { date, paused } | null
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
            if (sql.includes("FROM pause_state")) return pauseStore;
            if (sql.includes("FROM family_settings")) return { charlie_username: "charlie", parent_usernames: '["xiaojun"]' };
            if (sql.includes("FROM daily_pool")) return { base_minutes: 90, locked: 0 };
            if (sql.includes("FROM pool_adjustments")) return { s: 0 };
            if (sql.includes("FROM usage_events")) return { s: 0 };
            if (sql.includes("FROM leases")) return null;
            return null;
          },
          async run() {
            if (sql.includes("INSERT INTO pause_state")) { pauseStore = { date: args[0], paused: args[1] }; return { meta: {} }; }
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

let r = await call("/parent/pause", { method: "POST", body: { paused: true } });
assert("pause without token -> 401", r.status === 401);
r = await call("/parent/pause", { method: "POST", parentToken: PARENT, body: { paused: "yes" } });
assert("pause with non-boolean -> 400", r.status === 400 && /boolean/.test(r.data.error));
r = await call("/parent/pause", { method: "POST", parentToken: PARENT, body: { paused: 1 } });
assert("pause with 1 (not bool) -> 400", r.status === 400);
r = await call("/parent/pause", { method: "POST", parentToken: PARENT, body: {} });
assert("pause with missing paused -> 400", r.status === 400);

r = await call("/parent/status", { parentToken: PARENT });
assert("status before pause: paused false", r.status === 200 && r.data.pool.paused === false);

r = await call("/parent/pause", { method: "POST", parentToken: PARENT, body: { paused: true } });
assert("pause true -> 200 + paused true", r.status === 200 && r.data.paused === true);
assert("pause logged as 'pause'", actions.includes("pause"));

r = await call("/parent/status", { parentToken: PARENT });
assert("status after pause: paused true", r.data.pool.paused === true);
r = await call("/pool?device_id=win-1", { token: DEVICE });
assert("pool reports paused true", r.status === 200 && r.data.paused === true);
r = await call("/heartbeat", { method: "POST", token: DEVICE, body: { device_id: "win-1", used_seconds: 0, display_on: true, monotonic_ms: 1000, lease_id: null } });
assert("heartbeat reports paused true", r.status === 200 && r.data.paused === true);
assert("heartbeat still issues a lease while paused", r.data.lease_remaining_seconds > 0);

r = await call("/parent/pause", { method: "POST", parentToken: PARENT, body: { paused: false } });
assert("resume -> 200 + paused false", r.status === 200 && r.data.paused === false);
assert("resume logged as 'resume'", actions.includes("resume"));
r = await call("/parent/status", { parentToken: PARENT });
assert("status after resume: paused false", r.data.pool.paused === false);
r = await call("/heartbeat", { method: "POST", token: DEVICE, body: { device_id: "win-1", used_seconds: 0, display_on: true, monotonic_ms: 2000, lease_id: null } });
assert("heartbeat reports paused false after resume", r.status === 200 && r.data.paused === false);
