"""Attention Time OS — Windows agent core logic (pure, no Windows APIs).

Everything in this module is unit-testable on Linux with mocks.
Windows-only calls live in winapi.py; the service loop in agent.py.

Confirmed rules (2026-12-06, requirements v0.1):
- Pool day is America/New_York calendar date; Mon-Fri 90 min, Sat-Sun 180 min.
- Meter ONLY visual Attention Time: screen ON counts; screen OFF counts 0,
  even if whitelisted audio (LX Music) is playing. Brightness 0 != screen off.
- Only Charlie's Windows session is metered; parent sessions are exempt.
- Lease: 30 min max per device, renewed every 60 s while online.
  Offline, the device locks when its lease is exhausted.
- Warnings at 15 / 5 / 1 min remaining. No earn-time mechanism.
- Day rollover NEVER trusts the wall clock: the pool day is anchored to
  (server date, server unix time, monotonic ms) from the last heartbeat
  (see estimated_date_ny). Changing the system date offline cannot grant
  a new day; the day only advances when monotonic time actually carries
  it past NY midnight, or when the server confirms a new date.
"""
from __future__ import annotations

import hashlib
import hmac as hmac_mod
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
WEEKDAY_LIMIT_MINUTES = 90
WEEKEND_LIMIT_MINUTES = 180
LEASE_MINUTES = 30
HEARTBEAT_INTERVAL_SECONDS = 60
WARNING_THRESHOLDS_SECONDS = (15 * 60, 5 * 60, 1 * 60)  # 15 / 5 / 1 min
PARENT_MODE_IDLE_TIMEOUT_SECONDS = 150  # 2.5 min (spec: 2-3 min)
RELOCK_POLL_SECONDS = 1  # re-lock check interval when balance is 0


# --- Configurable usernames -------------------------------------------
# Usernames are NOT fixed at install time. The installer only supplies
# INITIAL values (config.json). The server copy (family_settings) is
# authoritative; the agent applies it on every heartbeat (~60 s) with no
# restart/reinstall. The pool is family-level, so a username change never
# resets it. Offline, the agent keeps the last-known mapping from state.
import re as _re

_USERNAME_RE = _re.compile(r'^[^/\\:*?"<>|\x00-\x1f]{1,64}$')


def normalize_username(value: object) -> str | None:
    """Lower-cased Windows username, or None if invalid/empty."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s.lower() if _USERNAME_RE.match(s) else None


def parse_username_mapping(payload: object) -> tuple[str, tuple[str, ...]] | None:
    """Parse a server settings payload ({charlie_username, parent_usernames}).
    parent_usernames may be a list or a comma-separated string.
    Returns (charlie_lower, parents_lower_tuple) or None if invalid."""
    if not isinstance(payload, dict):
        return None
    charlie = normalize_username(payload.get("charlie_username"))
    if charlie is None:
        return None
    raw = payload.get("parent_usernames")
    items: list[str] = []
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, list):
        items = [x for x in raw if isinstance(x, str)]
    else:
        return None
    if len(items) == 0 or len(items) > 4:
        return None
    parents: list[str] = []
    seen: set[str] = set()
    for item in items:
        n = normalize_username(item)
        if n is None:
            return None
        if n not in seen:
            seen.add(n)
            parents.append(n)
    if not parents:
        return None
    return charlie, tuple(parents)


@dataclass
class UsernameMapping:
    """Last-known server username mapping (persisted in state.bin)."""
    charlie: str = "charlie"
    parents: tuple[str, ...] = ()


def today_ny(now: datetime | None = None) -> str:
    """Calendar date (YYYY-MM-DD) in America/New_York. Never uses the local TZ.

    WARNING: this reads the WALL CLOCK. It is used ONLY to seed a day anchor
    once (first run / legacy state) and to detect/report tampering. It must
    NEVER decide a day rollover — that is estimated_date_ny's job.
    """
    now = now or datetime.now(NY)
    return now.astimezone(NY).strftime("%Y-%m-%d")


_DATE_RE = _re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_date_str(value: object) -> bool:
    """True iff value is a real YYYY-MM-DD calendar date."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def estimated_date_ny(anchor_date: str, anchor_server_unix: int,
                      anchor_monotonic_ms: int,
                      now_monotonic_ms: int) -> str | None:
    """NY calendar date implied by MONOTONIC elapsed time since an anchor.

    Anchor = (server NY date, server unix time, monotonic ms) captured
    together at a heartbeat (or once at first-run seeding). The estimate is
    the NY date of ``anchor_server_unix + (now_mono - anchor_mono)/1000``.
    The wall clock is never read here, so moving the system date cannot
    move this date.

    Returns None if the anchor is invalid (bad date, non-positive unix
    time, negative monotonic values). If ``now_mono < anchor_mono`` the
    monotonic clock was reset (reboot: GetTickCount64 restarts at 0) — the
    elapsed time since the anchor is unknowable, so the anchor date is
    returned: never roll forward on unknown time, never roll backward.
    """
    if not _valid_date_str(anchor_date):
        return None
    if (isinstance(anchor_server_unix, bool)
            or not isinstance(anchor_server_unix, int)
            or anchor_server_unix <= 0):
        return None
    if (isinstance(anchor_monotonic_ms, bool)
            or not isinstance(anchor_monotonic_ms, int)
            or anchor_monotonic_ms < 0
            or isinstance(now_monotonic_ms, bool)
            or not isinstance(now_monotonic_ms, int)
            or now_monotonic_ms < 0):
        return None
    if now_monotonic_ms < anchor_monotonic_ms:
        return anchor_date  # reboot: monotonic reset; elapsed time unknown
    try:
        elapsed_s = (now_monotonic_ms - anchor_monotonic_ms) // 1000
        return datetime.fromtimestamp(anchor_server_unix + elapsed_s,
                                      tz=NY).strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return None


def parse_day_anchor(payload: object) -> tuple[str, int] | None:
    """Parse a heartbeat response's day anchor ({date, server_time_unix}).

    Returns (server NY date, server unix seconds) or None if absent/invalid.
    The unix value must be in a sane range (2023-01-01 .. 2100-01-01) so a
    milliseconds value sent by mistake is rejected rather than trusted.
    """
    if not isinstance(payload, dict):
        return None
    date = payload.get("date")
    unix = payload.get("server_time_unix")
    if not _valid_date_str(date):
        return None
    if (isinstance(unix, bool) or not isinstance(unix, int)
            or unix < 1672531200 or unix > 4102444800):
        return None
    return date, unix


def date_noon_unix_ny(date_str: str) -> int:
    """Unix time of 12:00 NY on the given YYYY-MM-DD date.

    Used ONLY to seed a legacy anchor self-consistently (see agent.py):
    the anchor then claims the day started at noon, so the next midnight
    arrives after ~12 h of monotonic time. Raises ValueError on a bad date.
    """
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return int(dt.replace(hour=12, tzinfo=NY).timestamp())


def base_limit_seconds_for_date(date_str: str) -> int:
    """Base allowance (seconds) for a given YYYY-MM-DD NY date.
    Raises ValueError on a bad date."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=NY)
    return base_limit_seconds(dt)


def is_weekend_ny(now: datetime | None = None) -> bool:
    now = (now or datetime.now(NY)).astimezone(NY)
    return now.weekday() >= 5  # Sat=5, Sun=6


def base_limit_seconds(now: datetime | None = None) -> int:
    return (WEEKEND_LIMIT_MINUTES if is_weekend_ny(now) else WEEKDAY_LIMIT_MINUTES) * 60


def remaining_seconds(base: int, adjustments: int, consumed: int) -> int:
    """Shared-pool balance. Never negative; adjustments may be negative."""
    return max(0, base + adjustments - consumed)


def lease_to_issue(remaining: int, lease_minutes: int = LEASE_MINUTES) -> int:
    """Lease granted on heartbeat: min(lease size, remaining pool), 0 if none."""
    if remaining <= 0:
        return 0
    return min(lease_minutes * 60, remaining)


def should_lock(remaining: int, lease_remaining: int, parent_locked: bool,
                is_charlie: bool, display_on: bool,
                lease_issued: bool = True, paused: bool = False,
                parent_mode: bool = False) -> bool:
    """Lock iff Charlie is the active user and there is no spendable time.
    Parent sessions never lock. Note: display state does NOT suppress
    the lock — at 0 the machine locks even with the screen off (Win+L
    does not stop audio; Charlie finds it locked when he wakes the
    screen). That is the fail-closed behaviour; the lock does not wait
    for the screen to come back on.
    lease_issued=False (no heartbeat yet, e.g. just started) means the
    lease check is skipped — the agent syncs immediately on start, so a
    device with pool remaining must not lock before its first lease.
    In Safe Mode the agent passes lease_issued=True (see agent.tick),
    removing that grace.
    paused=True (parent pressed Pause in the panel) suppresses every
    time-expiry lock: the remaining balance is frozen, so there is nothing
    to lock for — EXCEPT a parent forced lock (parent_locked), which
    still locks. Pausing never unlocks a machine that is already locked.
    """
    if not is_charlie or parent_mode:
        return False
    if parent_locked:
        return True
    if paused:
        return False
    if remaining <= 0:
        return True
    # Offline lease exhausted: no spendable credit left even if pool > 0.
    # (Online, the heartbeat renews the lease before this can trigger.)
    if lease_issued and lease_remaining <= 0:
        return True
    return False


def should_count(display_on: bool, is_charlie: bool, parent_mode: bool,
                 locked: bool, paused: bool = False) -> bool:
    """Meter this tick? Only Charlie, screen on, not in parent mode, not
    locked, and not paused (parent pressed Pause in the panel). While
    paused the computer stays usable and nothing is deducted."""
    return bool(display_on and is_charlie and not parent_mode
                and not locked and not paused)


def parse_paused(payload: object) -> bool | None:
    """Parse a heartbeat response's pause flag ({paused: bool}).

    Returns True/False, or None if the field is absent or not a real
    boolean (old Worker, or a malformed payload) — the caller then keeps
    its last-known paused state instead of guessing.
    """
    if not isinstance(payload, dict):
        return None
    paused = payload.get("paused")
    if isinstance(paused, bool):
        return paused
    return None


def warnings_to_fire(previous_remaining: int, new_remaining: int) -> list[int]:
    """Thresholds crossed between two readings (each fires once per day;
    the caller tracks which already fired). Returns thresholds in seconds."""
    fired = []
    for t in WARNING_THRESHOLDS_SECONDS:
        if previous_remaining > t >= new_remaining:
            fired.append(t)
    return fired


def format_remaining(seconds: int) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# --- Parent PIN: PBKDF2-HMAC-SHA256, never store the PIN itself. ---
# The PIN is set at install time, but it is NOT fixed there: the parent
# panel can change it (POST /parent/change-pin). The Worker hashes the new
# PIN with the SAME parameters as hash_pin below (PBKDF2-HMAC-SHA256,
# 200_000 iterations, 16-byte salt) and pushes salt+hash to the agent on
# the next heartbeat; the agent applies it to config.json with no
# reinstall. The PIN itself is never stored, logged, or returned by the
# server — only salt+hash travel, and only to the device (never to the
# panel). A forgotten PIN has no recovery: reinstall and set a new one.

_PIN_RE = _re.compile(r"^[0-9]{4,8}$")  # ASCII digits only: Python's \d
# would also match full-width digits, but the Worker's /^\d{4,8}$/ and the
# panel's check are ASCII-only, so all three must agree.
_HEX_RE = _re.compile(r"^[0-9a-fA-F]+$")


def validate_pin(pin: object) -> bool:
    """True iff pin is a string of 4–8 ASCII digits."""
    return isinstance(pin, str) and _PIN_RE.match(pin) is not None


def parse_pin_mapping(payload: object) -> tuple[str, str] | None:
    """Parse a server PIN payload ({pin_salt_hex, pin_hash_hex}).
    Returns (salt_hex_lower, hash_hex_lower) or None if absent/invalid.
    Salt must be 16 bytes (32 hex chars), hash 32 bytes (64 hex chars)."""
    if not isinstance(payload, dict):
        return None
    salt = payload.get("pin_salt_hex")
    h = payload.get("pin_hash_hex")
    if not isinstance(salt, str) or not isinstance(h, str):
        return None
    if len(salt) != 32 or len(h) != 64:
        return None
    if not _HEX_RE.match(salt) or not _HEX_RE.match(h):
        return None
    return salt.lower(), h.lower()


def hash_pin(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, 200_000).hex()


def verify_pin(pin: str, salt_hex: str, expected_hex: str) -> bool:
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    return hmac_mod.compare_digest(hash_pin(pin, salt), expected_hex)


# --- Parent PIN brute-force lockout (2026-12-06 fix) ---
# The lock screen previously had no attempt counting at all: a 4-digit
# PIN has only 10,000 combinations. Now, after 5 consecutive failed
# attempts PIN entry locks for 5 minutes; each further block doubles
# the wait (5 -> 10 -> 20 -> 30 min, capped at 30 min). A correct PIN
# resets everything immediately. The state lives in DayState and is
# persisted in state.bin, so restarting the overlay or the agent does
# NOT clear it. The panel PIN-change path (panel-password auth) is a
# separate path and is NOT affected by the lockout.
# Times are MONOTONIC milliseconds (GetTickCount64), never the wall
# clock, so moving the system clock cannot shorten a lockout. After a
# reboot the monotonic clock resets to ~0, so a lockout in progress
# stays in force until the new uptime reaches the stored expiry — at
# most the lockout's remaining duration of uptime, fail closed.
# Failed attempts never log the PIN value (nothing here logs at all).
PIN_MAX_ATTEMPTS = 5
PIN_LOCKOUT_BASE_SECONDS = 300    # 5 min for the first block
PIN_LOCKOUT_CAP_SECONDS = 1800    # 30 min cap


def pin_lockout_delay_seconds(level: int) -> int:
    """Wait for the (level+1)-th lockout: 300, 600, 1200, then 1800 (cap)."""
    delay = PIN_LOCKOUT_BASE_SECONDS * (1 << max(0, int(level)))
    return min(delay, PIN_LOCKOUT_CAP_SECONDS)


def pin_lockout_remaining(state: "DayState", now_mono_ms: int) -> tuple[bool, int]:
    """(is_locked_out, seconds_remaining). Remaining is rounded UP so a
    lockout with 1 ms left still shows as 1 second, never as 0 while
    still locked. An expired or absent lockout returns (False, 0)."""
    until = state.pin_lockout_until_mono_ms
    if until <= 0:
        return False, 0
    remaining_ms = until - now_mono_ms
    if remaining_ms <= 0:
        return False, 0
    # Reboot trap (review 2026-12-24): monotonic resets at reboot, so a
    # lockout stamped at 20 days uptime would reject the correct PIN
    # for 20 days after reboot. Cap at the max lockout duration.
    if remaining_ms > 30 * 60 * 1000:
        state.pin_lockout_until_mono_ms = now_mono_ms + 30 * 60 * 1000
        remaining_ms = 30 * 60 * 1000
    return True, (remaining_ms + 999) // 1000


def record_pin_failure(state: "DayState", now_mono_ms: int) -> bool:
    """Record one failed PIN attempt. Returns True if this failure
    triggered a lockout (the caller then persists the state and shows
    the lockout message). The failed-attempt counter resets to 0 when
    a lockout triggers, so the next block always takes 5 fresh failures.
    """
    state.pin_failed_attempts += 1
    if state.pin_failed_attempts >= PIN_MAX_ATTEMPTS:
        delay_s = pin_lockout_delay_seconds(state.pin_lockout_level)
        state.pin_lockout_until_mono_ms = now_mono_ms + delay_s * 1000
        state.pin_lockout_level += 1
        state.pin_failed_attempts = 0
        return True
    return False


def reset_pin_lockout(state: "DayState") -> None:
    """Clear all lockout state (called on a correct PIN)."""
    state.pin_failed_attempts = 0
    state.pin_lockout_until_mono_ms = 0
    state.pin_lockout_level = 0


@dataclass
class DayState:
    """Local per-day accounting (mirrored to the server on heartbeat)."""
    date: str
    base_seconds: int
    adjustments_seconds: int = 0
    consumed_seconds: int = 0          # screen-on seconds counted locally
    lease_remaining_seconds: int = 0
    lease_id: int | None = None
    parent_locked: bool = False
    # Parent entered the PIN on the lock screen while a panel forced
    # lock was on: suppress that forced lock locally until the server
    # flag is seen off (then a later panel lock works again). Without
    # this, PIN unlock -> Windows login -> tick re-locks instantly,
    # looping forever (found live 2026-12-23).
    parent_lock_suppressed: bool = False
    # Server stamp (unix s) of the current panel forced lock, and of
    # the one the PIN suppressed. A NEW panel lock has a newer stamp
    # and must bite again — suppression is per-lock, not forever
    # (live bug 2026-12-23: later panel locks did nothing).
    parent_locked_at: int = 0
    suppressed_locked_at: int = 0
    # Forced rest (2026-12-23 user spec): after 90 min continuous
    # counted screen time, lock 10 min; unlock button enables when
    # the rest ends. Reminders at 30/20/10/1 min before the rest.
    streak_seconds: int = 0
    rest_until_mono_ms: int = 0
    rest_reminders_fired: tuple[int, ...] = ()
    last_rest_test_at: int = 0
    last_reminder_test_at: int = 0
    last_emergency_at: int = 0
    warnings_fired: tuple[int, ...] = ()
    # Paused by the parent in the panel (POST /parent/pause): metering
    # stops but the computer stays usable — this is NOT a lock. Per-day:
    # a new pool day always starts paused=False (see agent._new_day), so
    # a pause can never leak into tomorrow and silently eat a day.
    # Persisted in state.bin: offline, the agent keeps the last-known
    # paused state until the next heartbeat.
    paused: bool = False
    stopped: bool = False  # permanent stop, survives midnight
    # Last-known server username mapping (offline fallback). The pool is
    # NOT tied to these names — changing them never resets consumed_seconds.
    charlie_username: str = "charlie"
    parent_usernames: tuple[str, ...] = ()
    # Day anchor: (server NY date, server unix time, monotonic ms) captured
    # together at the last heartbeat (or once at first-run seeding). The
    # pool day is derived from this + monotonic elapsed time ONLY — the
    # wall clock can never move the day. anchor_server_unix == 0 means
    # "no anchor yet" (legacy state file predating this field).
    anchor_date: str = ""
    anchor_server_unix: int = 0
    anchor_monotonic_ms: int = 0
    # Parent PIN brute-force lockout (see record_pin_failure above).
    # Persisted in state.bin: restarting the overlay or the agent does
    # NOT clear it. Carried across day rollovers by agent._new_day.
    # Times are monotonic ms (GetTickCount64), never the wall clock.
    pin_failed_attempts: int = 0
    pin_lockout_until_mono_ms: int = 0
    pin_lockout_level: int = 0

    @property
    def remaining(self) -> int:
        return remaining_seconds(self.base_seconds, self.adjustments_seconds,
                                 self.consumed_seconds)

    def spendable(self) -> int:
        """Seconds the device may still spend right now (pool AND lease)."""
        return min(self.remaining, self.lease_remaining_seconds)


# TEMPORARY TEST BUILD v0.9.27 (2026-12-26): rest after 1 min, rest 2 min,
# reminders paused, for real-machine verification. RESTORE after test:
# REST_AFTER_SECONDS=90*60, REST_SECONDS=10*60, REST_REMINDER_MINUTES=(30,20,10,1)
REST_AFTER_SECONDS = 1 * 60
REST_SECONDS = 2 * 60
REST_REMINDER_MINUTES = ()
# A real break of this long (screen off / paused / away) resets the
# continuous-use streak, same as completing the forced rest.
REST_BREAK_RESET_SECONDS = 10 * 60
