"""Display power-state report: the bridge between the user-session
overlay (which CAN see the OS display state) and the SYSTEM service
(session 0, which CANNOT).

THE BUG THIS FIXES (2026-12-06): WinApi.display_on() returned an
in-memory flag that nothing ever updated — no power-notification
thread was ever started, no RegisterPowerSettingNotification existed
anywhere — so on a real laptop display_on() was always True (unless
the workstation was locked). Tapping 熄屏听 (SC_MONITORPOWER) therefore
did NOT stop metering; screen-off audio kept counting. The rule is:
count iff ANY display is on; pause iff ALL displays are off.

HOW IT WORKS NOW:
- The overlay (user session, owns a window) runs DisplayPowerWatcher
  (see overlay.py): it registers WM_POWERBROADCAST /
  RegisterPowerSettingNotification for GUID_CONSOLE_DISPLAY_STATE
  (0 = all displays off, 1 = on, 2 = dimmed), writes the state to a
  small JSON file on every change, AND refreshes the file every 2 s
  with the last known state plus the user session's idle time. The
  refresh matters: without it the report goes stale 10 s after the
  screens turn off and metering would resume (v0.2.5 fix — the
  watcher originally wrote only on change). The idle field exists
  because the SYSTEM service cannot measure console-session idle
  itself; the parent-mode idle timeout reads it from here.
- The service polls that file once a tick (1 s) and treats it as the
  display state. Stale (>10 s), missing, corrupt or malformed reports
  are treated as display ON — fail closed, keep counting. Killing the
  overlay therefore cannot grant free time; it only loses the pause
  benefit (within 10 s the service reverts to counting).
- The file lives in %ProgramData%\\AttentionTimeOS (created by the
  installer with Users:Modify, so the user-session overlay can write
  it). The service only ever READS it.

KNOWN LIMIT (honest): the file is user-writable by design, so a user
who finds it could forge {"on": false} and pause metering. That takes
knowing the undocumented location + format; the lease still caps how
much can be spent while the service believes the screen is off, and
the file is NOT a lock bypass (a locked machine stays locked). The
proper hardening is a service-side WinSta0 power watcher (Phase 1.1):
a SYSTEM service CAN create a hidden window on the interactive window
station and receive the same notification without any shared file.

OTHER KNOWN AMBIGUITY (unchanged): an external monitor powered off at
its own button may still be reported ON by the OS (the GPU still
outputs a signal; the monitor just does not show it). The mitigation
is unchanged: use the overlay's 熄屏听 button, which powers all
displays off through the OS (SC_MONITORPOWER) — that state IS
detectable via this notification. Brightness 0 is NOT screen off.
"""
from __future__ import annotations

import json
import os
import threading
import struct
import tempfile
import time

# GUID_CONSOLE_DISPLAY_STATE {6FE69556-704A-47A0-8F24-C28D936FDA47}
# Payload DWORD: 0 = off, 1 = on, 2 = dimmed. Dimmed is treated as ON
# (fail closed: the screen is still visible).
GUID_CONSOLE_DISPLAY_STATE = "{6FE69556-704A-47A0-8F24-C28D936FDA47}"

# The same GUID as it appears in memory (a Windows GUID struct):
# Data1/Data2/Data3 little-endian, Data4 as-is.
CONSOLE_DISPLAY_STATE_GUID_BYTES = (
    struct.pack("<IHH", 0x6FE69556, 0x704A, 0x47A0)
    + bytes.fromhex("8F24C28D936FDA47")
)

DISPLAY_STATE_STALE_MS = 10_000  # older than this: treat as display ON
DISPLAY_STATE_DIR_NAME = "AttentionTimeOS"
DISPLAY_STATE_FILE_NAME = "display_state.json"


def guid_string_to_bytes(guid: str) -> bytes:
    """Parse "{XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX}" into Windows GUID bytes.

    Raises ValueError on a malformed string. The byte layout is the
    in-memory GUID struct, NOT the hex of the display string.
    """
    s = guid.strip().strip("{}")
    parts = s.split("-")
    if len(parts) != 5 or [len(p) for p in parts] != [8, 4, 4, 4, 12]:
        raise ValueError(f"malformed GUID: {guid!r}")
    return (
        struct.pack("<IHH", int(parts[0], 16), int(parts[1], 16),
                    int(parts[2], 16))
        + bytes.fromhex(parts[3] + parts[4])
    )


def parse_console_display_state(guid_bytes: bytes, data: bytes) -> bool | None:
    """Parse one POWERBROADCAST_SETTING payload.

    ``guid_bytes`` is the 16-byte PowerSetting GUID from the struct,
    ``data`` is the Data bytes (first DWORD is the display state).
    Returns True (on) / False (off), or None if the payload is not a
    console-display-state notification or is malformed. Dimmed (2)
    returns True: the screen is still visible, so fail closed.
    """
    if not isinstance(guid_bytes, (bytes, bytearray)) or len(guid_bytes) != 16:
        return None
    if bytes(guid_bytes) != CONSOLE_DISPLAY_STATE_GUID_BYTES:
        return None
    if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
        return None
    value = struct.unpack_from("<I", bytes(data), 0)[0]
    if value == 0:
        return False
    if value in (1, 2):
        return True
    return None  # unknown state value: caller treats as ON


def monotonic_ms() -> int:
    """Milliseconds since boot (GetTickCount64 on Windows).

    Same clock the service uses (winapi.WinApi.monotonic_ms delegates
    here), so staleness comparisons between the overlay's report and
    the service's clock are apples-to-apples. Off Windows: time.monotonic.
    """
    if os.name == "nt":
        import ctypes
        return int(ctypes.windll.kernel32.GetTickCount64())
    return time.monotonic_ns() // 1_000_000


def default_display_state_path() -> str:
    """Where the overlay writes and the service reads the display report.

    Windows: %ProgramData%\\AttentionTimeOS\\display_state.json
    (installer-created, Users:Modify). Anywhere else: the temp dir
    (dev / tests only — never used by a real install).
    """
    if os.name == "nt":
        base = os.environ.get("ProgramData", r"C:\ProgramData")
        return os.path.join(base, DISPLAY_STATE_DIR_NAME, DISPLAY_STATE_FILE_NAME)
    return os.path.join(tempfile.gettempdir(),
                        "attention-time-os-" + DISPLAY_STATE_FILE_NAME)


def display_state_dir() -> str:
    """Directory holding the display-state file (for the installer)."""
    return os.path.dirname(default_display_state_path())


def write_display_state(path: str, on: bool, now_mono_ms: int,
                        idle_ms: int | None = None) -> None:
    """Atomically write {"on": bool, "monotonic_ms": int} to ``path``.

    ``idle_ms`` (ms since last keyboard/mouse input IN THE USER
    SESSION) rides along when given: the SYSTEM service cannot measure
    console-session idle itself (GetLastInputInfo is per-session), so
    the overlay reports it for the parent-mode idle timeout.
    Creates the parent directory if needed (best effort: the installer
    normally creates it with the right ACLs). Raises OSError on failure;
    callers that must not crash (the watcher) catch it and fall back.
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    data = {"on": bool(on), "monotonic_ms": int(now_mono_ms)}
    if idle_ms is not None:
        data["idle_ms"] = max(0, int(idle_ms))
    payload = json.dumps(data, sort_keys=True).encode()
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{os.urandom(6).hex()}.tmp"
    with open(tmp, "wb") as f:
        f.write(payload)
    os.replace(tmp, path)


def load_display_report(path: str) -> dict | None:
    """Read the display report file. Returns the dict, or None if the
    file is missing, unreadable, not JSON, or malformed. No staleness
    check here — see display_on_from_report."""
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read(65537))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("on"), bool):
        return None
    if (isinstance(data.get("monotonic_ms"), bool)
            or not isinstance(data.get("monotonic_ms"), int)):
        return None
    # idle_ms is optional (older overlays do not send it); a malformed
    # one is dropped, not fatal to the display decision.
    if "idle_ms" in data and (isinstance(data["idle_ms"], bool)
                              or not isinstance(data["idle_ms"], int)
                              or data["idle_ms"] < 0):
        del data["idle_ms"]
    return data


def display_on_from_report(report: dict | None, now_mono_ms: int,
                           max_age_ms: int = DISPLAY_STATE_STALE_MS) -> bool:
    """Decide "is any display on" from a report (fail closed).

    True if there is no report, the report is stale (older than
    ``max_age_ms`` by monotonic time — including a monotonic reset,
    which makes the age negative and therefore stale), or the report
    says on. False ONLY for a fresh report that says off.
    """
    if report is None:
        return True
    age = now_mono_ms - report["monotonic_ms"]
    if age < 0 or age > max_age_ms:
        return True
    return bool(report["on"])


def read_display_on(path: str, now_mono_ms: int,
                    max_age_ms: int = DISPLAY_STATE_STALE_MS) -> bool:
    """One-call helper for the service: True unless a fresh report says off."""
    return display_on_from_report(load_display_report(path), now_mono_ms,
                                  max_age_ms)


def idle_ms_from_report(report: dict | None, now_mono_ms: int,
                        max_age_ms: int = DISPLAY_STATE_STALE_MS) -> int | None:
    """Console-session idle ms from a fresh report, else None.

    The reported idle keeps growing after the report was written, so
    the report's age is added. None (no report / stale / no idle_ms)
    means "unknown" — the caller must fail safe (parent mode times
    out), never assume the user is active."""
    if report is None or "idle_ms" not in report:
        return None
    age = now_mono_ms - report["monotonic_ms"]
    if age < 0 or age > max_age_ms:
        return None
    return report["idle_ms"] + age
