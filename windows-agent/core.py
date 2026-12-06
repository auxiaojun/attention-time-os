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
    """Calendar date (YYYY-MM-DD) in America/New_York. Never uses the local TZ."""
    now = now or datetime.now(NY)
    return now.astimezone(NY).strftime("%Y-%m-%d")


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
                lease_issued: bool = True) -> bool:
    """Lock iff Charlie is the active user and there is no spendable time.
    Parent sessions never lock; a screen-off session does not need a lock
    (audio keeps playing) — the lock fires when the screen comes back on.
    lease_issued=False (no heartbeat yet, e.g. just started) means the
    lease check is skipped — the agent syncs immediately on start, so a
    device with pool remaining must not lock before its first lease.
    """
    if not is_charlie:
        return False
    if parent_locked:
        return True
    if remaining <= 0:
        return True
    # Offline lease exhausted: no spendable credit left even if pool > 0.
    # (Online, the heartbeat renews the lease before this can trigger.)
    if lease_issued and lease_remaining <= 0:
        return True
    return False


def should_count(display_on: bool, is_charlie: bool, parent_mode: bool,
                 locked: bool) -> bool:
    """Meter this tick? Only Charlie, screen on, not in parent mode, not locked."""
    return bool(display_on and is_charlie and not parent_mode and not locked)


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
    warnings_fired: tuple[int, ...] = ()
    # Last-known server username mapping (offline fallback). The pool is
    # NOT tied to these names — changing them never resets consumed_seconds.
    charlie_username: str = "charlie"
    parent_usernames: tuple[str, ...] = ()

    @property
    def remaining(self) -> int:
        return remaining_seconds(self.base_seconds, self.adjustments_seconds,
                                 self.consumed_seconds)

    def spendable(self) -> int:
        """Seconds the device may still spend right now (pool AND lease)."""
        return min(self.remaining, self.lease_remaining_seconds)
