# Cloudflare — Worker + D1 (Phase 1: Windows)

Free tier only. No secrets are committed in this folder.

## What it does

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /pool?device_id=...` | device token | Shared pool balance for today (NY date) |
| `POST /heartbeat` | device token | Report `used_seconds` (screen-on only), renew/issue a 30-min lease, get `remaining_seconds` + `lease_remaining_seconds`. The agent also sends `agent_version` (e.g. `"0.2.0"`); the Worker stores it on the device row (self-healing ALTER if the column is missing) and ignores invalid/absent values. |
| `POST /parent/add-time` | parent token | `{"delta_minutes": 10}` adds 10 min; negative subtracts |
| `POST /parent/lock` | parent token | `{"locked": true}` forces lock today; `false` clears it |
| `POST /parent/pause` | parent token | `{"paused": true}` pauses metering today (computer stays usable, NOT a lock); `false` resumes. Per-day: a new date starts unpaused. Agent picks it up on its next heartbeat (~60 s); offline it keeps its last-known state. |
| `GET /parent/status` | parent token | Pool + per-device usage (each device carries `agent_version`, or `null` if it never reported one — shown in the panel as "未知（旧版）") + whitelist + recent parent actions + username settings |
| `GET /parent/settings` | parent token | Current username mapping (`charlie_username`, `parent_usernames`) |
| `POST /parent/settings` | parent token | Change usernames: `{"charlie_username": "charlie", "parent_usernames": ["xiaojun"]}` (array or comma-separated string). Agent picks it up on its next heartbeat (~60 s), no reinstall; pool is NOT reset. |
| `POST /parent/change-pin` | parent token | Change the parent PIN: `{"pin": "2222"}` (4–8 digits). The Worker hashes it (PBKDF2-HMAC-SHA256, 200_000 iterations, same as the agent's `core.hash_pin`) and stores only salt+hash in `pin_settings`. The agent picks it up on its next heartbeat (~60 s); the old PIN stops working then. The PIN itself is never stored, logged, or returned. |

Rules enforced server-side (the agent cannot override them):
- Pool day = America/New_York calendar date. Default base 90 min Mon–Fri, 180 min Sat–Sun.
- A device can only spend while it holds a live lease (≤ 30 min or remaining pool, whichever is smaller). Heartbeat renews it every 60 s while online. Offline, the device locks when its lease runs out; on reconnect the heartbeat reconciles actual usage.
- Usage is the single source of truth: `remaining = base + adjustments − SUM(usage_events)`. The server uses its own clock for lease expiry; it never trusts the device wall clock.

## Deploy (parent, on any computer with Node + Wrangler)

```bash
cd cloudflare
npm install -g wrangler          # one time
wrangler login                   # YOUR Cloudflare account (do not share)
wrangler d1 create attention-time-os
# copy the printed database_id into wrangler.toml (replace <YOUR_D1_DATABASE_ID>)
wrangler d1 execute attention-time-os --file=./schema.sql
wrangler deploy
# note the printed URL, e.g. https://attention-time-os.<you>.workers.dev
```

## Migrating a live database (PIN change added after first deploy)

Databases created before PIN change have no `pin_settings` table. Apply it
without wiping anything — `schema.sql` is all `CREATE TABLE IF NOT EXISTS`:

```bash
wrangler d1 execute attention-time-os --file=./schema.sql
wrangler deploy   # redeploy the Worker so /parent/change-pin exists
```

Even without this step, `POST /parent/change-pin` still works: the Worker
creates the table itself on first use (`savePin`), and reads return "no
PIN set" (agent keeps its install-time PIN) until then. Run the migration
anyway so a fresh `schema.sql` apply and the live DB stay identical.

The same applies to Pause (`pause_state`, added after PIN change): run
`schema.sql` once, then redeploy; even without it, `POST /parent/pause`
creates the table on first use (`setPaused`) and reads return "unpaused".

## Create tokens (run once, keep the plaintext tokens only in the parent's password manager)

Tokens are stored in D1 as SHA-256 hashes. Generate them locally, never commit them:

```bash
# On Linux/macOS:
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
# run twice: once for the PARENT token, once for the WINDOWS DEVICE token
```

Insert the hashes (compute with `printf '<token>' | sha256sum`):

```sql
-- via: wrangler d1 execute attention-time-os --command="..."
INSERT INTO families (id, name, parent_token_hash, created_at)
VALUES ('family-1', 'family', '<sha256-of-parent-token>', unixepoch());
INSERT INTO devices (device_id, family_id, platform, label, device_token_hash, created_at)
VALUES ('win-charlie-laptop', 'family-1', 'windows', 'Charlie Windows laptop',
        '<sha256-of-device-token>', unixepoch());
INSERT INTO whitelist (device_id, app_id, app_label, audio_only) VALUES
  ('win-charlie-laptop', 'lx-music', 'LX Music', 1);
-- Initial username mapping (installer values are initial only; the panel
-- can change these later without reinstall — see POST /parent/settings):
INSERT INTO family_settings (family_id, charlie_username, parent_usernames, updated_at)
VALUES ('family-1', 'charlie', '["xiaojun"]', unixepoch());
-- Replace 'charlie' / 'xiaojun' above with the real Windows usernames.
```

The agent on Windows needs: the Worker URL, `win-charlie-laptop`, and the **device token** (plaintext, entered at install time). The parent panel needs the Worker URL and the **parent token** (entered at login, kept in sessionStorage only).

## Local test (no deploy needed)

```bash
cd cloudflare
npx wrangler dev --local --persist-to .wrangler-local
# In another terminal, with the local D1 seeded the same way as above:
curl -s http://localhost:8787/parent/status -H "X-Parent-Token: <PARENT_TOKEN>"
curl -s http://localhost:8787/pool?device_id=win-charlie-laptop -H "X-Device-Token: <DEVICE_TOKEN>"
curl -s -X POST http://localhost:8787/heartbeat \
  -H "X-Device-Token: <DEVICE_TOKEN>" -H "Content-Type: application/json" \
  -d '{"device_id":"win-charlie-laptop","used_seconds":60,"display_on":true,"monotonic_ms":123456}'
curl -s -X POST http://localhost:8787/parent/add-time \
  -H "X-Parent-Token: <PARENT_TOKEN>" -H "Content-Type: application/json" \
  -d '{"delta_minutes":10,"reason":"test"}'
# Change the parent PIN (4-8 digits; old PIN stops working on the next heartbeat):
curl -s -X POST http://localhost:8787/parent/change-pin \
  -H "X-Parent-Token: <PARENT_TOKEN>" -H "Content-Type: application/json" \
  -d '{"pin":"2222"}'
# Check the device now receives the new PIN hash (never shown in /parent/status):
curl -s "http://localhost:8787/pool?device_id=win-charlie-laptop" -H "X-Device-Token: <DEVICE_TOKEN>"
# Pause metering for today (computer stays usable, NOT a lock; resume with false):
curl -s -X POST http://localhost:8787/parent/pause \
  -H "X-Parent-Token: <PARENT_TOKEN>" -H "Content-Type: application/json" \
  -d '{"paused":true}'
# Check the pause flag is reported (pool + heartbeat both carry "paused"):
curl -s "http://localhost:8787/pool?device_id=win-charlie-laptop" -H "X-Device-Token: <DEVICE_TOKEN>"
```

Expected: first `/pool` returns `remaining_seconds` 5400 (Mon–Fri) or 10800 (Sat–Sun); after the heartbeat with 60 s used it is 60 s lower and the response carries a `lease_id` with `lease_remaining_seconds` ≤ 1800; after `add-time` it is 600 s higher.

## Known limits (Phase 1)

- One family, one pool. No multi-family support.
- No rate limiting in the Worker beyond Cloudflare's free-tier defaults; do not publish the URL. Tokens are the only auth — rotate them by updating the hash rows if one leaks.
- Lease expiry is server-side; a device that never heartbeats again keeps its last lease until `expires_at`, then must re-heartbeat to get a new one.
