"""Windows API abstraction for Attention Time OS.

Real implementation uses ctypes only (stdlib). On non-Windows (Linux dev /
tests) every method falls back to a documented safe default so the module
imports and the pure logic stays testable; tests inject FakeWinApi instead.

Display-state rule (confirmed): screen OFF = the OS reports ALL displays
off/sleep via GUID_CONSOLE_DISPLAY_STATE. Brightness 0 is NOT screen off,
and an external monitor whose own power button is off may still report as
attached — see README "Known limits". The mitigation is screen_off_mode(),
which sends SC_MONITORPOWER to actually power all displays off.

HOW display_on() IS OBSERVED (2026-12-06 fix — the old in-memory flag was
never updated by anything, so display_on() was always True): the
user-session overlay registers WM_POWERBROADCAST /
RegisterPowerSettingNotification for GUID_CONSOLE_DISPLAY_STATE and writes
the state to %ProgramData%\\AttentionTimeOS\\display_state.json (see
display_state.py). The service polls that file once a tick. Stale (>10 s),
missing or corrupt reports are treated as display ON — fail closed.
Killing the overlay therefore cannot grant free time.
"""
from __future__ import annotations

import os

from display_state import (default_display_state_path,
                           display_on_from_report, load_display_report,
                           monotonic_ms as _monotonic_ms)

# GUID_CONSOLE_DISPLAY_STATE {6FE69556-704A-47A0-8F24-C28D936FDA47}
# 0 = off, 1 = on, 2 = dimmed (Windows power-setting notification payload).
GUID_CONSOLE_DISPLAY_STATE = "{6FE69556-704A-47A0-8F24-C28D936FDA47}"

# GetSystemMetrics(SM_CLEANBOOT): 0 = normal boot, 1 = Safe Mode (minimal),
# 2 = Safe Mode with networking.
SM_CLEANBOOT = 67


def safeboot_entries(service_name: str) -> list[tuple[str, str]]:
    """SafeBoot registry entries that make a service start in Safe Mode.

    Returns [(key_path, value), ...] for the Minimal and Network keys:
      HKLM\\SYSTEM\\CurrentControlSet\\Control\\SafeBoot\\Minimal\\<name>
      HKLM\\SYSTEM\\CurrentControlSet\\Control\\SafeBoot\\Network\\<name>
    with the default value "Service" (the correct value for a service, as
    opposed to "Driver" / "Driver Group"). The installer writes both so
    the service starts in Safe Mode with and without networking.
    Raises ValueError on a service name that could escape the key path.
    """
    import re
    if not isinstance(service_name, str) or not re.match(
            r"^[A-Za-z0-9_.\-]+$", service_name):
        raise ValueError(f"bad service name for SafeBoot key: {service_name!r}")
    base = r"SYSTEM\CurrentControlSet\Control\SafeBoot"
    return [(f"{base}\\Minimal\\{service_name}", "Service"),
            (f"{base}\\Network\\{service_name}", "Service")]


def register_safe_boot(service_name: str) -> bool:
    """Create the SafeBoot entries (Windows only, needs admin). True on
    success, False if anything failed (caller logs a warning). No-op
    (False) off Windows."""
    if os.name != "nt":
        return False
    try:
        import winreg
        for key_path, value in safeboot_entries(service_name):
            key = winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, key_path)
            try:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, value)
            finally:
                winreg.CloseKey(key)
        return True
    except Exception:
        return False


def unregister_safe_boot(service_name: str) -> bool:
    """Remove the SafeBoot entries (Windows only). True if both keys are
    gone afterwards (or were already absent). Best effort: never raises."""
    if os.name != "nt":
        return False
    try:
        import winreg
        ok = True
        for key_path, _ in safeboot_entries(service_name):
            try:
                winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, key_path)
            except FileNotFoundError:
                pass
            except Exception:
                ok = False
        return ok
    except Exception:
        return False


class WinApi:
    """Real Windows calls. Safe no-ops / fallbacks off Windows."""

    def __init__(self, display_state_path: str | None = None):
        self._is_windows = os.name == "nt"
        # Last known state; default ON (fail closed: count). Only ever
        # set by note_display_state() — the production signal is the
        # display-state FILE (see display_on), which the overlay keeps
        # fresh; this flag is the fallback when no file exists yet.
        self._display_on = True
        self._display_state_path = (
            display_state_path or default_display_state_path())
        self._ctypes = None
        if self._is_windows:
            import ctypes
            self._ctypes = ctypes

    # -- monotonic clock: GetTickCount64, never the wall clock --
    def monotonic_ms(self) -> int:
        return _monotonic_ms()

    # -- Safe Mode detection --
    def is_safe_mode(self) -> bool:
        """True if Windows booted into Safe Mode (minimal or networking).

        GetSystemMetrics(SM_CLEANBOOT) returns 0 on a normal boot, 1 or 2
        in Safe Mode. Off Windows: False. The agent uses this to remove
        the first-heartbeat lease grace in Safe Mode (fail closed) — see
        agent.py. It does NOT disable Safe Mode; recovery still works.
        """
        if not self._is_windows:
            return False
        try:
            return int(self._ctypes.windll.user32.GetSystemMetrics(SM_CLEANBOOT)) != 0
        except Exception:
            return False

    # -- display state --
    def display_on(self) -> bool:
        """True if any display is reported on. Off Windows: True (count).

        Order: workstation locked => False (a locked screen shows
        nothing, audio may keep playing); a FRESH display-state file
        report (written by the user-session overlay on every
        GUID_CONSOLE_DISPLAY_STATE change) decides; otherwise the
        in-memory flag, which defaults to True — fail closed, never
        silently give free screen time.
        """
        if not self._is_windows:
            return True
        # Last state delivered by the power-setting notification thread
        # (started by agent.py). Fallback: workstation locked => treat as off,
        # otherwise on. This is conservative: it can only over-count, never
        # silently give free screen time.
        if self.is_workstation_locked():
            return False
        try:
            report = load_display_report(self._display_state_path)
            if report is not None:
                return display_on_from_report(report, self.monotonic_ms())
        except Exception:
            pass
        return self._display_on

    def note_display_state(self, on: bool) -> None:
        self._display_on = bool(on)

    def count_monitors(self) -> int:
        """Number of attached monitors (EnumDisplayMonitors). 1 off Windows."""
        if not self._is_windows:
            return 1
        try:
            user32 = self._ctypes.windll.user32
            count = [0]
            import ctypes
            cb = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_void_p, ctypes.c_long)

            def _cb(hmon, hdc, rect, data):
                count[0] += 1
                return 1

            user32.EnumDisplayMonitors(None, None, cb(_cb), 0)
            return max(1, count[0])
        except Exception:
            return 1

    def screen_off_mode(self) -> None:
        """Power ALL displays off (SC_MONITORPOWER, 2). Audio keeps playing.
        This is the explicit '熄屏听' action: the user taps it in the overlay,
        displays go dark, metering pauses until any input wakes them."""
        if not self._is_windows:
            return
        try:
            user32 = self._ctypes.windll.user32
            HWND_BROADCAST = 0xFFFF
            WM_SYSCOMMAND = 0x0112
            SC_MONITORPOWER = 0xF170
            user32.SendMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)
        except Exception:
            pass

    # -- workstation lock / user --
    def is_workstation_locked(self) -> bool:
        if not self._is_windows:
            return False
        try:
            # OpenInputDesktop returns NULL when the logon desktop is not the
            # input desktop (i.e. workstation is locked / UAC / screensaver).
            user32 = self._ctypes.windll.user32
            hdesk = user32.OpenInputDesktop(0, False, 0x0100)  # GENERIC_READ
            if hdesk:
                user32.CloseDesktop(hdesk)
                return False
            return True
        except Exception:
            return False

    def lock_workstation(self) -> bool:
        if not self._is_windows:
            return False
        try:
            return bool(self._ctypes.windll.user32.LockWorkStation())
        except Exception:
            return False

    def active_username(self) -> str:
        """Username of the foreground (console) session user."""
        if self._is_windows:
            try:
                import getpass
                return getpass.getuser()
            except Exception:
                pass
        return os.environ.get("USERNAME") or os.environ.get("USER") or ""

    def last_input_idle_ms(self) -> int:
        """ms since last keyboard/mouse input (for parent-mode idle timeout)."""
        if not self._is_windows:
            return 0
        try:
            import ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
            if self._ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                tick = self._ctypes.windll.kernel32.GetTickCount()
                return (tick - info.dwTime) & 0xFFFFFFFF
        except Exception:
            pass
        return 0


class FakeWinApi(WinApi):
    """Test double: every input is scripted by the test."""

    def __init__(self, display_on: bool = True, username: str = "charlie",
                 locked: bool = False, monotonic_ms: int = 0,
                 safe_mode: bool = False):
        self._is_windows = False
        self._display_on = display_on
        self.username = username
        self._locked = locked
        self._mono = monotonic_ms
        self._safe_mode = safe_mode
        self.lock_calls = 0
        self.screen_off_calls = 0

    def monotonic_ms(self) -> int:
        return self._mono

    def is_safe_mode(self) -> bool:
        return self._safe_mode

    def advance(self, ms: int) -> None:
        self._mono += ms

    def display_on(self) -> bool:
        return self._display_on

    def is_workstation_locked(self) -> bool:
        return self._locked

    def lock_workstation(self) -> bool:
        self.lock_calls += 1
        self._locked = True
        return True

    def active_username(self) -> str:
        return self.username

    def screen_off_mode(self) -> None:
        self.screen_off_calls += 1
        self._display_on = False

    def last_input_idle_ms(self) -> int:
        return 0
