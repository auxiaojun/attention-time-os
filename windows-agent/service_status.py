"""Service status + lock marker: the bridge from the SYSTEM service to
the user-session overlay.

THE BUGS THIS FIXES (2026-12-06, three-pass review of v0.2.0):
1. overlay_host.py polled state.bin for the countdown, but state.bin is
   DPAPI-encrypted with the SYSTEM key — the user session (Charlie)
   cannot decrypt it, so the production countdown could never update.
2. There was no IPC at all for the lock screen: in service mode
   agent.overlay is None, so the full-screen LockScreen with PIN entry
   never appeared in production. Only Win+L + re-lock enforced the
   lock; the parent could only unlock via Switch User or panel add-time.

HOW IT WORKS NOW (see also pin_pipe.py for the PIN channel):
- The service writes %ProgramData%\\AttentionTimeOS\\status.json every
  tick (1 s): remaining_seconds, paused, locked, date, agent_version,
  monotonic_ms. ONLY non-sensitive display data — no tokens, no PIN
  salt/hash, no usernames. Atomic write (tmp + replace). The directory
  is created by the installer with Users:Read, so the overlay can read
  it; the service only ever writes it.
- The service also writes lock.json every tick: {"locked": bool,
  "monotonic_ms": int}. The overlay polls it once a second and shows /
  dismisses the LockScreen. The lock itself is still enforced by the
  service (Win+L + re-lock loop); the file is only a UI signal.
- Freshness: both files carry monotonic_ms (GetTickCount64, same clock
  on both sides). A report older than 10 s is STALE. A stale status
  file means the overlay shows "剩余 --:--" (never a stale countdown
  presented as current). A stale lock marker means "not locked" for
  the UI only — a live service rewrites it every tick, so a stale
  marker means the service is gone, and Win+L still stands.

SECURITY NOTE (honest): both files live in a Users-readable directory
by design, so Charlie could read them (they contain nothing sensitive)
or even forge them. Forging status.json only changes what HIS OWN
countdown displays — metering and locking live in the service and
never read these files. Forging lock.json can only dismiss the lock
SCREEN; the workstation stays Win+L locked and the re-lock loop
re-locks within 1-2 s. Neither file is a bypass.
"""
from __future__ import annotations

import json
import os
import threading
import tempfile

STATUS_STALE_MS = 10_000  # older than this: treat as stale
LOCK_STALE_MS = 10_000
SERVICE_STATUS_DIR_NAME = "AttentionTimeOS"
STATUS_FILE_NAME = "status.json"
LOCK_FILE_NAME = "lock.json"

# Exact keys the service is allowed to publish. Anything else (tokens,
# PIN salt/hash, usernames) must NEVER appear here — write_service_status
# builds the payload itself, so callers cannot smuggle extra fields in.
STATUS_KEYS = frozenset({
    "remaining_seconds", "paused", "locked", "date",
    "agent_version", "monotonic_ms", "parent_mode",
    "resting", "rest_remaining_seconds", "rest_reminder_minutes",
    "warn_minutes",
})


def _service_status_dir() -> str:
    """%ProgramData%\\AttentionTimeOS on Windows; temp dir elsewhere
    (dev / tests only — never used by a real install)."""
    if os.name == "nt":
        base = os.environ.get("ProgramData", r"C:\ProgramData")
        return os.path.join(base, SERVICE_STATUS_DIR_NAME)
    return os.path.join(tempfile.gettempdir(),
                        "attention-time-os-" + SERVICE_STATUS_DIR_NAME)


def service_status_dir() -> str:
    """Directory holding status.json / lock.json (for the installer)."""
    return _service_status_dir()


def default_status_path() -> str:
    return os.path.join(_service_status_dir(), STATUS_FILE_NAME)


def default_lock_path() -> str:
    return os.path.join(_service_status_dir(), LOCK_FILE_NAME)


def _atomic_write_json(path: str, payload: dict) -> None:
    """Write JSON atomically (tmp + replace). Creates the parent dir if
    needed (best effort: the installer normally creates it). Raises
    OSError on failure; callers that must not crash catch it."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    data = json.dumps(payload, sort_keys=True).encode()
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{os.urandom(6).hex()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def write_service_status(path: str, *, remaining_seconds: int, paused: bool,
                         locked: bool, date: str, agent_version: str,
                         now_mono_ms: int, parent_mode: bool = False,
                         resting: bool = False,
                         rest_remaining_seconds: int = 0,
                         rest_reminder_minutes: int = 0, warn_minutes: int = 0) -> None:
    """Publish one status snapshot. Only the fixed, non-sensitive key
    set is ever written — there is no way to add extra fields."""
    _atomic_write_json(path, {
        "remaining_seconds": max(0, int(remaining_seconds)),
        "paused": bool(paused),
        "locked": bool(locked),
        "date": str(date),
        "agent_version": str(agent_version),
        "monotonic_ms": int(now_mono_ms),
        "parent_mode": bool(parent_mode),
        "resting": bool(resting),
        "rest_remaining_seconds": max(0, int(rest_remaining_seconds)),
        "rest_reminder_minutes": max(0, int(rest_reminder_minutes)),
        "warn_minutes": max(0, int(warn_minutes)),
    })


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def load_service_status(path: str) -> dict | None:
    """Read + strictly validate a status file. Returns the dict, or None
    if the file is missing, unreadable, not JSON, has extra/missing
    keys, or any field has the wrong type/range. Strictness matters:
    a forged or half-written file must never be displayed as fact."""
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read(65537))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if set(data.keys()) != set(STATUS_KEYS):
        return None
    if not _is_int(data["remaining_seconds"]) or data["remaining_seconds"] < 0:
        return None
    if not isinstance(data["paused"], bool):
        return None
    if not isinstance(data["locked"], bool):
        return None
    if not isinstance(data["date"], str) or len(data["date"]) != 10:
        return None
    if not isinstance(data["agent_version"], str) or not data["agent_version"]:
        return None
    if not _is_int(data["monotonic_ms"]) or data["monotonic_ms"] < 0:
        return None
    if not isinstance(data["parent_mode"], bool):
        return None
    if not isinstance(data["resting"], bool):
        return None
    if not _is_int(data["rest_remaining_seconds"]) or data["rest_remaining_seconds"] < 0:
        return None
    if not _is_int(data["rest_reminder_minutes"]) or data["rest_reminder_minutes"] < 0:
        return None
    if not _is_int(data.get("warn_minutes", 0)) or data.get("warn_minutes", 0) < 0:
        return None
    return data


def status_is_fresh(status: dict | None, now_mono_ms: int,
                    max_age_ms: int = STATUS_STALE_MS) -> bool:
    """True only for a well-formed status no older than ``max_age_ms``.

    A negative age (monotonic reset after reboot) counts as stale:
    after a reboot the service rewrites the file within 1 s, so a
    negative age means the file predates the boot and must not be
    trusted.
    """
    if status is None:
        return False
    age = now_mono_ms - status["monotonic_ms"]
    return 0 <= age <= max_age_ms


def write_lock_marker(path: str, *, locked: bool, now_mono_ms: int) -> None:
    """Publish the lock signal. Same atomic write as the status file."""
    _atomic_write_json(path, {
        "locked": bool(locked),
        "monotonic_ms": int(now_mono_ms),
    })


# --- Lock-UI heartbeat (overlay -> service) ---------------------------
# The service must NOT re-lock while the parent is typing the PIN on
# the LockScreen: after Charlie unlocks the workstation with his own
# password, the re-lock loop would otherwise fire within ~1 s and the
# parent could never type 4-8 digits. So while the LockScreen is up,
# the overlay writes this heartbeat once a second; the service's
# re-lock loop pauses while it is fresh. Killing the overlay stops
# the heartbeat, so the pause ends ~3 s later and the service
# re-locks — a killed overlay buys at most a few seconds, never a
# free session. The desktop is covered by the fullscreen LockScreen
# the whole time the heartbeat is fresh, so "not re-locking" does not
# mean "usable": it means "the lock UI is doing the locking".
LOCK_UI_FILE_NAME = "lock_ui.json"
LOCK_UI_STALE_MS = 3_000


def default_lock_ui_path() -> str:
    return os.path.join(_service_status_dir(), LOCK_UI_FILE_NAME)


def write_lock_ui_heartbeat(path: str, *, shown: bool,
                            now_mono_ms: int) -> None:
    """Publish whether the LockScreen is currently up. Atomic write."""
    _atomic_write_json(path, {
        "shown": bool(shown),
        "monotonic_ms": int(now_mono_ms),
    })


def load_lock_ui_heartbeat(path: str) -> dict | None:
    """Read + strictly validate a lock-UI heartbeat. None if missing,
    corrupt, or malformed."""
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read(65537))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if set(data.keys()) != {"shown", "monotonic_ms"}:
        return None
    if not isinstance(data["shown"], bool):
        return None
    if not _is_int(data["monotonic_ms"]) or data["monotonic_ms"] < 0:
        return None
    return data


def lock_ui_is_fresh(heartbeat: dict | None, now_mono_ms: int,
                     max_age_ms: int = LOCK_UI_STALE_MS) -> bool:
    """True only for a fresh heartbeat that says the LockScreen is up."""
    if heartbeat is None or not heartbeat["shown"]:
        return False
    age = now_mono_ms - heartbeat["monotonic_ms"]
    return 0 <= age <= max_age_ms


def load_lock_marker(path: str) -> dict | None:
    """Read + strictly validate a lock marker. None if missing, corrupt,
    or malformed (extra keys, wrong types)."""
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read(65537))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if set(data.keys()) != {"locked", "monotonic_ms"}:
        return None
    if not isinstance(data["locked"], bool):
        return None
    if not _is_int(data["monotonic_ms"]) or data["monotonic_ms"] < 0:
        return None
    return data


def lock_is_active(marker: dict | None, now_mono_ms: int,
                   max_age_ms: int = LOCK_STALE_MS) -> bool:
    """True only for a fresh marker that says locked. A stale marker
    means the service is not rewriting it (crashed / stopped); the UI
    then stands down — Win+L still enforces the lock, and a live
    service rewrites the marker every tick, so a live lock never goes
    stale in practice."""
    if marker is None or not marker["locked"]:
        return False
    age = now_mono_ms - marker["monotonic_ms"]
    return 0 <= age <= max_age_ms
