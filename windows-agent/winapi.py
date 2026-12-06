"""Windows API abstraction for Attention Time OS.

Real implementation uses ctypes only (stdlib). On non-Windows (Linux dev /
tests) every method falls back to a documented safe default so the module
imports and the pure logic stays testable; tests inject FakeWinApi instead.

Display-state rule (confirmed): screen OFF = the OS reports ALL displays
off/sleep via GUID_CONSOLE_DISPLAY_STATE. Brightness 0 is NOT screen off,
and an external monitor whose own power button is off may still report as
attached — see README "Known limits". The mitigation is screen_off_mode(),
which sends SC_MONITORPOWER to actually power all displays off.
"""
from __future__ import annotations

import os
import time

# GUID_CONSOLE_DISPLAY_STATE {6FE69556-704A-47A0-8F24-C28D936FDA47}
# 0 = off, 1 = on, 2 = dimmed (Windows power-setting notification payload).
GUID_CONSOLE_DISPLAY_STATE = "{6FE69556-704A-47A0-8F24-C28D936FDA47}"


class WinApi:
    """Real Windows calls. Safe no-ops / fallbacks off Windows."""

    def __init__(self):
        self._is_windows = os.name == "nt"
        self._display_on = True  # last known state; default ON (fail closed: count)
        self._ctypes = None
        if self._is_windows:
            import ctypes
            self._ctypes = ctypes

    # -- monotonic clock: GetTickCount64, never the wall clock --
    def monotonic_ms(self) -> int:
        if self._is_windows:
            return int(self._ctypes.windll.kernel32.GetTickCount64())
        return time.monotonic_ns() // 1_000_000

    # -- display state --
    def display_on(self) -> bool:
        """True if any display is reported on. Off Windows: True (count)."""
        if not self._is_windows:
            return True
        # Last state delivered by the power-setting notification thread
        # (started by agent.py). Fallback: workstation locked => treat as off,
        # otherwise on. This is conservative: it can only over-count, never
        # silently give free screen time.
        if self.is_workstation_locked():
            return False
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
                 locked: bool = False, monotonic_ms: int = 0):
        self._is_windows = False
        self._display_on = display_on
        self.username = username
        self._locked = locked
        self._mono = monotonic_ms
        self.lock_calls = 0
        self.screen_off_calls = 0

    def monotonic_ms(self) -> int:
        return self._mono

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
