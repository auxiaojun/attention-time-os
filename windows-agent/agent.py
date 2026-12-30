"""Attention Time OS — Windows agent (Phase 1).

Runs as a Windows Service under SYSTEM (via NSSM, see install.ps1).
Metering loop (1 s tick, sync every 60 s):

  every tick:
    user = active_username(); is_charlie = (user == CHARLIE_USERNAME)
    display_on = winapi.display_on()   # ALL displays off/sleep => False
    if should_count(display_on, is_charlie, parent_mode, locked):
        consumed += 1; lease_remaining -= 1
    if should_lock(...): lock_workstation() + show LockScreen (in user session)
    warnings: fire once per threshold (15/5/1 min)

  every 60 s (or immediately on lock/unlock):
    POST /heartbeat {device_id, used_seconds since last sync, display_on,
                     monotonic_ms, lease_id}
    <- {remaining_seconds, lease_id, lease_remaining_seconds, locked}
    Local remaining is authoritative only until the next heartbeat; the
    server is the source of truth for the shared pool. While offline, the
    device spends only its lease and locks when the lease hits 0.

Usernames: config.json holds INITIAL values only. The server mapping
(family_settings, edited in the parent panel) is authoritative and is
applied on every heartbeat; offline the agent keeps the last-known
mapping from state.bin. A username change never resets the pool.
Parent PIN: config.json holds the INSTALL-time PIN (salt+hash) only as
the initial value. The panel can change it (POST /parent/change-pin);
the Worker hashes the new PIN and pushes salt+hash in the heartbeat
settings, and the agent applies it to config.json on the next heartbeat
(~60 s, no reinstall). The PIN itself is never stored, logged, or sent
to the server in any form except as a fresh salt+hash from the Worker.
Parent mode: entering the correct parent PIN (PBKDF2 hash in config)
starts a temporary parent session on Charlie's desktop: metering pauses,
a banner is shown, and it auto-ends on lock / switch-user / 2-3 min idle,
after which Charlie is re-locked if his balance is still 0.
The cleanest parent use is Switch User to the parent's own account —
that session is never metered at all.
Pause (parent panel, POST /parent/pause): metering stops but the computer
stays usable — this is NOT a lock. Per-day only: a new pool day always
starts unpaused. The agent adopts the flag on its next heartbeat (~60 s);
offline it keeps the last-known flag from state.bin.

Security notes:
- Charlie must be a STANDARD user. If he is an administrator he can stop
  the service; install.ps1 checks this and refuses to continue if wrong.
- The device token is in config.json, ACL'd to SYSTEM + Administrators.
- The parent PIN is stored only as salt + PBKDF2 hash. The PIN itself is
  entered at install time via a secure prompt and never written to disk.
- No wall-clock billing anywhere: metering uses tick counts + monotonic_ms.
- Day rollover NEVER trusts the wall clock (2026-12-06 fix for the offline
  date-change bypass): the pool day is anchored to (server NY date, server
  unix time, monotonic ms) from the last heartbeat. The day advances only
  when monotonic elapsed time carries the anchor past NY midnight, or when
  a heartbeat returns a newer server date. Changing the system date offline
  gives no extra time; the disagreement is logged as a tamper warning and
  the wall clock is ignored. Changing the system time still needs admin
  (UAC) as a separate layer, but it is no longer load-bearing: even an
  admin who moves the clock gets nothing offline. A reboot resets the
  monotonic clock, so after a reboot the anchor date is held (never rolled
  forward on unknown time) until the next heartbeat re-anchors from the
  server — fail closed, never a free day.
- Display state (2026-12-06 fix): the service polls
  %ProgramData%\\AttentionTimeOS\\display_state.json, written by the
  user-session overlay on every GUID_CONSOLE_DISPLAY_STATE change (see
  display_state.py / overlay.DisplayPowerWatcher). Stale/missing/corrupt
  reports count as display ON. The old in-memory flag (never updated by
  anything) is gone as a signal.
- Safe Mode (2026-12-06): the installer registers the service under the
  SafeBoot Minimal + Network keys, so it also starts in Safe Mode. The
  agent detects Safe Mode (GetSystemMetrics SM_CLEANBOOT) and removes the
  first-heartbeat lease grace there — in Safe Mode there is no free
  grace period; with no lease credit the machine locks. Safe Mode itself
  is NOT disabled (recovery still works).
- Parent PIN brute-force lockout (2026-12-06): 5 failed attempts lock PIN
  entry for 5 min, doubling per block (5/10/20/30 min cap), persisted in
  state.bin. A correct PIN resets it. The panel PIN-change path is
  unaffected (different auth).
- Version (2026-12-06): APP_VERSION in version.py is the single source of
  truth (this build: 0.2.1). The agent sends it on every heartbeat; the
  Worker stores it per device and the panel shows it.
- Service status + lock IPC (2026-12-06, v0.2.1): the service writes
  %ProgramData%\\AttentionTimeOS\\status.json every tick (remaining,
  paused, locked, date, agent_version — no sensitive data) for the
  production countdown, and lock.json as the lock signal; the overlay
  polls both. PIN unlock in production goes over the named pipe
  \\\\.\\pipe\\AttentionTimeOS to the service's try_parent_pin
  (see pin_pipe.py) — the overlay never sees the PIN hash.
"""
from __future__ import annotations

import json
import os
import subprocess
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import (DayState, PARENT_MODE_IDLE_TIMEOUT_SECONDS,
                  REST_AFTER_SECONDS, REST_BREAK_RESET_SECONDS,
                  REST_REMINDER_MINUTES, REST_SECONDS,
                  RELOCK_POLL_SECONDS, base_limit_seconds,
                  base_limit_seconds_for_date, date_noon_unix_ny,
                  estimated_date_ny, normalize_username, parse_day_anchor,
                  parse_paused, parse_pin_mapping, parse_username_mapping,
                  pin_lockout_remaining, record_pin_failure,
                  reset_pin_lockout, should_count,
                  should_lock, today_ny, verify_pin, warnings_to_fire)
from display_state import default_display_state_path
from pin_pipe import PinPipeServer
from service_status import (default_lock_path, default_lock_ui_path,
                            default_status_path, load_lock_ui_heartbeat,
                            lock_ui_is_fresh, write_lock_marker,
                            write_service_status)
from state import StateStore
from version import APP_VERSION
from winapi import WinApi

def _base_dir() -> str:
    """Directory holding config/state. Frozen (PyInstaller onefile): next to
    the .exe — __file__ points into the temp extraction dir there, so it
    must NOT be used. Dev: next to this source file."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = _base_dir()
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.bin")
TICK_SECONDS = 1
SYNC_SECONDS = 15  # panel actions (lock/add-time/pause) land within ~15 s
SYNC_RETRY_DELAY_SECONDS = 2.5  # one short-backoff retry after a failed sync


def next_sync_deadline(deadline: float, now: float,
                       interval: float = SYNC_SECONDS) -> float:
    """Advance a fixed-cadence deadline past `now` (v0.9.26).

    The sync loop schedules against absolute deadlines so the time a
    heartbeat itself takes (up to the 10 s request timeout, plus the
    retry) is deducted from the wait instead of added to it — the old
    sleep(15)-then-sync loop drifted to a 25-50 s effective period,
    which is why an emergency reset could take ~1 minute to land.
    Missed beats are skipped, not caught up in a burst: after a long
    offline timeout+retry the next attempt waits for the next beat.
    """
    deadline += interval
    while deadline <= now:
        deadline += interval
    return deadline


def load_config(path: str = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("worker_url", "device_id", "device_token", "charlie_username",
                "pin_salt_hex", "pin_hash_hex"):
        if not cfg.get(key):
            raise ValueError(f"config.json is missing {key} — run install.ps1 first")
    return cfg


class SyncClient:
    def __init__(self, worker_url: str, device_id: str, device_token: str):
        self.worker_url = worker_url.rstrip("/")
        self.device_id = device_id
        self.device_token = device_token

    def _post(self, path: str, body: dict) -> dict:
        # workers.dev runs Cloudflare Browser Integrity Check: the default
        # urllib User-Agent ("Python-urllib/...") is rejected with 403/1010.
        # A descriptive app User-Agent passes BIC (per Cloudflare docs).
        req = urllib.request.Request(
            self.worker_url + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "AttentionTimeOS/1.0 (Windows)",
                     "X-Device-Token": self.device_token},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read(262145))

    def heartbeat(self, used_seconds: int, display_on: bool,
                  monotonic_ms: int, lease_id: int | None,
                  diag: dict | None = None) -> dict:
        return self._post("/heartbeat", {
            "device_id": self.device_id, "used_seconds": used_seconds,
            "display_on": display_on, "monotonic_ms": monotonic_ms,
            "lease_id": lease_id, "agent_version": APP_VERSION,
            "diag": diag})


class Agent:
    def __init__(self, config: dict, api: WinApi, client: SyncClient,
                 store: StateStore, config_path: str = CONFIG_PATH,
                 status_path: str | None = None,
                 lock_path: str | None = None,
                 lock_ui_path: str | None = None):
        self.cfg = config
        # Path of config.json (injectable for tests). Written IN PLACE on
        # PIN change so the file's NTFS ACLs (SYSTEM + Administrators
        # only, set by the installer) survive the rewrite.
        self.config_path = config_path
        self.api = api
        self.client = client
        self.store = store
        # Installer values are INITIAL only. The server mapping (panel) is
        # authoritative; the last-known server mapping in state.bin wins
        # over config when present (offline fallback after a panel change).
        self.charlie = (normalize_username(config.get("charlie_username")) or "charlie")
        self.parent_usernames: tuple[str, ...] = ()
        _p = normalize_username(config.get("parent_admin_username"))
        if _p:
            self.parent_usernames = (_p,)
        self.state = self._load_or_new_day()
        # Restore last-known server mapping from state (may be newer than
        # config if the panel changed it while we were online before).
        if self.state.charlie_username:
            self.charlie = self.state.charlie_username.lower()
        if self.state.parent_usernames:
            self.parent_usernames = tuple(p.lower() for p in self.state.parent_usernames)
        self.parent_mode = False
        self.parent_mode_since = 0.0
        self._parent_mode_seen_unlocked = False
        self.locked = False
        self._used_since_sync = 0
        self._last_sync = time.monotonic()
        self._stop = threading.Event()
        self.overlay = None  # set by the UI thread on Windows
        # Production IPC paths (injectable for tests). status.json is the
        # countdown source for the user-session overlay (state.bin is
        # DPAPI/SYSTEM and the overlay cannot read it); lock.json is the
        # lock signal. Both live in %ProgramData%\AttentionTimeOS.
        self.status_path = status_path or default_status_path()
        self.lock_path = lock_path or default_lock_path()
        self.lock_ui_path = lock_ui_path or default_lock_ui_path()
        # Named-pipe PIN server (production LockScreen -> try_parent_pin).
        # Started in run(); a start failure only disables pipe unlock —
        # Win+L + re-lock still enforce the lock.
        self._state_lock = threading.RLock()
        self._started_at = time.monotonic()
        self._pin_pipe = PinPipeServer()
        # Safe Mode detection (GetSystemMetrics SM_CLEANBOOT), read once at
        # startup. In Safe Mode the first-heartbeat lease grace is removed
        # (see tick): with no lease credit the machine locks instead of
        # getting a free window. Normal boot is unaffected.
        self._safe_mode = False
        try:
            self._safe_mode = bool(self.api.is_safe_mode())
        except Exception:
            self._safe_mode = False
        if self._safe_mode:
            print("warning: running in Safe Mode; lease grace disabled, "
                  "service started via SafeBoot keys", file=sys.stderr)
        # Last (wall date, estimated date) pair already warned about, so a
        # tamper disagreement is logged once, not every second.
        self._last_tamper_warning: tuple[str, str] | None = None

    def _new_day(self, date: str) -> DayState:
        """Fresh DayState for a new pool day, carrying the anchor + mapping.

        A new day ALWAYS starts unpaused: a pause is per-day by design
        and must never leak into tomorrow and silently eat a day. The
        next heartbeat adopts the new day's server pause flag (default
        unpaused) if the parent paused it again. The PIN lockout DOES
        carry over (a lockout is not a per-day allowance — it is a
        security state; midnight must not clear it).
        """
        return DayState(date=date, base_seconds=base_limit_seconds_for_date(date),
                        anchor_date=self.state.anchor_date,
                        anchor_server_unix=self.state.anchor_server_unix,
                        anchor_monotonic_ms=self.state.anchor_monotonic_ms,
                        paused=self.state.stopped,
                        stopped=self.state.stopped,
                        lease_id=self.state.lease_id or "local",
                        lease_remaining_seconds=max(
                            self.state.lease_remaining_seconds,
                            min(1800, base_limit_seconds_for_date(date))),
                        last_emergency_at=self.state.last_emergency_at,
                        pin_failed_attempts=self.state.pin_failed_attempts,
                        pin_lockout_until_mono_ms=self.state.pin_lockout_until_mono_ms,
                        pin_lockout_level=self.state.pin_lockout_level,
                        charlie_username=self.charlie,
                        parent_usernames=self.parent_usernames)

    def _estimated_date(self) -> str | None:
        """Pool day implied by the anchor + monotonic elapsed time.

        Returns None if there is no usable anchor (only possible before
        __init__ finishes seeding one); callers then keep the current day.
        The wall clock is never consulted here.
        """
        s = self.state
        if s.anchor_server_unix <= 0 or not s.anchor_date:
            return None
        return estimated_date_ny(s.anchor_date, s.anchor_server_unix,
                                 s.anchor_monotonic_ms,
                                 self.api.monotonic_ms())

    def _seed_anchor(self, date: str, server_unix: int) -> None:
        """Pin a day anchor to the current monotonic reading and persist it.

        ``server_unix`` is the unix time that corresponds to ``date``:
        the real wall-clock time at first-run seeding, or noon on ``date``
        when seeding a legacy state whose day is only known as a date.
        """
        self.state.anchor_date = date
        self.state.anchor_server_unix = server_unix
        self.state.anchor_monotonic_ms = self.api.monotonic_ms()
        self.store.save(self.state)

    def _load_or_new_day(self) -> DayState:
        """Load yesterday's state or start a new pool day — anchored, never
        on the wall clock's say-so.

        - Saved state with a valid anchor: the day is the monotonic
          estimate. Forward => new day. Same => resume. Backward (only
          possible after a monotonic reset / reboot) => keep the saved day
          and wait for the next heartbeat to re-anchor; never roll back,
          because rolling back would re-grant a spent day.
        - Saved state with NO anchor (state.bin written by the pre-anchor
          build): seed once and persist. If the saved date matches the wall
          date, seed with the real wall time (exact). Otherwise seed
          self-consistently at noon on the saved date — the next midnight
          then arrives ~12 h of monotonic time later, and the next online
          heartbeat corrects the anchor within 60 s. Either way the seed
          is written once; a later wall-clock jump is measured against the
          seed's monotonic reading, never against the wall clock again.
        - No saved state: start today (wall clock, trusted once at install
          time) with an exact wall-time seed; run() syncs immediately and
          replaces it with the server anchor when online.
        """
        saved = self.store.load()
        if saved is not None:
            if saved.anchor_server_unix > 0 and saved.anchor_date:
                est = estimated_date_ny(saved.anchor_date,
                                        saved.anchor_server_unix,
                                        saved.anchor_monotonic_ms,
                                        self.api.monotonic_ms())
                if est is not None:
                    if est == saved.date:
                        return saved
                    if est > saved.date:
                        self.state = saved  # _new_day reads the anchor off it
                        return self._new_day(est)
                    return saved  # est < date: reboot/monotonic reset; hold
            # No usable anchor: seed once (see docstring above).
            self.state = saved
            if saved.date == today_ny():
                self._seed_anchor(saved.date, int(time.time()))
            else:
                self._seed_anchor(saved.date,
                                  date_noon_unix_ny(saved.date))
            return self.state
        # Fresh start.
        self.state = DayState(date=today_ny(),
                              base_seconds=base_limit_seconds(),
                              charlie_username=self.charlie,
                              parent_usernames=self.parent_usernames)
        self._seed_anchor(self.state.date, int(time.time()))
        return self.state

    def apply_settings(self, payload: object) -> bool:
        """Apply the server username mapping. Returns True if it changed.
        Pool balance is untouched (family-level). Called on every
        successful heartbeat; offline, the last-known mapping stays."""
        parsed = parse_username_mapping(payload)
        if parsed is None:
            return False
        charlie, parents = parsed
        changed = (charlie != self.charlie or parents != self.parent_usernames)
        if changed:
            self.charlie = charlie
            self.parent_usernames = parents
            self.state.charlie_username = charlie
            self.state.parent_usernames = parents
            self.store.save(self.state)
        return changed

    def _save_config(self) -> None:
        """Rewrite config.json IN PLACE (same file, so its NTFS ACLs set
        by the installer — SYSTEM + Administrators only — are preserved).
        Never write the PIN itself; only salt+hash live in this file."""
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=2)

    def apply_pin(self, payload: object) -> bool:
        """Apply a server PIN mapping ({pin_salt_hex, pin_hash_hex}).
        Returns True if the PIN changed. The new PIN takes effect
        immediately in memory and is persisted to config.json; the pool
        and lease are untouched. If the server sent no PIN (old Worker
        or PIN never changed in the panel) the local PIN is unchanged.
        The file is written BEFORE memory is updated, so a failed write
        leaves the old PIN active and the next heartbeat retries."""
        parsed = parse_pin_mapping(payload)
        if parsed is None:
            return False
        salt_hex, hash_hex = parsed
        if (salt_hex == self.cfg.get("pin_salt_hex")
                and hash_hex == self.cfg.get("pin_hash_hex")):
            return False
        new_cfg = dict(self.cfg)
        new_cfg["pin_salt_hex"] = salt_hex
        new_cfg["pin_hash_hex"] = hash_hex
        old_cfg = self.cfg
        try:
            self.cfg = new_cfg
            self._save_config()
        except OSError as exc:
            self.cfg = old_cfg
            print(f"warning: could not persist new parent PIN ({exc}); "
                  "keeping the old PIN, will retry on the next heartbeat",
                  file=sys.stderr)
            return False
        # Panel-changed PIN is the recovery path: clear lockout only
        # after the new PIN is persisted (round 10 regression fix).
        self.state.pin_failed_attempts = 0
        self.state.pin_lockout_until_mono_ms = 0
        self.state.pin_lockout_level = 0
        try:
            self.store.save(self.state)
        except Exception:
            pass
        return True

    def _write_status(self) -> None:
        """Publish one status snapshot for the production overlay.

        Best effort and never fatal: a write failure must not break
        metering. The snapshot contains ONLY non-sensitive display
        data (see service_status.py) — no tokens, no PIN material,
        no usernames.
        """
        try:
            write_service_status(
                self.status_path, remaining_seconds=self.state.remaining,
                paused=self.state.paused, locked=self.locked,
                date=self.state.date, agent_version=APP_VERSION,
                now_mono_ms=self.api.monotonic_ms(),
                parent_mode=self.parent_mode,
                resting=self._resting(),
                rest_remaining_seconds=self._rest_remaining_seconds(),
                rest_reminder_minutes=getattr(
                    self, "_rest_reminder_minutes", 0),
                warn_minutes=getattr(self, "_warn_minutes", 0))
        except Exception:
            pass

    def _write_lock_marker(self) -> None:
        """Publish the lock signal for the production overlay. Same
        best-effort rule as _write_status."""
        try:
            write_lock_marker(
                self.lock_path,
                locked=self.locked and self.is_charlie(),
                now_mono_ms=self.api.monotonic_ms())
        except Exception:
            pass

    def _resting(self) -> bool:
        if self.state.rest_until_mono_ms <= 0:
            return False
        # Persisted across reboot: monotonic clock resets, so a
        # rest_until further out than a full rest is stale — clear it
        # instead of resting for hours (live bug 2026-12-23).
        if self.state.rest_until_mono_ms - self.api.monotonic_ms() \
                > REST_SECONDS * 1000:
            self.state.rest_until_mono_ms = 0
            self.state.streak_seconds = 0
            return False
        return True

    def _rest_remaining_seconds(self) -> int:
        if not self._resting():
            return 0
        left_ms = self.state.rest_until_mono_ms - self.api.monotonic_ms()
        return max(0, (left_ms + 999) // 1000)

    def try_rest_unlock(self):
        with self._state_lock:
            return self._try_rest_unlock_locked()

    def _try_rest_unlock_locked(self):
        """Forced-rest unlock button. Granted only once the 10-minute
        rest elapsed; then streak resets and metering resumes (unless
        another lock reason still applies). Returns (granted, left_s)."""
        if not self._resting():
            return False, 0
        left = self._rest_remaining_seconds()
        if left > 0:
            return False, left
        self.state.rest_until_mono_ms = 0
        self.state.streak_seconds = 0
        self.state.rest_reminders_fired = ()
        self.store.save(self.state)
        eff_parent_locked = (self.state.parent_locked and not (
            self.state.parent_lock_suppressed
            and self.state.parent_locked_at
            == self.state.suppressed_locked_at))
        if self.state.remaining > 0 and not eff_parent_locked:
            self.locked = False
        self._write_status()
        self._write_lock_marker()
        return True, 0

    def is_parent(self) -> bool:
        return self.api.active_username().lower() in self.parent_usernames

    def is_charlie(self) -> bool:
        return self.api.active_username().lower() == self.charlie

    def tick(self) -> None:
        with self._state_lock:
            self._tick_locked()

    def _tick_locked(self) -> None:
        """One 1-second metering tick. Pure logic except for winapi reads."""
        # Day rollover at NY midnight — by MONOTONIC estimate only.
        # The wall clock is never allowed to grant a day: if it disagrees
        # with the estimate (system date moved), log it once and ignore it.
        est = self._estimated_date()
        wall = today_ny()
        if est is not None and wall != est:
            pair = (wall, est)
            if pair != self._last_tamper_warning:
                self._last_tamper_warning = pair
                print(f"warning: system date {wall} disagrees with "
                      f"monotonic estimate {est}; ignoring wall clock for "
                      f"day rollover", file=sys.stderr)
        if est is not None and est != self.state.date:
            if est > self.state.date:
                self.state = self._new_day(est)
                self._used_since_sync = 0
                self.locked = False
            # est < state.date (monotonic reset after reboot): never roll
            # backward — that would re-grant a spent day. Hold the current
            # day until the next heartbeat re-anchors from the server.
        # Parent mode expiry: lock / switch / idle.
        if self.parent_mode:
            idle = self.api.last_input_idle_ms() / 1000.0
            ws_locked = self.api.is_workstation_locked()
            if not ws_locked:
                self._parent_mode_seen_unlocked = True
            # PIN is typed on the lock screen while the workstation is
            # still locked (Windows login comes next): ending parent
            # mode on that lock would re-lock before the parent even
            # logs in. Only a lock AFTER an unlocked desktop ends it.
            if (ws_locked and self._parent_mode_seen_unlocked) or \
                    (PARENT_MODE_IDLE_TIMEOUT_SECONDS <= idle < 10**6) or \
                    time.monotonic() - self.parent_mode_since >= 600:
                self.end_parent_mode()
        # Display判定: fresh authenticated pipe report wins; pipe
        # expired falls back to self.api.display_on() (display_state
        # file), workstation lock overrides both.
        try:
            _locked_ws = bool(self.api.is_workstation_locked())
        except Exception:
            _locked_ws = False
        if time.monotonic() - getattr(self, "_pipe_display_at", 0) < 10:
            display_on = (not _locked_ws) and bool(
                getattr(self, "_pipe_display_on", True))
        else:
            display_on = (not _locked_ws) and bool(self.api.display_on())
        charlie = self.is_charlie()
        prev_remaining = self.state.remaining  # before this tick's spend
        # Paused (parent pressed Pause in the panel): metering stops, the
        # computer stays usable, no warnings fire, and no time-expiry lock
        # fires. A parent forced lock (parent_locked) still locks — pause
        # is not an unlock, and a machine already locked stays locked.
        paused = self.state.paused
        counting = should_count(display_on, charlie, self.parent_mode,
                                self.locked, paused=paused)
        self._last_counting = counting
        self._last_display_on = display_on
        if counting:
            self.state.consumed_seconds += 1
            self.state.lease_remaining_seconds = max(0, self.state.lease_remaining_seconds - 1)
            self._used_since_sync += 1
            # Forced-rest streak: continuous counted screen time.
            self.state.streak_seconds += 1
            self._last_count_mono = time.monotonic()
            to_rest = REST_AFTER_SECONDS - self.state.streak_seconds
            for mins in REST_REMINDER_MINUTES:
                if to_rest == mins * 60 and \
                        mins not in self.state.rest_reminders_fired:
                    self.state.rest_reminders_fired = tuple(sorted(
                        set(self.state.rest_reminders_fired) | {mins}))
                    self._rest_reminder_minutes = mins
                    self._rest_reminder_at = time.monotonic()
                    if self.overlay is not None:
                        try:
                            self.overlay.show_rest_reminder(mins)
                        except Exception:
                            pass
            if self.state.streak_seconds >= REST_AFTER_SECONDS \
                    and not self._resting():
                self.state.rest_until_mono_ms = (
                    self.api.monotonic_ms() + REST_SECONDS * 1000)
                self.store.save(self.state)
                self.do_lock(disconnect=False)
        elif not self._resting() and self.state.streak_seconds > 0:
            # A real break (screen off / paused / away) of 10+ min
            # resets the streak, same as completing the forced rest.
            last = getattr(self, "_last_count_mono", None)
            if last is not None and \
                    time.monotonic() - last >= REST_BREAK_RESET_SECONDS:
                self.state.streak_seconds = 0
                self.state.rest_reminders_fired = ()
        # Rest reminder flag stays in status.json for 30 s so the
        # overlay host (1 s poll) reliably sees the change.
        if getattr(self, "_rest_reminder_minutes", 0) and \
                time.monotonic() - getattr(self, "_rest_reminder_at", 0) > 30:
            self._rest_reminder_minutes = 0
        if not paused:
            for t in warnings_to_fire(prev_remaining, self.state.remaining):
                if t not in self.state.warnings_fired:
                    self._warn_minutes = t // 60
                    self._warn_at = time.monotonic()
                self._warn(t)
        if getattr(self, "_warn_minutes", 0) and \
                time.monotonic() - getattr(self, "_warn_at", 0) > 30:
            self._warn_minutes = 0
        # In Safe Mode the first-heartbeat lease grace is removed: pass
        # lease_issued=True so a missing lease counts as exhausted. A
        # Safe Mode boot with no lease credit locks instead of getting a
        # free window; a lease with remaining credit still spends normally.
        # On a normal boot lease_issued is False until the first heartbeat
        # issues a lease (run() syncs immediately, so this grace is ~0 s).
        eff_parent_locked = (self.state.parent_locked and not (
            self.state.parent_lock_suppressed
            and self.state.parent_locked_at
            == self.state.suppressed_locked_at))
        if charlie and not self.api.is_workstation_locked():
            self._disconnected = False  # session is back; next lock bites
        if paused and self.locked and not eff_parent_locked:
            # 彻底停止/暂停 must free an already-locked machine
            # (review 2026-12-24): otherwise relock loop keeps
            # disconnecting Charlie after the parent stopped metering.
            self.locked = False
            self._disconnected = False
            if self._resting():
                self.state.rest_until_mono_ms = 0
                self.state.streak_seconds = 0
        if self._resting() and charlie and not self.parent_mode \
                and not paused:
            # Rest still running: disconnect. Rest expired: only the
            # lock screen (button now clickable) — disconnecting here
            # made login loop forever, Charlie could never click
            # 休息好了 (live bug 2026-12-23 evening).
            self.do_lock(disconnect=False)
        elif should_lock(self.state.remaining, self.state.lease_remaining_seconds,
                       eff_parent_locked, charlie, display_on,
                       lease_issued=self.state.lease_id is not None or self._safe_mode,
                       paused=paused, parent_mode=self.parent_mode):
            self.do_lock(disconnect=False)
        elif self.locked and self.state.remaining > 0 \
                and not eff_parent_locked and not self._resting():
            # Remote add-time cleared the lock: the overlay is dismissed by
            # the UI thread when it next polls; here we just clear the flag.
            self.locked = False
            self._disconnected = False
            self._relock_grace_since = None
        # Publish status + lock signal for the production overlay every
        # tick (1 s): the overlay polls status.json for the countdown
        # and lock.json for the lock screen. The in-process overlay
        # (interactive run) is updated directly below.
        self._write_status()
        self._write_lock_marker()
        # Keep the in-process overlay (interactive run) showing the pause.
        if self.overlay is not None:
            try:
                self.overlay.set_remaining(self.state.remaining, self.state.paused)
            except Exception:
                pass

    def do_lock(self, disconnect: bool = True) -> None:
        if self.locked and (not disconnect
                            or getattr(self, "_disconnected", False)):
            return
        if not self.locked:
            self._relock_grace_since = None
        self.locked = True
        if disconnect:
            self._disconnected = True
            self.api.lock_workstation()
        # Publish the lock signal immediately (the next tick rewrites it
        # anyway): the production overlay shows the LockScreen within ~1 s.
        self._write_status()
        self._write_lock_marker()
        # The full-screen LockScreen runs in the user session (overlay.py);
        # if it is somehow dismissed, the re-lock loop below re-locks.
        if self.overlay is not None:
            self.overlay.show_lock(
                self.try_parent_pin,
                lockout_status=self.pin_lockout_status,
                rest_status=lambda: (self._resting(),
                                     self._rest_remaining_seconds()),
                on_rest_unlock=lambda: self.try_rest_unlock()[0],
                title=("强制休息中" if self._resting() else
                       "家长已锁定电脑" if self.state.remaining > 0
                       else "今天的时间用完了"))

    def _pipe_display_report(self, display_on: bool,
                             lock_ui_up: bool = False) -> bool:
        self._pipe_display_on = bool(display_on)
        self._pipe_display_at = time.monotonic()
        if lock_ui_up:
            self._pipe_lock_ui_up = True
            self._pipe_lock_ui_at = time.monotonic()
        elif time.monotonic() - getattr(
                self, "_pipe_lock_ui_at", 0) >= 5:
            self._pipe_lock_ui_up = False
        return True

    def relock_loop(self) -> None:
        """If Charlie unlocks with his own PIN while balance is 0, re-lock
        within ~1-2 s. Runs as a background thread. Paused while the
        LockScreen is up (fresh lock-UI heartbeat, see _should_relock):
        the parent needs time to type the PIN after the workstation
        unlocks, and the fullscreen lock screen covers the desktop in
        the meantime — pausing the re-lock does not make the machine
        usable."""
        while not self._stop.is_set():
            time.sleep(RELOCK_POLL_SECONDS)
            try:
                if self._should_relock():
                    self.api.lock_workstation()
            except Exception:
                pass  # relock thread must never die (review 2026-12-24)

    def _should_relock(self) -> bool:
        """One re-lock decision (extracted for testing). True only when
        the machine is locked, Charlie is the active user, the
        workstation is unlocked, parent mode is not on, AND the
        LockScreen is not currently up (no fresh lock-UI heartbeat).
        """
        if self.api.is_workstation_locked():
            self._relock_grace_since = None
            return False
        if not self.locked or not self.is_charlie():
            return False
        if self.state.paused:
            return False
        if self._resting() and self._rest_remaining_seconds() == 0:
            return False
        if self.parent_mode:
            return False
        if self._lock_ui_fresh():
            return False
        # Grace budget per lock episode: overlay needs seconds
        # after login; fresh reports pause but never refill.
        now = time.monotonic()
        since = getattr(self, "_relock_grace_since", None)
        if since is None:
            self._relock_grace_since = now
            return False
        return now - since > 10

    def _lock_ui_fresh(self) -> bool:
        """True while the overlay reports the LockScreen is up (fresh
        heartbeat, <=3 s old). Any read failure counts as not fresh:
        a dead overlay must not pause the re-lock."""
        # Authenticated pipe report only; forgeable file ignored.
        return bool(getattr(self, "_pipe_lock_ui_up", False)) and \
            time.monotonic() - getattr(
                self, "_pipe_lock_ui_at", 0) < 5

    def pin_lockout_status(self) -> tuple[bool, int]:
        """(is_locked_out, seconds_remaining) for the overlay LockScreen.

        The overlay polls this to show the lockout countdown and disable
        the submit button. Never raises (a broken clock must not break
        the lock screen); on any error report "not locked out" and let
        try_parent_pin decide — it re-checks the same state.
        """
        try:
            return pin_lockout_remaining(self.state, self.api.monotonic_ms())
        except Exception:
            return False, 0

    def try_parent_pin(self, pin: str) -> bool:
        with self._state_lock:
            return self._try_parent_pin_locked(pin)

    def _try_parent_pin_locked(self, pin: str) -> bool:
        """Check the parent PIN. Enforces the brute-force lockout first:
        while locked out even the correct PIN is rejected. A correct PIN
        resets the lockout immediately; a wrong PIN counts toward the
        next lockout. The PIN value is never logged. Returns True only
        when parent mode actually started."""
        now = self.api.monotonic_ms()
        locked, _ = pin_lockout_remaining(self.state, now)
        if locked:
            return False
        if verify_pin(pin, self.cfg["pin_salt_hex"], self.cfg["pin_hash_hex"]):
            reset_pin_lockout(self.state)
            self.store.save(self.state)
            self.start_parent_mode()
            return True
        record_pin_failure(self.state, now)
        self.store.save(self.state)
        return False

    def start_parent_mode(self) -> None:
        with self._state_lock:
            return self._start_parent_mode_locked()

    def _start_parent_mode_locked(self) -> None:
        self.parent_mode_since = time.monotonic()
        self.parent_mode = True
        self._parent_mode_seen_unlocked = False
        self.locked = False
        # PIN unlock overrides a panel forced lock locally (see
        # DayState.parent_lock_suppressed); the panel flag itself is
        # cleared by the parent pressing 解除锁定, which re-arms it.
        if self._resting():
            # Parent PIN overrides the forced rest.
            self.state.rest_until_mono_ms = 0
            self.state.streak_seconds = 0
            self.state.rest_reminders_fired = ()
            self.store.save(self.state)
        if self.state.parent_locked:
            self.state.parent_lock_suppressed = True
            self.state.suppressed_locked_at = self.state.parent_locked_at
            self.store.save(self.state)
        # The lock just cleared: publish it now so the production
        # overlay dismisses the LockScreen within ~1 s (next tick too).
        self._write_status()
        self._write_lock_marker()

    def end_parent_mode(self) -> None:
        self.parent_mode = False
        # Back to Charlie's rules immediately: if his balance is still 0,
        # the next tick re-locks. Never refill the pool from parent use.
        if self.is_charlie():
            self.tick()

    def sync(self) -> bool:
        """Heartbeat. On failure (offline) keep counting against the lease;
        the lease is the only spendable credit while offline.
        Returns True only on an ok response (v0.9.26, drives the sync
        loop's one short-backoff retry)."""
        self._last_sync = time.monotonic()  # attempt, not success
        try:
            with self._state_lock:
                # Snapshot under lock; network outside lock so tick
                # is never starved by heartbeat timeout.
                diag = self.api.diagnostics()
                try:
                    import json as _j, os as _o
                    _p=_o.path.join(_o.environ.get("ProgramData",r"C:\ProgramData"),"AttentionTimeOS","ov_diag.json")
                    with open(_p,"r",encoding="utf-8") as _f:
                        _ov_raw=_j.load(_f)
                    if isinstance(_ov_raw,dict):
                        for _k,_v in _ov_raw.items():
                            if _k.startswith(("ov_","file_")): setattr(self,"_"+_k,_v)
                except Exception: pass
                diag.update({
                    "is_charlie": self.is_charlie(),
                    "charlie_username_setting": self.charlie,
                    "parent_mode": self.parent_mode,
                    "locked": self.locked,
                    "paused": self.state.paused,
                    "remaining_seconds": self.state.remaining,
                    "consumed_seconds": self.state.consumed_seconds,
                    "resting": self._resting(),
                    "rest_remaining_seconds": self._rest_remaining_seconds(),
                    "streak_seconds": self.state.streak_seconds,
                    "lease_remaining_seconds": self.state.lease_remaining_seconds,
                    "pipe_display_on": bool(getattr(self, "_pipe_display_on", True)),
                    "pipe_display_age_ms": (
                        int((time.monotonic() - self._pipe_display_at) * 1000)
                        if getattr(self, "_pipe_display_at", None) is not None else -1
                    ),
                    "pipe_display_ever_ok": getattr(self, "_pipe_display_at", None) is not None,
                    "counting": bool(getattr(self, "_last_counting", False)),
                    "file_display_on": bool(self.api.display_on()),
                    "ov_diag_ts": getattr(self, "_ov_diag_ts", 0),
                    "ov_poll_ts": getattr(self, "_ov_poll_ts", 0),
                    "ov_last_ev": getattr(self, "_ov_last_ev", ""),
                    "ov_fg_is_cover": int(getattr(self, "_ov_fg_is_cover", -1)),
                    "ov_es_ret": getattr(self, "_ov_es_ret", 0),
                    "ov_es_ok": bool(getattr(self, "_ov_es_ok", False)),
                    "ov_ddc_off_ok": getattr(self, "_ov_ddc_off_ok", 0),
                    "ov_ddc_off_detail": getattr(self, "_ov_ddc_off_detail", ""),
                    "ov_ddc_on_ok": getattr(self, "_ov_ddc_on_ok", 0),
                    "ov_ddc_on_detail": getattr(self, "_ov_ddc_on_detail", ""),
                    "ov_bri_saved": getattr(self, "_ov_bri_saved", -1),
                    "ov_bri_save_err": getattr(self, "_ov_bri_save_err", ""),
                    "ov_bri_restore_rc": getattr(self, "_ov_bri_restore_rc", -1),
                    "ov_bri_restore_err": getattr(self, "_ov_bri_restore_err", ""),
                    "ov_monitor_rects": getattr(self, "_ov_monitor_rects", ""),
                    "ov_dpi_mode": getattr(self, "_ov_dpi_mode", -1),
                    "ov_dpi_hr": getattr(self, "_ov_dpi_hr", ""),
                    "ov_dpi_actual": getattr(self, "_ov_dpi_actual", -1),
                    "ov_monitor_infos": getattr(self, "_ov_monitor_infos", ""),
                    "ov_monitor_err": getattr(self, "_ov_monitor_err", ""),
                    "ov_countdown_geoms": getattr(self, "_ov_countdown_geoms", ""),
                    "ov_rebuild_count": getattr(self, "_ov_rebuild_count", 0),
                    "ov_last_rebuild_reason": getattr(self, "_ov_last_rebuild_reason", ""),
                    "ov_placement_err": getattr(self, "_ov_placement_err", ""),
                    "ov_fg_app": getattr(self, "_ov_fg_app", ""),
                    "ov_fg_title": getattr(self, "_ov_fg_title", ""),
                    "ov_fg_err": getattr(self, "_ov_fg_err", ""),
                    "ov_cover_shown": bool(getattr(self, "_ov_cover_shown", False)),
                    "ov_wake_armed": bool(getattr(self, "_ov_wake_armed", False)),
                    "ov_pipe_fail_stage": getattr(self, "_ov_pipe_fail_stage", ""),
                    "ov_pipe_fail_err": getattr(self, "_ov_pipe_fail_err", 0),
                    "ov_pipe_ok_ts": getattr(self, "_ov_pipe_ok_ts", 0),
                    "file_writer_pid": getattr(self, "_file_writer_pid", 0),
                    "file_writer_sid": getattr(self, "_file_writer_sid", 0),
                    "file_console_sid": getattr(self, "_file_console_sid", 0),
                    "file_manual_off": bool(getattr(self, "_file_manual_off", False)),
                    "service_uptime_s": int(time.monotonic() - getattr(self, "_started_at", time.monotonic())),
                    **(self._pin_pipe.diag_snapshot() if hasattr(self, "_pin_pipe") else {}),
                })
                sent_used = self._used_since_sync
                sent_lease_id = self.state.lease_id
            _hb_display_on = (
                bool(getattr(self, "_pipe_display_on", True))
                if time.monotonic() - getattr(self, "_pipe_display_at", 0) < 10
                else bool(self.api.display_on())
            )
            resp = self.client.heartbeat(
                sent_used, _hb_display_on,
                self.api.monotonic_ms(), sent_lease_id, diag=diag)
        except Exception:
            return False  # offline/bad response: lease enforcement continues
        with self._state_lock:
            if not isinstance(resp, dict):
                return False
            self._last_sync = time.monotonic()
            if resp.get("ok"):
                self._used_since_sync = max(0, self._used_since_sync - sent_used)
                # Day anchor: the server is authoritative. Adopt its date +
                # unix time, pinned to the current monotonic reading. If the
                # server date differs from the local day (midnight crossed
                # while online, or a legacy/wrong seed), move to the server
                # day — the server's consumed_seconds below then governs the
                # balance, so a wrong local estimate can neither grant nor
                # lose time. No date/server_time_unix (old Worker) => keep
                # the old anchor; the monotonic estimate keeps running.
                anchor = parse_day_anchor(resp)
                if anchor is not None:
                    srv_date, srv_unix = anchor
                    now_mono = self.api.monotonic_ms()
                    if srv_date != self.state.date:
                        self.state = DayState(
                            date=srv_date,
                            base_seconds=base_limit_seconds_for_date(srv_date),
                            anchor_date=srv_date, anchor_server_unix=srv_unix,
                            anchor_monotonic_ms=now_mono,
                            pin_failed_attempts=self.state.pin_failed_attempts,
                            pin_lockout_until_mono_ms=self.state.pin_lockout_until_mono_ms,
                            pin_lockout_level=self.state.pin_lockout_level,
                            stopped=self.state.stopped,
                            paused=self.state.stopped,
                            lease_id=self.state.lease_id,
                            lease_remaining_seconds=max(
                                self.state.lease_remaining_seconds,
                                min(1800, base_limit_seconds_for_date(srv_date))),
                            last_emergency_at=self.state.last_emergency_at,
                            charlie_username=self.charlie,
                            parent_usernames=self.parent_usernames)
                        self._used_since_sync = 0
                        self.locked = False
                    else:
                        self.state.anchor_date = srv_date
                        self.state.anchor_server_unix = srv_unix
                        self.state.anchor_monotonic_ms = now_mono
                # Pause flag: the server is authoritative for the current day.
                # Adopt it on every heartbeat (~60 s after the panel toggle).
                # No "paused" field (old Worker) or a non-boolean value keeps
                # the last-known state — offline, the agent keeps whatever the
                # panel last set, persisted in state.bin.
                paused = parse_paused(resp)
                if paused is not None:
                    self.state.paused = paused
                if isinstance(resp.get("stopped"), bool):
                    self.state.stopped = resp["stopped"]
                    if self.state.stopped:
                        self.state.paused = True
                # Server username mapping wins; takes effect from the next
                # tick (~60 s after the panel save, no restart/reinstall).
                # If the server sent no settings (old Worker), keep last-known.
                if "settings" in resp:
                    self.apply_settings(resp.get("settings"))
                    # Same heartbeat also carries a changed parent PIN, if the
                    # panel set one. Old PIN stops working as soon as this
                    # applies; pool and lease are untouched.
                    self.apply_pin(resp.get("settings"))
                self.state.lease_id = resp.get("lease_id")
                self.state.lease_remaining_seconds = int(resp.get("lease_remaining_seconds", 0))
                # Server balance wins over the local estimate for the pool total;
                # consumed is authoritative server-side, so re-derive it.
                if "consumed_seconds" in resp:
                    self.state.consumed_seconds = int(resp["consumed_seconds"])
                # Server remaining is authoritative too (base + adjustments -
                # consumed, where adjustments are the panel's add/subtract-time).
                # The local agent never adopts adjustments on its own, so derive
                # them from the server remaining AFTER adopting consumed above.
                # Without this, a panel add-time never reaches the laptop: the
                # local remaining stays 0 and a locked laptop stays locked
                # until the next day (found by the Xiaomi cross-impact audit,
                # 2026-12-07). Absent field (old Worker) keeps last-known.
                if "remaining_seconds" in resp:
                    self.state.adjustments_seconds = (
                        int(resp["remaining_seconds"])
                        - self.state.base_seconds
                        + self.state.consumed_seconds
                    )
                if "locked" in resp:
                    self.state.parent_locked = bool(resp["locked"])
                    if isinstance(resp.get("locked_at"), int):
                        if resp["locked_at"] != self.state.parent_locked_at \
                                and self.state.parent_locked:
                            # New panel lock beats parent mode (round 8).
                            self.parent_mode = False
                        self.state.parent_locked_at = resp["locked_at"]
                    if not self.state.parent_locked:
                        self.state.parent_lock_suppressed = False
                    elif (self.state.parent_locked_at
                            != self.state.suppressed_locked_at):
                        # A newer panel lock than the one PIN suppressed.
                        self.state.parent_lock_suppressed = False
                # Panel rest/reminder test triggers (verify the 90-min
                # rule in seconds). Each stamp fires once.
                rest_test_at = resp.get("rest_test_at")
                if isinstance(rest_test_at, int) and \
                        rest_test_at > self.state.last_rest_test_at:
                    self.state.last_rest_test_at = rest_test_at
                    if not self._resting():
                        self.state.rest_until_mono_ms = (
                            self.api.monotonic_ms() + REST_SECONDS * 1000)
                        if self.is_charlie() and not self.parent_mode:
                            self.do_lock(disconnect=False)
                reminder_test_at = resp.get("reminder_test_at")
                if isinstance(reminder_test_at, int) and \
                        reminder_test_at > self.state.last_reminder_test_at:
                    self.state.last_reminder_test_at = reminder_test_at
                    self._rest_reminder_minutes = 30
                    self._rest_reminder_at = time.monotonic()
                    if self.overlay is not None:
                        try:
                            self.overlay.show_rest_reminder(30)
                        except Exception:
                            pass
                # Emergency reset (panel button, user 2026-12-23): clear
                # rest/lock state and kill overlay processes in every
                # session — remote recovery when Charlie's login flashes
                # 时间用完了 despite remaining time.
                emergency_at = resp.get("emergency_at")
                if isinstance(emergency_at, int) and \
                        emergency_at > self.state.last_emergency_at:
                    self.state.last_emergency_at = emergency_at
                    self.state.rest_until_mono_ms = 0
                    self.state.streak_seconds = 0
                    self.state.rest_reminders_fired = ()
                    if self.state.parent_locked_at <= emergency_at:
                        self.state.parent_locked = False
                        self.state.parent_lock_suppressed = False
                    self.parent_mode = False
                    self.locked = False
                    self._write_status()
                    self._write_lock_marker()
                    self._emergency_kill_pending = True
                self.store.save(self.state)
        # Emergency overlay kill/relaunch outside state lock.
        if getattr(self, "_emergency_kill_pending", False):
            self._emergency_kill_pending = False
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/IM",
                         "AttentionTimeOverlay.exe", "/F"],
                        capture_output=True, timeout=10)
                    subprocess.run(
                        ["schtasks", "/run", "/tn",
                         "AttentionTimeOS-Overlay"],
                        capture_output=True, timeout=10)
                except Exception:
                    pass
        return bool(resp.get("ok"))

    def _warn(self, threshold_seconds: int) -> None:
        if threshold_seconds in self.state.warnings_fired:
            return
        self.state.warnings_fired = tuple(sorted(set(self.state.warnings_fired) | {threshold_seconds}))
        self.store.save(self.state)
        if self.overlay is not None:
            self.overlay.warn(threshold_seconds)

    def run(self) -> None:
        # Get a lease before metering anything: otherwise a fresh start
        # with lease_remaining == 0 would lock immediately (see core).
        self.sync()
        # Named-pipe PIN server for the production LockScreen. A start
        # failure only disables pipe unlock (the overlay then shows
        # "服务未响应"); Win+L + re-lock still enforce the lock.
        try:
            pipe_ok = self._pin_pipe.start(
                self.try_parent_pin, self.pin_lockout_status,
                self.try_rest_unlock,
                display_report_fn=self._pipe_display_report)
        except Exception as exc:
            pipe_ok = False
            print(f"warning: PIN pipe server raised ({exc}); "
                  "production LockScreen PIN unlock unavailable",
                  file=sys.stderr)
        if not pipe_ok:
            print("warning: PIN named-pipe server did not start; "
                  "production LockScreen PIN unlock unavailable",
                  file=sys.stderr)
        threading.Thread(target=self.relock_loop, daemon=True).start()
        threading.Thread(target=self._sync_loop, daemon=True).start()
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                print(f"warning: tick failed ({exc})", file=sys.stderr)
            time.sleep(TICK_SECONDS)

    def _sync_with_retry(self) -> None:
        """One heartbeat; on failure wait SYNC_RETRY_DELAY_SECONDS and
        retry exactly once (v0.9.26). A single transient timeout used
        to cost a whole extra 15 s cycle before panel actions (lock /
        add-time / emergency reset) could land."""
        try:
            if self.sync():
                return
        except Exception as exc:
            print(f"warning: sync failed ({exc})", file=sys.stderr)
        if self._stop.wait(SYNC_RETRY_DELAY_SECONDS):
            return
        try:
            self.sync()
        except Exception as exc:
            print(f"warning: sync retry failed ({exc})", file=sys.stderr)

    def _sync_loop(self) -> None:
        # Network on its own thread: offline heartbeat must not starve
        # the 1s tick (review 2026-12-24: ~11s wall credited as 1s,
        # lock marker stale, lock screen flicker).
        # Fixed cadence (v0.9.26): schedule against absolute deadlines
        # so heartbeat duration is deducted from the wait, not added.
        deadline = time.monotonic() + SYNC_SECONDS
        while not self._stop.is_set():
            delay = deadline - time.monotonic()
            if delay > 0 and self._stop.wait(delay):
                break
            self._sync_with_retry()
            deadline = next_sync_deadline(deadline, time.monotonic())

    def stop(self) -> None:
        self._stop.set()
        try:
            self._pin_pipe.stop()
        except Exception:
            pass
        with self._state_lock:
            self.store.save(self.state)


def main() -> int:
    config = load_config()
    api = WinApi(display_state_path=default_display_state_path())
    client = SyncClient(config["worker_url"], config["device_id"], config["device_token"])
    agent = Agent(config, api, client, StateStore(STATE_PATH))
    # Overlay runs in the user session; the SYSTEM service starts it via a
    # scheduled task (see install.ps1) that launches overlay_host.py.
    # When run interactively (testing), start it inline if Tkinter is present.
    if os.name == "nt" and "--no-ui" not in sys.argv:
        try:
            from overlay import CountdownOverlay, start_display_power_watcher
            import threading as _t

            _watcher = start_display_power_watcher(
                default_display_state_path())
            _overlay_holder = {}

            def _on_screen_off():
                # Black-cover 熄屏听 (v0.3.3, see overlay_host).
                if _watcher is not None:
                    _watcher.set_manual_off(True,reason='agent')
                ov = _overlay_holder.get("overlay")
                if ov is not None:
                    ov.show_black_cover(
                        lambda: _watcher.set_manual_off(False,reason='agent')
                        if _watcher is not None else None)

            def _on_parent():
                ov = _overlay_holder.get("overlay")
                if ov is not None:
                    ov.show_parent_pin(
                        lambda pin: agent.try_parent_pin(pin))
            overlay = CountdownOverlay(_on_screen_off, _on_parent)
            _overlay_holder["overlay"] = overlay
            agent.overlay = overlay  # type: ignore[attr-defined]
            _t.Thread(target=overlay.run, daemon=True).start()
        except Exception as exc:  # Tkinter unavailable: service still meters/locks
            print(f"overlay unavailable ({exc}); continuing headless", file=sys.stderr)
    agent.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
