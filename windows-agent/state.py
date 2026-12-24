"""Local state for the Windows agent: encrypted-at-rest on Windows.

On Windows the state file is protected with DPAPI (CryptProtectData, user
= SYSTEM when run as a service, so a standard user cannot decrypt it).
Off Windows (dev/tests) it falls back to JSON + HMAC-SHA256 integrity —
that fallback is NOT encryption and must never be used on a real machine;
it exists only so the code imports and tests on Linux.

Contents: today's date, base/adjustments/consumed seconds, lease id +
remaining, warnings already fired, parent PIN salt+hash (PIN never stored).
No tokens are stored in plaintext anywhere in this file: the device token
is kept in config.json with NTFS ACLs (SYSTEM + Administrators only).
"""
from __future__ import annotations

import base64
import hashlib
import hmac as hmac_mod
import json
import os
import threading

from core import DayState

_STATE_KEY = b"attention-time-os-state-v1"


def _dpapi_available() -> bool:
    return os.name == "nt"


def _dpapi_protect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32
    blob_in = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("CryptProtectData failed")
    out = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return out


def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32
    blob_in = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("CryptUnprotectData failed")
    out = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return out


def _fallback_protect(data: bytes) -> bytes:
    # Dev-only: integrity, not confidentiality. The HMAC key is per-machine
    # best effort (machine GUID is not available on Linux).
    tag = hmac_mod.new(_STATE_KEY, data, hashlib.sha256).digest()
    return base64.b64encode(tag + data)


def _fallback_unprotect(blob: bytes) -> bytes:
    raw = base64.b64decode(blob)
    tag, data = raw[:32], raw[32:]
    if not hmac_mod.compare_digest(tag, hmac_mod.new(_STATE_KEY, data, hashlib.sha256).digest()):
        raise ValueError("state file integrity check failed (tampered or wrong machine)")
    return data


class StateStore:
    def __init__(self, path: str):
        self.path = path

    def save(self, state: DayState) -> None:
        payload = json.dumps({
            "date": state.date, "base_seconds": state.base_seconds,
            "adjustments_seconds": state.adjustments_seconds,
            "consumed_seconds": state.consumed_seconds,
            "lease_remaining_seconds": state.lease_remaining_seconds,
            "lease_id": state.lease_id, "parent_locked": state.parent_locked,
            "parent_lock_suppressed": state.parent_lock_suppressed,
            "parent_locked_at": state.parent_locked_at,
            "suppressed_locked_at": state.suppressed_locked_at,
            "streak_seconds": state.streak_seconds,
            "rest_until_mono_ms": state.rest_until_mono_ms,
            "rest_reminders_fired": list(state.rest_reminders_fired),
            "last_rest_test_at": state.last_rest_test_at,
            "last_reminder_test_at": state.last_reminder_test_at,
            "last_emergency_at": state.last_emergency_at,
            "paused": state.paused,
            "stopped": state.stopped,
            "warnings_fired": list(state.warnings_fired),
            "charlie_username": state.charlie_username,
            "parent_usernames": list(state.parent_usernames),
            # Day anchor (monotonic + server date). See core.estimated_date_ny.
            # A legacy state.bin predating these fields loads with anchor
            # unset ("" / 0 / 0); agent.py seeds it once on load.
            "anchor_date": state.anchor_date,
            "anchor_server_unix": state.anchor_server_unix,
            "anchor_monotonic_ms": state.anchor_monotonic_ms,
            # Parent PIN brute-force lockout (core.record_pin_failure).
            # Persisted so restarting the overlay/agent does NOT clear a
            # lockout; legacy files load with all three at 0 (unlocked).
            "pin_failed_attempts": state.pin_failed_attempts,
            "pin_lockout_until_mono_ms": state.pin_lockout_until_mono_ms,
            "pin_lockout_level": state.pin_lockout_level,
        }, sort_keys=True).encode()
        blob = _dpapi_protect(payload) if _dpapi_available() else _fallback_protect(payload)
        tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.{os.urandom(6).hex()}.tmp"
        with open(tmp, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def load(self) -> DayState | None:
        if not os.path.exists(self.path):
            return None
        try:
            with open(self.path, "rb") as f:
                blob = f.read()
            payload = _dpapi_unprotect(blob) if _dpapi_available() else _fallback_unprotect(blob)
            d = json.loads(payload)
            if not isinstance(d, dict) or "date" not in d:
                raise ValueError("bad state")
        except Exception:
            # Corrupt state must never crash-loop the service into
            # unlimited free time (review 2026-12-24). Quarantine the
            # bad file; caller rebuilds fail-closed and heartbeat
            # restores the real balance from the server.
            try:
                os.replace(self.path, self.path + ".bad")
            except OSError:
                pass
            return DayState(date="2999-01-01", base_seconds=0,
                            consumed_seconds=0, lease_id="quarantine", charlie_username="",
                            lease_remaining_seconds=0)
        try:
            return DayState(date=d["date"], base_seconds=d["base_seconds"],
                        adjustments_seconds=d.get("adjustments_seconds", 0),
                        consumed_seconds=d.get("consumed_seconds", 0),
                        lease_remaining_seconds=d.get("lease_remaining_seconds", 0),
                        lease_id=d.get("lease_id"), parent_locked=d.get("parent_locked", False),
                        parent_lock_suppressed=d.get("parent_lock_suppressed", False),
                        parent_locked_at=d.get("parent_locked_at", 0),
                        suppressed_locked_at=d.get("suppressed_locked_at", 0),
                        streak_seconds=d.get("streak_seconds", 0),
                        rest_until_mono_ms=d.get("rest_until_mono_ms", 0),
                        rest_reminders_fired=tuple(d.get("rest_reminders_fired", [])),
                        last_rest_test_at=d.get("last_rest_test_at", 0),
                        last_reminder_test_at=d.get("last_reminder_test_at", 0),
                        last_emergency_at=d.get("last_emergency_at", 0),
                        paused=d.get("paused", False),
                        stopped=d.get("stopped", False),
                        warnings_fired=tuple(d.get("warnings_fired", [])),
                        charlie_username=d.get("charlie_username", "charlie"),
                        parent_usernames=tuple(d.get("parent_usernames", [])),
                        anchor_date=d.get("anchor_date", ""),
                        anchor_server_unix=d.get("anchor_server_unix", 0),
                        anchor_monotonic_ms=d.get("anchor_monotonic_ms", 0),
                        pin_failed_attempts=d.get("pin_failed_attempts", 0),
                        pin_lockout_until_mono_ms=d.get("pin_lockout_until_mono_ms", 0),
                        pin_lockout_level=d.get("pin_lockout_level", 0))
        except Exception:
            return DayState(date="2999-01-01", base_seconds=0,
                            lease_id="quarantine", charlie_username="",
                            lease_remaining_seconds=0)
