-- Attention Time OS — D1 schema (SQLite)
-- Apply: wrangler d1 execute attention-time-os --file=./schema.sql
-- Dates are YYYY-MM-DD in America/New_York (the Worker computes this from
-- UTC; see src/index.ts todayNY()). All durations are seconds unless noted.
-- Tokens are stored as SHA-256 hex hashes, never plaintext.

CREATE TABLE IF NOT EXISTS families (
  id            TEXT PRIMARY KEY,              -- e.g. 'family-1'
  name          TEXT NOT NULL DEFAULT 'family',
  parent_token_hash TEXT NOT NULL,            -- sha256(parent token)
  created_at    INTEGER NOT NULL              -- unix seconds (UTC)
);

CREATE TABLE IF NOT EXISTS daily_pool (
  date          TEXT PRIMARY KEY,              -- YYYY-MM-DD (America/New_York)
  base_minutes  INTEGER NOT NULL,              -- 90 weekday / 180 weekend default
  locked        INTEGER NOT NULL DEFAULT 0,    -- 1 = parent forced lock today
  created_at    INTEGER NOT NULL
);

-- Net adjustments to the pool for a date (parent add/subtract). Sum them.
CREATE TABLE IF NOT EXISTS pool_adjustments (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  date          TEXT NOT NULL,
  delta_seconds INTEGER NOT NULL,              -- +600 = add 10 min, -600 = remove
  reason        TEXT,
  actor         TEXT NOT NULL DEFAULT 'parent',
  created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_adjust_date ON pool_adjustments(date);

CREATE TABLE IF NOT EXISTS devices (
  device_id     TEXT PRIMARY KEY,              -- e.g. 'win-charlie-laptop'
  family_id     TEXT NOT NULL DEFAULT 'family-1',
  platform      TEXT NOT NULL,                 -- 'windows' | 'android' | 'ipad'
  label         TEXT,
  device_token_hash TEXT NOT NULL,            -- sha256(device token)
  last_seen_at  INTEGER,
  agent_version TEXT,                         -- e.g. '0.2.0', from the heartbeat (v0.2.0+); NULL = old exe, never reported
  created_at    INTEGER NOT NULL
);

-- A lease is a bounded slice of the shared pool handed to ONE device.
-- A device may only spend while it holds an unexpired lease with
-- remaining_seconds > 0. This is the anti-double-spend mechanism:
-- a device that goes offline can at most spend its lease (30 min),
-- never the whole pool, and two offline devices cannot each spend 180 min.
CREATE TABLE IF NOT EXISTS leases (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id       TEXT NOT NULL,
  date            TEXT NOT NULL,
  granted_seconds INTEGER NOT NULL,            -- size of this lease
  remaining_seconds INTEGER NOT NULL,          -- decremented as usage is reported
  expires_at      INTEGER NOT NULL,            -- unix seconds; heartbeat renews
  created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lease_device ON leases(device_id, date);

-- Every heartbeat that reports usage appends one row. consumed_seconds is
-- the authoritative cross-device total; the pool balance is derived from it.
CREATE TABLE IF NOT EXISTS usage_events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id       TEXT NOT NULL,
  date            TEXT NOT NULL,
  used_seconds    INTEGER NOT NULL,            -- screen-on Attention Time in this report
  display_on      INTEGER NOT NULL DEFAULT 1,  -- 1 = screen was on for this slice
  monotonic_ms    INTEGER,                     -- device GetTickCount64 / elapsedRealtime
  lease_id        INTEGER,
  created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_date ON usage_events(date);

-- Configurable usernames (editable in the parent panel, NOT fixed at install).
-- The installer/setup only supplies INITIAL values in config.json; the
-- server copy below is authoritative and is pushed to the Windows agent
-- on every heartbeat (~60 s). Changing a username here does NOT reset
-- the shared pool — the pool is family-level, usage_events are keyed by
-- device_id, not by username.
CREATE TABLE IF NOT EXISTS family_settings (
  family_id       TEXT PRIMARY KEY,              -- e.g. 'family-1'
  charlie_username TEXT NOT NULL DEFAULT 'charlie',
  parent_usernames TEXT NOT NULL DEFAULT '[]',  -- JSON array, e.g. '["xiaojun"]'
  updated_at      INTEGER NOT NULL
);

-- Parent PIN set from the panel (POST /parent/change-pin), NOT the
-- install-time PIN (that one lives only in the Windows config.json).
-- The PIN itself is never stored here — only its PBKDF2 salt+hash,
-- computed by the Worker with the same parameters as the agent's
-- core.hash_pin (PBKDF2-HMAC-SHA256, 200_000 iterations, 16-byte salt).
-- The agent picks the new salt+hash up on its next heartbeat (~60 s).
-- A row exists only after the parent changes the PIN in the panel;
-- until then the agent keeps using the install-time PIN from config.json.
-- The Worker also creates this table on first use (savePin), so a live
-- database created before PIN change works without a manual migration —
-- but running schema.sql once is still the supported migration path.
CREATE TABLE IF NOT EXISTS pin_settings (
  family_id       TEXT PRIMARY KEY,              -- e.g. 'family-1'
  pin_salt_hex    TEXT NOT NULL,                 -- 32 hex chars (16 bytes)
  pin_hash_hex    TEXT NOT NULL,                 -- 64 hex chars (32 bytes)
  updated_at      INTEGER NOT NULL
);

-- Per-day pause flag (POST /parent/pause). Pause stops metering only —
-- the computer stays usable, this is NOT a lock. One row per NY date;
-- a date with no row is unpaused, so a new day always starts unpaused
-- and a pause can never leak into tomorrow. The Worker also creates
-- this table on first use (setPaused), so a live database created
-- before Pause works without a manual migration — but running
-- schema.sql once is still the supported migration path.
CREATE TABLE IF NOT EXISTS pause_state (
  date          TEXT PRIMARY KEY,              -- YYYY-MM-DD (America/New_York)
  paused        INTEGER NOT NULL,              -- 1 = metering paused today
  updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS parent_actions (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  date          TEXT NOT NULL,
  action        TEXT NOT NULL,                 -- 'add_time' | 'subtract_time' | 'lock' | 'unlock' | 'set_limit' | 'set_whitelist' | 'set_usernames' | 'change_pin' | 'pause' | 'resume'
  detail        TEXT,
  actor         TEXT NOT NULL DEFAULT 'parent',
  created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_date ON parent_actions(date);

-- Per-device screen-off audio whitelist, edited from the parent panel.
-- Windows Phase 1 seed row is inserted by the parent panel / setup script;
-- the worker itself does not hard-code app names.
CREATE TABLE IF NOT EXISTS whitelist (
  device_id     TEXT NOT NULL,
  app_id        TEXT NOT NULL,                 -- e.g. 'lx-music' (process/display name)
  app_label     TEXT,
  audio_only    INTEGER NOT NULL DEFAULT 1,    -- 1 = counts 0 only when screen is OFF
  PRIMARY KEY (device_id, app_id)
);
