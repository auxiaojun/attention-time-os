"""Tkinter overlay UI for the Windows agent (runs in Charlie's session).

Three windows, all topmost:
1. Countdown — small bottom-right box: "剩余 42:15" (+ "熄屏听" button that
   powers all displays off; audio keeps playing, metering pauses).
2. Warning — centred popup at 15 / 5 / 1 min remaining, auto-dismisses.
3. Lock screen — full-screen, cannot be closed with Alt+F4 / the X button
   (the service also re-locks via Win+L if it is somehow dismissed).
   It asks for the parent PIN. Charlie's own PIN does not work here.
   A correct parent PIN starts temporary parent mode (banner shown,
   auto re-lock on lock / switch user / 2-3 min idle).

This module is only imported on Windows (agent.py guards the import);
on Linux it is never loaded, so tests do not need a display.
"""
from __future__ import annotations

import os
import threading
import time
import tkinter as tk
from tkinter import ttk

from core import format_remaining
from diag_log import log_event
import json as _json

_OV_DIAG_LOCK = threading.Lock()


def _program_data_dir() -> str:
    base = os.environ.get("ProgramData", r"C:\ProgramData") if os.name == "nt" else "/tmp"
    return os.path.join(base, "AttentionTimeOS")


def _write_ov_diag(**kw) -> None:
    try:
        d = _program_data_dir()
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "ov_diag.json")
        with _OV_DIAG_LOCK:
            cur = {}
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = _json.load(f)
                    if isinstance(loaded, dict):
                        cur = loaded
            except Exception:
                pass
            cur.update(kw)
            cur["ov_diag_ts"] = time.time()
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                _json.dump(cur, f)
            os.replace(tmp, path)
    except Exception:
        pass


def _power_restore_path() -> str:
    return os.path.join(_program_data_dir(), "power_restore.json")


def _save_power_restore(brightness: int | None, ddc_off: bool,
                        ddc_luminance: dict[str, int] | None = None,
                        ddc_mode: str = "luminance") -> None:
    try:
        d = _program_data_dir()
        os.makedirs(d, exist_ok=True)
        path = _power_restore_path()
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump({
                "brightness": brightness,
                "ddc_off": bool(ddc_off),
                "ddc_luminance": ddc_luminance or {},
                "ddc_mode": ddc_mode,
                "ts": time.time(),
            }, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _clear_power_restore() -> None:
    try:
        os.remove(_power_restore_path())
    except OSError:
        pass


def _load_power_restore() -> dict | None:
    try:
        with open(_power_restore_path(), "r", encoding="utf-8") as f:
            data = _json.load(f)
        if not isinstance(data, dict):
            return None
        # v0.9.23: a restore file older than 24h is stale (e.g. left by
        # a long-dead overlay) — applying it could yank the current
        # brightness/DDC to long-forgotten values. Expire + clean up.
        ts = float(data.get("ts", 0))
        if ts > 0 and time.time() - ts > 86400:
            _clear_power_restore()
            return None
        return data
    except Exception:
        return None
from display_state import (CONSOLE_DISPLAY_STATE_GUID_BYTES,
                           monotonic_ms, parse_console_display_state,
                           write_display_state)
from version import APP_VERSION
from winapi import (list_monitor_infos, list_monitor_infos_detail,
                    list_monitor_rects, monitor_layout_signature,
                    place_tk_window_right_middle, set_monitors_power_ddc,
                    set_monitors_power_ddc_detail)

# WM_POWERBROADCAST / PBT_POWERSETTINGCHANGE / DEVICE_NOTIFY_WINDOW_HANDLE.
WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
DEVICE_NOTIFY_WINDOW_HANDLE = 0
# Display topology changes (v0.9.30): hotplug / lid / dock / taskbar
# work-area moves must rebuild the countdown windows, or they stay
# sized/positioned for the old layout and get clipped.
WM_DISPLAYCHANGE = 0x007E
WM_SETTINGCHANGE = 0x001A
SPI_SETWORKAREA = 0x002F


def format_lockout_message(remaining_seconds: int) -> str:
    """Lockout message for the PIN entry: "输错太多次，请 X 分钟后再试。"
    Under a minute, seconds are shown instead. Pure function, unit-tested."""
    s = max(0, int(remaining_seconds))
    if s >= 60:
        return f"输错太多次，请 {(s + 59) // 60} 分钟后再试。"
    return f"输错太多次，请 {s} 秒后再试。"


class DisplayPowerWatcher:
    """Reports real OS display power state to the SYSTEM service.

    Runs in the user session (this process owns a window, so it can
    receive WM_POWERBROADCAST). Registers RegisterPowerSettingNotification
    for GUID_CONSOLE_DISPLAY_STATE on a hidden message-only window and
    writes every change to the shared display-state file (see
    display_state.py) that the service polls once a tick.

    Windows-only: start() is a no-op (returns False) off Windows, and
    every Windows call is guarded — if registration fails the watcher
    simply never reports, and the service falls back to "display ON"
    (fail closed). The thread is a daemon; the WndProc callback is kept
    alive as an instance attribute so ctypes never calls freed memory.
    """

    def __init__(self, report_path: str):
        self.report_path = report_path
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._refresh_thread: threading.Thread | None = None
        self._wndproc = None  # WINFUNCTYPE callback; must stay referenced
        self._hwnd = None
        # Last known display state; displays are on when the overlay
        # starts in the user session.
        self._on = True
        # Awake-hold (v0.3.2): on the real laptop, SC_MONITORPOWER
        # off drops the whole machine into standby (power LED
        # blinking, music stops) — Modern Standby treats display-off
        # as sleep entry. Holding ES_SYSTEM_REQUIRED before turning
        # displays off keeps the system awake with screens dark,
        # which is the entire point of 熄屏听. The hold lives on its
        # own thread because SetThreadExecutionState is per-thread:
        # set and clear must happen on the same thread.
        self._hold_requested = threading.Event()
        self._hold_thread: threading.Thread | None = None
        # Manual black-cover 熄屏听 (v0.3.3): the laptop is S0 Modern
        # Standby only — powering displays off sleeps the whole
        # machine and stops the music, and ES_SYSTEM_REQUIRED does
        # not stop display-off standby entry (both verified live
        # 2026-12-23). So 熄屏听 no longer powers displays off: a
        # black cover goes over every monitor and the report says
        # "off" manually. While manual-off is active, OS display
        # notifications must not flip the report back to "on".
        self._manual_off = False
        # Saved internal-panel brightness while black cover is up
        # (v0.3.4 power saving: external monitor DDC-off + panel
        # brightness 0, both restored automatically on dismiss).
        self._saved_brightness: int | None = None
        # Generation guard for power-save threads: a dismiss within
        # the ~1 s WMI call must not let the stale "save" thread
        # darken screens after the user already woke them.
        self._power_gen = 0
        self._power_lock = threading.Lock()
        self._saved_ddc_luminance: dict[str, int] = {}
        self._ddc_off_succeeded = False
        self.on_display_resume = None
        self.on_hold_timeout = None
        # v0.9.30: called (from the watcher thread) with a reason
        # string on WM_DISPLAYCHANGE / work-area change / display
        # wake. The callback must only set flags (request_rebuild);
        # never touch Tk from the watcher thread.
        self.on_display_change = None

    # How often the report file is rewritten with the last known state
    # + idle time. Must stay well under the service's 10 s staleness
    # limit, or a screen-off report expires and metering resumes.
    REFRESH_SECONDS = 2.0

    @property
    def display_on(self) -> bool:
        if self._manual_off:
            return False
        # Watcher thread dead => OS state frozen; fail-closed ON.
        if self._thread is not None and not self._thread.is_alive():
            return True
        return bool(self._on)

    def start(self) -> bool:
        """Start the watcher thread. Returns False off Windows."""
        if os.name != "nt":
            return False
        # Write an initial fresh "on" report so the service has a
        # signal even before the first power notification arrives.
        self._write_report()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="display-power-watcher")
        self._thread.start()
        self._refresh_thread = threading.Thread(
            target=self._refresh_loop, daemon=True,
            name="display-state-refresh")
        self._refresh_thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def _last_input_tick(self) -> int | None:
        """Raw LASTINPUTINFO.dwTime for this user session."""
        if os.name != "nt":
            return None
        try:
            import ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint),
                            ("dwTime", ctypes.c_uint)]

            info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return int(info.dwTime) & 0xFFFFFFFF
        except Exception:
            pass
        return None

    def _idle_ms(self) -> int | None:
        """ms since last keyboard/mouse input in THIS (user) session.
        GetLastInputInfo is per-session, which is exactly why the
        overlay measures it and the service reads the report."""
        if os.name != "nt":
            return None
        try:
            import ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint),
                            ("dwTime", ctypes.c_uint)]

            info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                tick = ctypes.windll.kernel32.GetTickCount()
                return (tick - info.dwTime) & 0xFFFFFFFF
        except Exception:
            pass
        return None

    # Safety cap: never hold the machine awake longer than this in
    # one stretch (forgotten 熄屏听 overnight on battery).
    HOLD_MAX_SECONDS = 4 * 3600

    def hold_awake(self, hold: bool) -> None:
        """Request/release the keep-system-awake hold. Call with True
        BEFORE powering displays off, False when they come back."""
        if hold:
            self._hold_requested.set()
            if self._hold_thread is None or not self._hold_thread.is_alive():
                self._hold_thread = threading.Thread(
                    target=self._hold_loop, daemon=True,
                    name="awake-hold")
                self._hold_thread.start()
        else:
            self._hold_requested.clear()

    def _set_execution_state(self, hold: bool) -> None:
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetThreadExecutionState.restype = wintypes.DWORD
            kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            ES_DISPLAY_REQUIRED = 0x00000002
            flags = ES_CONTINUOUS | ((ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if hold else 0)
            ret = int(kernel32.SetThreadExecutionState(flags))
            log_event("overlay", "es_state", hold=hold, ret=ret, ret_hex=f"0x{ret:08x}")
            _write_ov_diag(ov_es_ret=ret, ov_es_ok=(ret != 0))
        except Exception as exc:
            log_event("overlay", "es_state_err", err=str(exc))

    def _hold_loop(self) -> None:
        # Never returns while the watcher lives: if it exited on
        # release, a hold requested in the same instant could see
        # the dying thread as "alive", skip starting a new one, and
        # silently never hold (found in double-check 2026-12-23).
        held_since = None
        holding = False
        while not self._stop.is_set():
            if not self._hold_requested.is_set():
                if holding:
                    self._set_execution_state(False)
                    holding = False
                    held_since = None
                self._hold_requested.wait(timeout=1.0)
                continue
            if held_since is not None and \
                    time.monotonic() - held_since > self.HOLD_MAX_SECONDS:
                self._hold_requested.clear()
                if self._manual_off:
                    self.set_manual_off(False, reason="hold_cap")
                    cb = getattr(self, "on_hold_timeout", None)
                    if cb:
                        cb()
                continue
            if not holding:
                self._set_execution_state(True)
                holding = True
                held_since = time.monotonic()
            time.sleep(0.5)
        if holding:
            self._set_execution_state(False)

    def _session_id(self):
        try:
            import ctypes; v=ctypes.c_ulong(0)
            ctypes.windll.kernel32.ProcessIdToSessionId(ctypes.windll.kernel32.GetCurrentProcessId(),ctypes.byref(v)); return int(v.value)
        except Exception: return 0
    def _console_session_id(self):
        try:
            import ctypes; v=int(ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()); return -1 if v==0xFFFFFFFF else v
        except Exception: return 0
    def _is_foreground_session(self) -> bool:
        """True if this overlay's session is the one on the physical
        console. With MultipleInstances=Parallel (v0.3.1) an overlay
        runs in EVERY logged-on session; only the foreground one may
        write the shared display report, or a background session's
        stale "on" would fight the foreground's "off" (and its idle
        time is the wrong session's). Off Windows / on any failure:
        True (write — fail closed)."""
        if os.name != "nt":
            return True
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            own = ctypes.c_ulong(0)
            if not kernel32.ProcessIdToSessionId(
                    kernel32.GetCurrentProcessId(), ctypes.byref(own)):
                return True
            console = kernel32.WTSGetActiveConsoleSessionId()
            return console == 0xFFFFFFFF or own.value == console
        except Exception:
            return True

    def _nudge_cursor(self) -> None:
        if getattr(self,'_manual_off',False):
            return
        """Force the cursor plane to redraw after displays wake.

        Waking from monitor-power-off (熄屏听, then Esc) left the
        mouse pointer invisible on the real laptop (2026-12-23) and
        the user had to reboot. Moving the cursor 1px and back
        forces Windows to repaint it. Best-effort."""
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            user32 = ctypes.windll.user32
            if user32.GetCursorPos(ctypes.byref(pt)):
                user32.SetCursorPos(pt.x + 1, pt.y)
                user32.SetCursorPos(pt.x, pt.y)
            user32.ShowCursor(True)
        except Exception:
            pass

    def _write_report(self) -> None:
        if not self._is_foreground_session():
            log_event('overlay','write_report_skip_background',on=self._on,manual_off=self._manual_off)
            return
        try:
            log_event('overlay','write_report',on=self._on,manual_off=self._manual_off,writer_pid=__import__('os').getpid()); _write_ov_diag(file_writer_pid=__import__('os').getpid(),file_writer_sid=self._session_id(),file_console_sid=self._console_session_id())
            write_display_state(self.report_path, self._on,
                                monotonic_ms(), idle_ms=self._idle_ms())
        except Exception:
            pass  # file write failing must never kill a watcher thread

    def _refresh_loop(self) -> None:
        while not self._stop.wait(self.REFRESH_SECONDS):
            self._write_report()

    # Default "luminance" (VCP 0x10) avoids Dell S2725DC USB-C err=31
    # on 0xD6=4 (v0.9.22 real-machine diag proved the DDC channel
    # dies in DPMS standby). Override via env AT_DDC_MODE
    # ("luminance" | "luminance_contrast" | "none" | "power") without
    # rebuilding the exe; unknown values fall back to "luminance" in
    # winapi.set_monitors_power_ddc_detail (never to "power").
    DDC_MODE = os.environ.get("AT_DDC_MODE", "luminance").strip().lower() or "luminance"
    DDC_USE_LUMINANCE = DDC_MODE in ("luminance", "luminance_contrast")
    def _panel_brightness_detail(self, set_to: int | None = None) -> tuple[int | None, str]:
        """Get (set_to=None) -> (brightness, err) or set -> (rc, err)."""
        if os.name != "nt":
            return None, "non_nt"
        try:
            import subprocess
            if set_to is None:
                ps = ("(Get-CimInstance -Namespace root/WMI "
                      "-ClassName WmiMonitorBrightness "
                      "| Select-Object -First 1).CurrentBrightness")
            else:
                val = max(0, min(100, int(set_to)))
                ps = ("Get-CimInstance -Namespace root/WMI "
                      "-ClassName WmiMonitorBrightnessMethods "
                      "| Invoke-CimMethod -MethodName WmiSetBrightness "
                      f"-Arguments @{{Timeout=0; Brightness={val}}}"
                      " | Out-Null")
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive",
                 "-Command", ps],
                capture_output=True, text=True, timeout=15,
                creationflags=0x08000000)  # CREATE_NO_WINDOW
            err = (r.stderr or "").strip().replace("\n", " ")[:160]
            if set_to is None:
                if r.returncode == 0 and r.stdout.strip():
                    return int(r.stdout.strip()), ""
                return None, err or f"rc={r.returncode}"
            return int(r.returncode), err
        except Exception as exc:
            return None, f"{type(exc).__name__}:{str(exc)[:100]}"

    def _panel_brightness(self, set_to: int | None = None) -> int | None:
        val, _err = self._panel_brightness_detail(set_to)
        return val

    def restore_persisted_power_state(self) -> None:
        """Startup self-heal: restore brightness/DDC if a previous overlay
        crashed or was killed while screens were darkened."""
        data = _load_power_restore()
        if not data:
            return
        mode = str(data.get("ddc_mode") or self.DDC_MODE)
        def _work():
            with self._power_lock:
                bri_ok = True
                bri = data.get("brightness")
                if isinstance(bri, int) and bri > 0:
                    rc, err = self._panel_brightness_detail(bri)
                    bri_ok = (rc == 0)
                    _write_ov_diag(ov_bri_restore_rc=(-1 if rc is None else rc),
                                   ov_bri_restore_err=f"heal:{err}"[:160])
                ddc_ok = True
                if data.get("ddc_off") and mode != "none":
                    done, detail, _ = set_monitors_power_ddc_detail(
                        True,
                        ddc_mode=mode,
                        saved_luminance=data.get("ddc_luminance") or {})
                    ddc_ok = (done > 0)
                    _write_ov_diag(ov_ddc_on_ok=int(done),
                                   ov_ddc_on_detail=f"heal:{detail}"[:180])
                if bri_ok or ddc_ok:
                    # Clear after heal attempt so a permanently detached
                    # monitor cannot trigger an endless startup loop;
                    # keep the file only when BOTH restores failed.
                    _clear_power_restore()
        threading.Thread(target=_work, daemon=True, name="power-heal").start()

    def _power_save(self, save: bool) -> None:
        """External monitor DDC off/on + panel brightness 0/restore."""
        with self._power_lock:
            self._power_gen += 1
            gen = self._power_gen
            saved_bri_snap = self._saved_brightness
        log_event("overlay", "power_save", save=save, saved_brightness=saved_bri_snap)
        _write_ov_diag(ov_monitor_rects=str(list_monitor_rects()))

        def work():
            with self._power_lock:
                if gen != self._power_gen:
                    return
                if save:
                    current, cur_err = self._panel_brightness_detail()
                    if gen != self._power_gen:
                        return
                    _write_ov_diag(
                        ov_bri_saved=(-1 if current is None else int(current)),
                        ov_bri_save_err=cur_err,
                    )
                    if current is not None and current > 0:
                        self._saved_brightness = current
                        _save_power_restore(current, False, self._saved_ddc_luminance,
                                            ddc_mode=self.DDC_MODE)
                        rc, err = self._panel_brightness_detail(0)
                        if rc != 0:
                            log_event("overlay", "bri_off_fail", rc=rc, err=err)
                    if gen != self._power_gen:
                        return
                    done, detail, new_lum = set_monitors_power_ddc_detail(
                        False,
                        ddc_mode=self.DDC_MODE,
                        saved_luminance=self._saved_ddc_luminance)
                    self._saved_ddc_luminance = new_lum
                    self._ddc_off_succeeded = (done > 0)
                    if done > 0 or (self._saved_brightness is not None):
                        _save_power_restore(
                            self._saved_brightness, done > 0,
                            self._saved_ddc_luminance,
                            ddc_mode=self.DDC_MODE)
                    log_event("overlay", "ddc_off", ok=done, detail=detail)
                    _write_ov_diag(ov_ddc_off_ok=int(done), ov_ddc_off_detail=detail)
                else:
                    # 1. Restore internal panel brightness FIRST (avoid blocking behind DDC I2C).
                    bri_ok = True
                    target = self._saved_brightness
                    if target is not None:
                        bri_ok = False
                        last_rc, last_err = None, ""
                        for delay in (0.0, 1.0, 3.0):
                            if delay > 0:
                                time.sleep(delay)
                            if gen != self._power_gen:
                                return
                            last_rc, last_err = self._panel_brightness_detail(target)
                            if last_rc == 0:
                                bri_ok = True
                                self._saved_brightness = None
                                break
                        _write_ov_diag(
                            ov_bri_restore_rc=(-1 if last_rc is None else int(last_rc)),
                            ov_bri_restore_err=last_err,
                        )
                        log_event("overlay", "bri_restore", ok=bri_ok, rc=last_rc, err=last_err)
                    # 2. Restore external monitor DDC with retries
                    # (skipped when mode == "none", or when the DDC-off
                    # never succeeded and nothing was saved to restore).
                    if gen != self._power_gen:
                        return
                    need_ddc = (self.DDC_MODE != "none" and (
                        getattr(self, "_ddc_off_succeeded", False)
                        or bool(self._saved_ddc_luminance)))
                    ddc_ok = 0
                    ddc_detail = "skipped"
                    if need_ddc:
                        for delay in (0.0, 0.5, 1.5):
                            if delay > 0:
                                time.sleep(delay)
                            if gen != self._power_gen:
                                return
                            ddc_ok, ddc_detail, _ = set_monitors_power_ddc_detail(
                                True,
                                ddc_mode=self.DDC_MODE,
                                saved_luminance=self._saved_ddc_luminance)
                            if ddc_ok > 0:
                                self._ddc_off_succeeded = False
                                break
                    log_event("overlay", "ddc_on", ok=ddc_ok, detail=ddc_detail)
                    _write_ov_diag(ov_ddc_on_ok=int(ddc_ok), ov_ddc_on_detail=ddc_detail)
                    # v0.9.23: only clear the persisted restore file when
                    # brightness is back AND DDC is back (or was never
                    # needed) — clearing on bri_ok alone deleted the
                    # only record that the external monitor was still
                    # darkened when DDC restore failed.
                    if bri_ok and (not need_ddc or ddc_ok > 0):
                        _clear_power_restore()

        threading.Thread(target=work, daemon=True, name="power-save").start()

    def set_manual_off(self, off: bool, reason='unknown') -> None:
        log_event('overlay','set_manual_off',off=off,reason=reason,manual_off=self._manual_off,on=self._on); _write_ov_diag(ov_last_ev=f'set_manual_off:{off}:{reason}',file_manual_off=off)
        """Black-cover 熄屏听 on/off: report display off/on manually
        (see _manual_off note) and hold/release the awake-hold."""
        if off:
            self._manual_off = True
            self._on = False
            self.hold_awake(True)
            self._write_report()
            self._power_save(True)
        else:
            self._manual_off = False
            self._on = True
            self.hold_awake(False)
            self._write_report()
            self._power_save(False)
            if self._is_foreground_session():
                self._nudge_cursor()

    def _on_setting(self, guid_bytes: bytes, data: bytes) -> None:
        """Handle one POWERBROADCAST_SETTING payload (also unit-testable
        via parse_console_display_state). Writes only real changes."""
        if self._manual_off:
            on = parse_console_display_state(guid_bytes, data)
            log_event('overlay','power_setting_manual',on=on)
            if on:
                cb = getattr(self, "on_display_resume", None)
                if cb:
                    cb()
            return
        on = parse_console_display_state(guid_bytes, data)
        log_event('overlay','power_setting',on=on)
        if on is None:
            return
        was_on = self._on
        self._on = on
        self._write_report()
        if on and not was_on:
            self.hold_awake(False)
            if self._is_foreground_session():
                self._nudge_cursor()
            # v0.9.30: display wake can come with a changed layout
            # (lid/dock) — ask for a debounced countdown rebuild.
            cb = getattr(self, "on_display_change", None)
            if cb:
                cb("display_wake")

    def _run(self) -> None:
        try:
            import ctypes
            import sys
            from ctypes import wintypes
        except Exception:
            # ctypes unavailable: no watcher. The service falls back to
            # "display ON" (fail closed), so this is safe to skip.
            return
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            WndProcType = ctypes.WINFUNCTYPE(
                ctypes.c_long, wintypes.HWND, ctypes.c_uint,
                wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [("style", ctypes.c_uint),
                            ("lpfnWndProc", WndProcType),
                            ("cbClsExtra", ctypes.c_int),
                            ("cbWndExtra", ctypes.c_int),
                            ("hInstance", wintypes.HINSTANCE),
                            ("hIcon", wintypes.HICON),
                            ("hCursor", wintypes.HCURSOR),
                            ("hbrBackground", wintypes.HBRUSH),
                            ("lpszMenuName", wintypes.LPCWSTR),
                            ("lpszClassName", wintypes.LPCWSTR)]

            # Explicit restype/argtypes: WITHOUT these, ctypes defaults
            # every function to returning c_int and passing ints as
            # c_int — on 64-bit Windows that truncates HWND/LPARAM
            # (pointer-sized) values, so the hidden window handle and
            # the POWERBROADCAST_SETTING pointer would be wrong.
            user32.RegisterClassW.restype = wintypes.ATOM
            user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                wintypes.HINSTANCE, wintypes.LPVOID]
            user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
            user32.RegisterPowerSettingNotification.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            user32.PeekMessageW.restype = wintypes.BOOL
            user32.PeekMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                wintypes.UINT, wintypes.UINT, wintypes.UINT]
            user32.TranslateMessage.restype = wintypes.BOOL
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.restype = ctypes.c_long
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DefWindowProcW.restype = ctypes.c_long
            user32.DefWindowProcW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

            watcher = self

            def wndproc(hwnd, msg, wparam, lparam):
                if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE:
                    try:
                        # POWERBROADCAST_SETTING: GUID (16) + DWORD
                        # DataLength (4) + Data bytes.
                        raw = ctypes.string_at(lparam, 24)
                        watcher._on_setting(raw[:16], raw[20:24])
                    except Exception:
                        pass
                elif msg == WM_DISPLAYCHANGE:
                    # Only set the rebuild flag via callback — never
                    # touch Tk on this watcher thread (v0.9.30).
                    cb = getattr(watcher, "on_display_change", None)
                    if cb:
                        cb("wm_displaychange")
                elif msg == WM_SETTINGCHANGE and wparam == SPI_SETWORKAREA:
                    cb = getattr(watcher, "on_display_change", None)
                    if cb:
                        cb("wm_workarea")
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc = WndProcType(wndproc)

            hinstance = kernel32.GetModuleHandleW(None)
            wc = WNDCLASSW(0, self._wndproc, 0, 0, hinstance, None, None,
                           None, None, "AttentionTimeOSPowerWatcher")
            if not user32.RegisterClassW(ctypes.byref(wc)):
                log_event('overlay','watcher_register_class_fail'); return
            # Top-level hidden window, NOT message-only (HWND_MESSAGE
            # = -3): message-only windows receive no broadcast
            # messages, so WM_DISPLAYCHANGE / WM_SETTINGCHANGE would
            # never arrive (v0.9.30). Style 0 = never shown; the
            # explicitly-registered power notification works either
            # way. The 1 s layout-signature poll in overlay_host is
            # the backstop if a broadcast is still missed.
            hwnd = user32.CreateWindowExW(
                0, "AttentionTimeOSPowerWatcher", None, 0,
                0, 0, 0, 0, None, None, hinstance, None)
            if not hwnd:
                log_event('overlay','watcher_create_window_fail'); return
            self._hwnd = hwnd
            guid_buf = ctypes.create_string_buffer(
                CONSOLE_DISPLAY_STATE_GUID_BYTES, 16)
            if not user32.RegisterPowerSettingNotification(
                    hwnd, guid_buf, DEVICE_NOTIFY_WINDOW_HANDLE):
                log_event('overlay','watcher_register_power_fail'); return
            msg = wintypes.MSG()
            while not self._stop.is_set():
                # Peek (non-blocking) so the thread can stop promptly.
                if user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 0x0001):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    time.sleep(0.2)
        except Exception as exc:  # noqa: BLE001 — watcher is best-effort
            print(f"warning: display power watcher stopped ({exc})",
                  file=sys.stderr)


def start_display_power_watcher(report_path: str) -> DisplayPowerWatcher | None:
    """Create + start the watcher. Returns None off Windows."""
    watcher = DisplayPowerWatcher(report_path)
    return watcher if watcher.start() else None


def countdown_position(rect, width: int, height: int):
    """Top-left for the countdown box: right-middle of `rect`
    (x, y, mw, mh), 16 px from the right edge, clamped fully inside
    the monitor so no part of the box is ever off-screen."""
    x, y, mw, mh = rect
    px = x + mw - width - 16
    py = y + mh // 2 - height // 2
    px = max(x, min(px, x + mw - width))
    py = max(y, min(py, y + mh - height))
    return px, py


def _countdown_text(unknown: bool, remaining: int,
                    paused: bool, parent_mode: bool) -> str:
    """Countdown label text for a state (v0.9.30, pure/testable).
    Rebuilt windows are filled with the CURRENT text immediately —
    never flash back to "剩余 --:--" after a hotplug rebuild."""
    if unknown:
        return "剩余 --:--"
    if parent_mode:
        return f"家长模式 {format_remaining(remaining)}"
    if paused:
        return f"已暂停 {format_remaining(remaining)}"
    return f"剩余 {format_remaining(remaining)}"


class CountdownOverlay:
    def __init__(self, on_screen_off, on_parent_mode_request):
        self.root = tk.Tk()
        self.root.title("Attention Time")
        # v0.9.30: root is ALWAYS withdrawn — it is only the event
        # loop / message host. Every monitor (incl. a single offset
        # one) gets its own Toplevel, so single<->dual transitions
        # can destroy/rebuild uniformly and never strand the box on
        # an un-destroyable root or a discarded (0,0) offset.
        self.root.withdraw()
        self._on_screen_off = on_screen_off
        self._on_parent_mode_request = on_parent_mode_request
        self._labels = []
        self.version_label = None
        self.label = None
        self._countdown_windows = []  # [(Toplevel, work_rect), ...]
        self._countdown_sig = None
        self._rebuild_lock = threading.Lock()
        self._rebuild_pending = False
        self._rebuild_due_at = 0.0
        self._rebuild_reason = ""
        self._rebuild_count = 0
        self._remaining = 0
        self._paused = False
        self._parent_mode = False
        self._unknown = True  # no status report yet: show "--:--", never
        # a stale number presented as current (see overlay_host).
        self._lock = None  # the live LockScreen, if one is shown
        self._stop = threading.Event()
        self.rebuild_countdown_windows(reason="init")

    # --- Countdown rebuild on display-layout change (v0.9.30) -------
    # Tk 8.6 does not handle WM_DPICHANGED and tk scaling is global
    # to the interpreter, so a window created for one layout gets
    # clipped/misplaced after hotplug, lid, dock or wake. Fix: never
    # lock WxH into geometry (only +x+y, Tk auto-sizes), position in
    # rcWork, and rebuild (debounced) on any layout change.

    def request_rebuild(self, reason: str, debounce_s: float = 0.8) -> None:
        """Thread-safe: only sets flags. Safe from the watcher
        thread; the Tk main thread consumes via
        process_pending_rebuild(). Debounce merges the 2-4 messages
        Windows fires during a USB-C hotplug into one rebuild."""
        with self._rebuild_lock:
            self._rebuild_pending = True
            self._rebuild_reason = str(reason)
            self._rebuild_due_at = time.monotonic() + debounce_s

    def process_pending_rebuild(self) -> bool:
        """Tk main thread only (called from overlay_host poll)."""
        with self._rebuild_lock:
            if not self._rebuild_pending:
                return False
            if time.monotonic() < self._rebuild_due_at:
                return False
            self._rebuild_pending = False
            reason = self._rebuild_reason
        if self.rebuild_countdown_windows(reason=reason):
            return True
        # Transient empty monitor list: keep old windows, retry in 1 s.
        with self._rebuild_lock:
            self._rebuild_pending = True
            self._rebuild_reason = reason
            self._rebuild_due_at = time.monotonic() + 1.0
        return False

    def rebuild_countdown_windows(self, reason: str = "manual") -> bool:
        """(Re)create one countdown Toplevel per monitor work area.
        Returns False (keeping existing windows) when the monitor
        list is transiently empty mid-hotplug; first startup with an
        empty list falls back to the primary screen size."""
        infos, monitor_err = list_monitor_infos_detail()
        self._monitor_err = monitor_err
        if not infos:
            # Never silent (v0.9.32): report why the list is empty
            # even when keeping old windows / falling back, so the
            # backend sees ov_monitor_err instead of guessing.
            try:
                _write_ov_diag(ov_monitor_err=str(monitor_err)[:200],
                               ov_monitor_infos="[]")
            except Exception:
                pass
            if self._countdown_windows:
                return False
            sw, sh = (self.root.winfo_screenwidth(),
                      self.root.winfo_screenheight())
            infos = [{"monitor": (0, 0, sw, sh), "work": (0, 0, sw, sh),
                      "primary": True}]
        for win, _work in self._countdown_windows:
            try:
                win.destroy()
            except Exception:
                pass
        self._countdown_windows = []
        self._labels = []
        self.version_label = None
        text = _countdown_text(self._unknown, self._remaining,
                               self._paused, self._parent_mode)
        self._placement_results = []
        for info in infos:
            work = tuple(info["work"])
            win = tk.Toplevel(self.root)
            win.withdraw()  # show only after positioning (no flash)
            # NOT topmost (user 2026-12-23): the countdown sits below
            # normal windows — opening Chrome covers it, closing
            # Chrome reveals it again on the desktop.
            win.attributes("-topmost", False)
            win.overrideredirect(True)  # no title bar / close button
            win.protocol("WM_DELETE_WINDOW", lambda: None)  # no Alt+F4
            win.configure(bg="#1f2937")
            container = tk.Frame(win, bg="#1f2937", padx=14, pady=8)
            container.pack()
            # Character width (scales with font/DPI), centred: text
            # changes 剩余 42:15 -> 家长模式 1:35:14 must not jitter
            # or push the box past the work-area edge.
            label = tk.Label(container, text=text, fg="white",
                             bg="#1f2937", font=("Segoe UI", 16, "bold"),
                             width=14, anchor="center")
            label.pack(pady=(6, 0))
            self._labels.append(label)
            # Version, visible without opening any settings
            # (2026-12-06 rule: every build must be identifiable).
            version_label = tk.Label(container, text=f"v{APP_VERSION}",
                                     fg="#9ca3af", bg="#1f2937",
                                     font=("Segoe UI", 8))
            version_label.pack()
            if self.version_label is None:
                self.version_label = version_label
            btn_row = tk.Frame(container, bg="#1f2937")
            btn_row.pack(pady=(2, 6))
            tk.Button(btn_row, text="熄屏听",
                      command=self._on_screen_off,
                      bg="#374151", fg="white",
                      font=("Segoe UI", 9)).pack(side="left", padx=4)
            tk.Button(btn_row, text="家长",
                      command=self._on_parent_mode_request,
                      bg="#374151", fg="white",
                      font=("Segoe UI", 9)).pack(side="left", padx=4)
            # Requested size ONLY to compute the clamped position —
            # never locked into geometry. Passing WxH froze the box
            # at the creating monitor's DPI/text and clipped the
            # version + buttons after a layout change (v0.9.28/29
            # real-machine photos). Only +x+y: Tk auto-sizes.
            # v0.9.31: Tk geometry("+x+y") is NOT virtual-screen
            # coords (-X = from primary right edge) and withdraw-state
            # overrideredirect placement is often ignored -> window
            # landed mid-Dell, different every start. Realize first
            # (alpha 0 = no flash), then SetWindowPos in Win32 space.
            try:
                win.attributes("-alpha", 0.0)
            except Exception:
                pass
            win.deiconify()
            win.update()
            ok, info = place_tk_window_right_middle(win, work)
            if not ok:  # off-Windows/tests fallback: Tk position only
                win.update_idletasks()
                try:
                    req_w = int(win.winfo_reqwidth())
                    req_h = int(win.winfo_reqheight())
                except (TypeError, ValueError):
                    req_w, req_h = 300, 120
                px, py = countdown_position(work, req_w, req_h)
                win.geometry(f"{px:+d}{py:+d}")
                info = {"err": info.get("err", ""), "fallback": (px, py)}
            self._placement_results.append(info)
            try:
                win.attributes("-alpha", 1.0)
            except Exception:
                pass
            self._countdown_windows.append((win, work))
        self.label = self._labels[0] if self._labels else None
        self._countdown_sig = monitor_layout_signature(infos)
        self._rebuild_count += 1
        try:
            _write_ov_diag(
                ov_monitor_err=str(getattr(self, "_monitor_err", ""))[:200],
                ov_monitor_infos=str(infos)[:500],
                ov_countdown_geoms=str(self._placement_results)[:400],
                ov_placement_err=";".join(
                    str(r.get("err", "")) for r in self._placement_results
                    if r.get("err"))[:200],
                ov_last_rebuild_reason=str(reason),
                ov_rebuild_count=self._rebuild_count,
            )
        except Exception:
            pass
        # Login-time topology may still be settling (USB-C dock):
        # silently re-place at +1s/+3s (<=2px skip = zero flicker).
        for _delay in (1000, 3000):
            try:
                self.root.after(_delay, self.ensure_countdown_positions)
            except Exception:
                pass
        return True

    def ensure_countdown_positions(self) -> None:
        """Tk thread: re-place every countdown window right-middle
        via SetWindowPos; correct position = no move, no flicker."""
        results = []
        for win, work in list(getattr(self, "_countdown_windows", [])):
            try:
                ok, info = place_tk_window_right_middle(win, work)
            except Exception as exc:
                ok, info = False, {"err": f"exc:{type(exc).__name__}"}
            results.append(info)
        if results:
            self._placement_results = results
            try:
                _write_ov_diag(
                    ov_countdown_geoms=str(results)[:400],
                    ov_placement_err=";".join(
                        str(r.get("err", "")) for r in results
                        if r.get("err"))[:200],
                )
            except Exception:
                pass

    def _primary_work_rect(self):
        infos, monitor_err = list_monitor_infos_detail()
        self._monitor_err = monitor_err
        if monitor_err:
            try:
                _write_ov_diag(ov_monitor_err=str(monitor_err)[:200])
            except Exception:
                pass
        for info in infos:
            if info.get("primary"):
                return tuple(info["work"])
        if infos:
            return tuple(infos[0]["work"])
        return (0, 0, self.root.winfo_screenwidth(),
                self.root.winfo_screenheight())

    def _render(self) -> None:
        """Refresh the countdown label from the last known state.

        While paused the label shows 已暂停 clearly instead of a running
        countdown; the frozen remaining time is shown next to it so the
        parent can see what is held. While unknown (no fresh status
        report from the service) it shows "剩余 --:--" — a placeholder,
        never a stale countdown presented as current. Runs on the Tk
        thread via after(). After a text change, any window that now
        overflows its work area is re-clamped (position only).
        """
        text = _countdown_text(self._unknown, self._remaining,
                               self._paused,
                               getattr(self, "_parent_mode", False))
        labels = list(self._labels)
        windows = list(getattr(self, "_countdown_windows", []))

        def _apply():
            for lb in labels:
                lb.config(text=text)
            # Text width may have changed: re-place in Win32 space
            # (<=2px skip, so steady-state renders never move it).
            if windows:
                self.ensure_countdown_positions()

        self.root.after(0, _apply)

    def set_remaining(self, seconds: int, paused: bool = False,
                      parent_mode: bool = False) -> None:
        self._remaining = max(0, int(seconds))
        self._paused = bool(paused)
        self._parent_mode = bool(parent_mode)
        self._unknown = False
        self._render()

    def show_parent_pin(self, pin_attempt_fn) -> None:
        """Parent-mode PIN dialog (家长 button). Until v0.3.5 the
        button was a stub that did nothing — PIN entry only existed
        on the lock screen. Same pipe + lockout as the lock screen;
        granted starts parent mode (metering pauses, auto re-lock
        on lock/switch/idle per agent rules)."""
        if getattr(self, "_parent_dialog", None) is not None:
            try:
                self._parent_dialog.lift()
                self._parent_dialog.focus_force()
            except Exception:
                pass
            return
        dlg = tk.Toplevel(self.root)
        self._parent_dialog = dlg
        dlg.title("家长模式")
        dlg.attributes("-topmost", True)
        dlg.configure(bg="#1f2937")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        dlg.geometry(f"320x190+{(sw - 320) // 2}+{(sh - 190) // 2}")
        tk.Label(dlg, text="输入家长 PIN", fg="white", bg="#1f2937",
                 font=("Segoe UI", 14, "bold")).pack(pady=(14, 6))
        entry = tk.Entry(dlg, show="•", font=("Segoe UI", 16), width=12,
                         justify="center")
        entry.pack(pady=6)
        msg = tk.Label(dlg, text="", fg="#f87171", bg="#1f2937",
                       font=("Segoe UI", 10))
        msg.pack()
        btn_row = tk.Frame(dlg, bg="#1f2937")
        btn_row.pack(pady=8)

        def close():
            self._parent_dialog = None
            try:
                dlg.destroy()
            except Exception:
                pass

        def submit():
            pin = entry.get().strip()
            entry.delete(0, "end")
            try:
                result = pin_attempt_fn(pin)
            except Exception:
                result = "unavailable"
            if result is True or result == "granted":
                close()
            elif result == "locked_out":
                msg.config(text="输错太多次，请稍后再试。")
            elif result == "unavailable":
                msg.config(text="服务未响应，请用家长账号登录或面板加时。")
            else:
                msg.config(text="PIN 不正确")

        tk.Button(btn_row, text="解锁", command=submit,
                  font=("Segoe UI", 12), bg="#2563eb", fg="white").pack(
                      side="left", padx=6)
        tk.Button(btn_row, text="取消", command=close,
                  font=("Segoe UI", 12), bg="#374151", fg="white").pack(
                      side="left", padx=6)
        entry.bind("<Return>", lambda e: submit())
        dlg.protocol("WM_DELETE_WINDOW", close)
        try:
            entry.focus_force()
        except Exception:
            pass

    def set_unknown(self) -> None:
        """No fresh status report: show the placeholder. Idempotent."""
        if not self._unknown:
            self._unknown = True
            self._render()

    def set_paused(self, paused: bool) -> None:
        """Show / clear the paused state, keeping the frozen remaining."""
        self._paused = bool(paused)
        self._render()

    # --- Black-cover 熄屏听 (v0.3.3) ---------------------------------
    # S0 Modern Standby laptop: powering displays off sleeps the
    # machine and stops the music. Instead, cover every monitor
    # with a black window and report "display off" manually.
    # Any key/click/mouse-move dismisses -> metering resumes, so
    # there is no way to look at the screen for free.

    @property
    def cover_shown(self) -> bool:
        return bool(getattr(self, "_black_covers", None))

    def show_black_cover(self, on_dismiss) -> None:
        if self.cover_shown:
            return
        covers = []
        rects = list_monitor_rects() or [
            (0, 0, self.root.winfo_screenwidth(),
             self.root.winfo_screenheight())]
        try:
            for (x, y, mw, mh) in rects:
                cover = tk.Toplevel(self.root)
                cover.attributes("-topmost", True)
                cover.overrideredirect(True)
                cover.protocol("WM_DELETE_WINDOW", lambda: None)
                cover.configure(bg="black", cursor="none")
                cover.geometry(f"{mw}x{mh}{x:+d}{y:+d}")
                cover.bind("<Key>", lambda e: self.dismiss_black_cover(reason="key"))
                cover.bind("<Button>", lambda e: self.dismiss_black_cover(reason="click"))
                cover.bind("<Motion>", self._cover_motion)
                covers.append(cover)
        except Exception as exc:
            for c in covers:
                try:
                    c.destroy()
                except Exception:
                    pass
            log_event("overlay", "show_cover_fail", err=str(exc))
            _write_ov_diag(ov_cover_shown=False, ov_last_ev=f"show_cover_fail:{type(exc).__name__}")
            return
        self._black_covers = covers
        self._cover_dismiss = on_dismiss
        self._cover_shown_at = time.monotonic()
        self._cover_mouse_at = None
        # Wake state machine initialized by overlay_host _wake_poll.
        self._wake_armed = False
        self._wake_baseline_input_tick = None
        try:
            self._black_covers[0].focus_force()
        except Exception:
            pass
        _write_ov_diag(ov_cover_shown=True, ov_last_ev="show_cover")

    def _cover_motion(self, event) -> None:
        if time.monotonic() - self._cover_shown_at < 1.5:
            return
        pos = (event.x_root, event.y_root)
        if self._cover_mouse_at is None:
            self._cover_mouse_at = pos
            return
        if abs(pos[0] - self._cover_mouse_at[0]) + abs(pos[1] - self._cover_mouse_at[1]) > 8:
            self.dismiss_black_cover(reason='motion')

    def _fg_is_cover(self):
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetAncestor.restype = wintypes.HWND
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            fg = user32.GetForegroundWindow()
            if not fg:
                return False
            covers = getattr(self, "_black_covers", []) or []
            cover_hwnds = set()
            for c in covers:
                try:
                    frame_hex = c.wm_frame()
                    if frame_hex:
                        cover_hwnds.add(int(frame_hex, 16))
                except Exception:
                    pass
                try:
                    wid = c.winfo_id()
                    cover_hwnds.add(int(wid))
                    root_hwnd = user32.GetAncestor(wintypes.HWND(wid), 2)  # GA_ROOT
                    if root_hwnd:
                        cover_hwnds.add(int(root_hwnd))
                except Exception:
                    pass
            return int(fg) in cover_hwnds
        except Exception:
            return None

    def dismiss_black_cover(self, reason="unknown") -> None:
        covers = getattr(self, "_black_covers", None)
        if not covers:
            return
        fg = self._fg_is_cover()
        log_event("overlay", "dismiss_cover", reason=reason, shown=True, fg_is_cover=fg)
        _write_ov_diag(
            ov_fg_is_cover=(-1 if fg is None else int(bool(fg))),
            ov_last_ev=f"dismiss:{reason}",
            ov_cover_shown=False,
        )
        self._black_covers = []
        self._wake_armed = False
        self._wake_baseline_input_tick = None
        for cover in covers:
            try:
                cover.destroy()
            except Exception:
                pass
        callback = getattr(self, "_cover_dismiss", None)
        self._cover_dismiss = None
        if callback is not None:
            try:
                callback()
            except Exception:
                pass
        # v0.9.30: black-cover wake is a layout-change suspect —
        # debounced countdown rebuild covers any misplacement.
        try:
            self.request_rebuild("cover_dismiss")
        except Exception:
            pass

    def show_lock(self, on_pin, lockout_status=None,
                  rest_status=None, on_rest_unlock=None,
                  title="今天的时间用完了") -> None:
        """Open the full-screen lock window (in its own thread).

        ``lockout_status`` is a callable returning (locked, seconds_left),
        polled by the LockScreen to show the brute-force lockout
        countdown and disable the submit button. None = no lockout
        support (old caller); the agent always passes its own.
        The live LockScreen is tracked in ``self._lock`` so the host can
        dismiss it when the service clears the lock (see dismiss_lock).
        A second show_lock while one is already shown is a no-op — the
        screen is already up.
        """
        from overlay import LockScreen
        if self._lock is not None and not self._lock.closed:
            return
        lock = LockScreen(on_pin, lockout_status=lockout_status,
                          rest_status=rest_status, title=title,
                          on_rest_unlock=on_rest_unlock,
                          on_close=lambda: setattr(self, "_lock", None))
        self._lock = lock
        threading.Thread(target=lock.run, daemon=True).start()

    @property
    def lock_shown(self) -> bool:
        """True while a LockScreen is up (and not yet closed)."""
        return self._lock is not None and not self._lock.closed

    def dismiss_lock(self) -> None:
        """Close the LockScreen if one is shown (service cleared the
        lock, e.g. correct PIN via the pipe or panel add-time). The
        destroy is scheduled on the lock window's own Tk loop; if it
        somehow fails, Win+L + the service re-lock loop still enforce
        the lock, so a stuck UI can never free the session."""
        lock = self._lock
        if lock is None or lock.closed:
            return
        # Flag, not cross-Tcl after(): LockScreen._refresh_rest (its own
        # loop) destroys itself — thread-safe (v0.9.25).
        lock._dismiss_requested = True

    def show_rest_reminder(self, minutes: int) -> None:
        """Bottom-right clear reminder: forced rest in X minutes
        (20/10/1, user spec 2026-12-26). Auto-dismiss 30 s.
        v0.9.30: no fixed WxH — auto-size, position only, inside
        the primary monitor work area."""
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.title("休息提醒")
        top.attributes("-topmost", True)
        top.configure(bg="#7c2d12")
        frame = tk.Frame(top, bg="#7c2d12", padx=18, pady=12)
        frame.pack()
        tk.Label(frame, text=f"离强制休息还有 {minutes} 分钟",
                 fg="white", bg="#7c2d12",
                 font=("Segoe UI", 17, "bold")).pack(pady=(4, 4))
        tk.Label(frame, text="请合理安排进度，休息 15 分钟后可解锁继续",
                 fg="#fed7aa", bg="#7c2d12",
                 font=("Segoe UI", 11)).pack()
        top.update_idletasks()
        try:
            req_w = int(top.winfo_reqwidth())
            req_h = int(top.winfo_reqheight())
        except (TypeError, ValueError):
            req_w, req_h = 360, 110
        wx, wy, ww, wh = self._primary_work_rect()
        px = max(wx, wx + ww - req_w - 20)
        py = max(wy, wy + wh - req_h - 20)
        top.geometry(f"{px:+d}{py:+d}")
        top.deiconify()
        top.after(30000, top.destroy)

    def warn(self, seconds: int) -> None:
        """Expiry warning, centred in the primary work area.
        v0.9.30: no fixed WxH — auto-size, position only."""
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.title("时间提醒")
        top.attributes("-topmost", True)
        frame = tk.Frame(top, padx=18, pady=12)
        frame.pack()
        tk.Label(frame, text=f"还剩 {seconds // 60} 分钟",
                 font=("Segoe UI", 16, "bold")).pack(pady=(4, 8))
        tk.Label(frame, text="时间用完后电脑会自动锁屏",
                 font=("Segoe UI", 10)).pack()
        top.update_idletasks()
        try:
            req_w = int(top.winfo_reqwidth())
            req_h = int(top.winfo_reqheight())
        except (TypeError, ValueError):
            req_w, req_h = 320, 120
        wx, wy, ww, wh = self._primary_work_rect()
        px = max(wx, wx + (ww - req_w) // 2)
        py = max(wy, wy + (wh - req_h) // 2)
        top.geometry(f"{px:+d}{py:+d}")
        top.deiconify()
        top.after(15000, top.destroy)  # auto-dismiss after 15 s

    def run(self) -> None:
        self.root.mainloop()


class LockScreen:
    """Full-screen lock. Returns the entered PIN via callback; never exits
    on its own. The service (SYSTEM) also enforces Win+L + re-lock, so
    killing this window does not free the session.

    Brute-force lockout (2026-12-06): after 5 consecutive wrong PINs
    the agent locks PIN entry (5 min first, doubling per block, 30 min
    cap). While locked out the submit button is disabled and a countdown
    is shown; even the correct PIN is rejected until the lockout ends
    (the agent enforces that in try_parent_pin — this UI only displays
    it). ``lockout_status`` is a callable returning
    (locked: bool, seconds_remaining: int); None disables the display.

    ``on_pin`` contract (2026-12-06, v0.2.1 production IPC): it may
    return a bool (in-process path: True = parent mode started) or a
    result string (pipe path): "granted" closes the screen, "denied"
    shows "PIN 不正确", "locked_out" refreshes the lockout UI,
    "unavailable" (service/pipe unreachable) shows "服务未响应，请用
    家长账号登录或面板加时" — a wrong message there would be worse
    than useless, because the parent would keep retyping a right PIN.
    ``on_close`` (optional) is called when the window is destroyed, so
    the overlay can clear its reference to this screen.
    """

    def __init__(self, on_pin, lockout_status=None, on_close=None,
                 rest_status=None, on_rest_unlock=None,
                 title="今天的时间用完了"):
        self.on_pin = on_pin
        self.lockout_status = lockout_status
        self.on_close = on_close
        self.rest_status = rest_status
        self.on_rest_unlock = on_rest_unlock
        self.closed = False
        self._dismiss_requested = False
        self._lockout_after_id = None
        self.root = tk.Tk()
        self.root.title(title)
        self.root.attributes("-topmost", True)
        self.root.attributes("-fullscreen", True)
        self.root.configure(bg="#111827")
        self.root.protocol("WM_DELETE_WINDOW", lambda: None)
        self.root.bind("<Alt-F4>", lambda e: "break")
        # Cover every other monitor too: -fullscreen only covers the
        # primary, and per-user display arrangement can put the
        # primary on the dark laptop panel (2026-12-23). The PIN UI
        # stays on the primary; other screens get a plain cover.
        self._covers = []
        for (x, y, mw, mh) in list_monitor_rects():
            if x <= 0 < x + mw and y <= 0 < y + mh:
                continue  # primary: root fullscreen covers it
            cover = tk.Toplevel(self.root)
            cover.attributes("-topmost", True)
            cover.overrideredirect(True)
            cover.protocol("WM_DELETE_WINDOW", lambda: None)
            cover.configure(bg="#111827")
            cover.geometry(f"{mw}x{mh}{x:+d}{y:+d}")
            cover.protocol("WM_DELETE_WINDOW", lambda: None)
            cover.bind("<Alt-F4>", lambda e: "break")
            tk.Label(cover, text=title, fg="white",
                     bg="#111827",
                     font=("Segoe UI", 28, "bold")).pack(pady=80)
            self._covers.append(cover)
        frame = tk.Frame(self.root, bg="#111827")
        frame.place(relx=0.5, rely=0.45, anchor="center")
        self.title_label = tk.Label(frame, text=title, fg="white",
                                    bg="#111827",
                                    font=("Segoe UI", 28, "bold"))
        self.title_label.pack(pady=12)
        _sub = ("请家长输入 PIN，或在家长面板解除锁定。"
                if title == "家长已锁定电脑" else
                "电脑已锁定。明天 0 点自动恢复，或请家长加时 / 输入家长 PIN。")
        self.sub_label = tk.Label(
            frame, text=_sub,
            fg="#d1d5db", bg="#111827", font=("Segoe UI", 12))
        self.sub_label.pack(pady=8)
        # Forced-rest unlock: disabled until the 10 min rest elapsed,
        # then clickable (user spec 2026-12-23).
        self.rest_btn = tk.Button(frame, text="休息好了，解锁继续",
                                  command=self._rest_unlock,
                                  font=("Segoe UI", 15, "bold"),
                                  bg="#16a34a", fg="white",
                                  state="disabled")
        self.rest_btn.pack(pady=8)
        self.entry = tk.Entry(frame, show="•", font=("Segoe UI", 18), width=12,
                              justify="center")
        self.entry.pack(pady=12)
        self.entry.bind("<Return>", lambda e: self._submit())
        self.submit_btn = tk.Button(frame, text="家长解锁", command=self._submit,
                                    font=("Segoe UI", 14), bg="#2563eb", fg="white")
        self.submit_btn.pack(pady=8)
        self.msg = tk.Label(frame, text="", fg="#f87171", bg="#111827",
                            font=("Segoe UI", 11))
        self.msg.pack()
        # Version, visible without opening any settings (same rule as the
        # countdown overlay): the user can see which build is running.
        tk.Label(frame, text=f"Attention Time OS v{APP_VERSION}",
                 fg="#6b7280", bg="#111827", font=("Segoe UI", 10)).pack(pady=12)
        self._refresh_lockout()
        self._refresh_rest()

    def _rest(self) -> tuple[bool, int]:
        if self.rest_status is None:
            return False, 0
        try:
            resting, remaining = self.rest_status()
            return bool(resting), max(0, int(remaining))
        except Exception:
            return False, 0

    def _refresh_rest(self) -> None:
        if getattr(self, "_dismiss_requested", False) and not self.closed:
            self.destroy()
            return
        resting, remaining = self._rest()
        if resting:
            self.title_label.config(text="休息时间")
            if remaining > 0:
                self.sub_label.config(
                    text=f"已连续使用 1.5 小时，强制休息。还剩 "
                         f"{remaining // 60} 分 {remaining % 60:02d} 秒，"
                         f"到时下方按钮可点。家长可输 PIN 提前解锁。")
                self.rest_btn.config(state="disabled")
            else:
                self.sub_label.config(text="休息结束，点下方按钮解锁继续。")
                self.rest_btn.config(state="normal")
        else:
            self.rest_btn.config(state="disabled")
        if not self.closed:
            try:
                self.root.lift()
                # Don't steal focus every second when the green rest
                # button is clickable (keyboard Space/Enter, v0.9.25).
                if not (resting and remaining == 0):
                    self.entry.focus_force()
            except Exception:
                pass
            try:
                self.root.after(1000, self._refresh_rest)
            except Exception:
                pass

    def _rest_unlock(self) -> None:
        if self.on_rest_unlock is None:
            return
        try:
            self.rest_btn.config(state="disabled", text="解锁中...")
        except Exception:
            pass
        try:
            result = self.on_rest_unlock()
        except Exception:
            result = "unavailable"
        if result is True or result == "granted":
            self.destroy()
            return
        try:
            self.rest_btn.config(text="休息好了，解锁继续")
        except Exception:
            pass
        if result == "unavailable":
            self.msg.config(
                text="服务未响应，请重试或输入家长 PIN / 用家长面板恢复。")
        else:
            self.msg.config(text="休息尚未结束，请稍后再试。")
        try:
            _write_ov_diag(ov_last_ev=f"rest_unlock:{result}")
        except Exception:
            pass
        self._refresh_rest()

    def _lockout(self) -> tuple[bool, int]:
        """Current lockout state, or (False, 0) if unavailable / not locked."""
        if self.lockout_status is None:
            return False, 0
        try:
            locked, remaining = self.lockout_status()
            return bool(locked), max(0, int(remaining))
        except Exception:
            return False, 0

    def _set_locked_ui(self, locked: bool, remaining: int) -> None:
        """Disable/enable PIN entry and show (or clear) the lockout message."""
        state = "disabled" if locked else "normal"
        self.entry.config(state=state)
        self.submit_btn.config(state=state)
        if locked:
            self.msg.config(text=format_lockout_message(remaining))
        # When unlocked the message is left alone unless it was the
        # lockout text — _submit() sets the message for wrong PINs.

    def _refresh_lockout(self) -> None:
        """Re-poll the lockout state once a second while locked out, so
        the countdown ticks and the button re-enables on expiry. Only
        one chain ever runs: this invocation clears its own id first,
        and callers only start a chain when none is running."""
        self._lockout_after_id = None
        locked, remaining = self._lockout()
        if locked:
            self._set_locked_ui(True, remaining)
            self._lockout_after_id = self.root.after(1000, self._refresh_lockout)
        else:
            # Only clear a lockout message; a wrong-PIN message is
            # overwritten by the next _submit() anyway.
            try:
                text = self.msg.cget("text")
            except Exception:
                text = ""
            if isinstance(text, str) and text.startswith("输错太多次"):
                self.msg.config(text="")
            self._set_locked_ui(False, 0)

    def destroy(self) -> None:
        """Close the window (called by the overlay when the service
        clears the lock). Idempotent; fires on_close once."""
        if self.closed:
            return
        self.closed = True
        try:
            self.root.destroy()
        except Exception:
            pass
        if self.on_close is not None:
            try:
                self.on_close()
            except Exception:
                pass

    def _submit(self) -> None:
        locked, remaining = self._lockout()
        if locked:
            self._set_locked_ui(True, remaining)
            if self._lockout_after_id is None:
                self._refresh_lockout()
            return
        pin = self.entry.get().strip()
        self.entry.delete(0, "end")
        try:
            result = self.on_pin(pin)
        except Exception:
            result = False
        if result is True or result == "granted":
            if self._lockout_after_id is not None:
                try:
                    self.root.after_cancel(self._lockout_after_id)
                except Exception:
                    pass
                self._lockout_after_id = None
            self.destroy()
        elif result == "unavailable":
            self.msg.config(text="服务未响应，请用家长账号登录或面板加时。")
        else:
            # False / "denied" / anything else: wrong PIN. This failure
            # may have just triggered the lockout.
            locked, remaining = self._lockout()
            if locked:
                self._set_locked_ui(True, remaining)
                if self._lockout_after_id is None:
                    self._refresh_lockout()
            else:
                self.msg.config(text="家长 PIN 不正确，请重试。")

    def run(self) -> None:
        self.root.mainloop()


def run_overlay_thread(remaining_getter, on_screen_off, on_parent_mode_request):
    """Start the countdown overlay in its own thread; returns the object."""
    overlay = CountdownOverlay(on_screen_off, on_parent_mode_request)
    t = threading.Thread(target=overlay.run, daemon=True)
    t.start()
    return overlay
