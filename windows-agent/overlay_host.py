"""Overlay host: runs in the logged-on user session (Scheduled Task at logon).

The SYSTEM service cannot draw windows on the user's desktop, so this
small process owns the Tkinter UI and talks to the service only through
local files + a named pipe — it never reads state.bin (DPAPI/SYSTEM)
and never sees the PIN hash:

- Countdown: polls %ProgramData%\\AttentionTimeOS\\status.json once a
  second (written by the service every tick). Fresh report -> countdown
  (or 已暂停); missing/stale/malformed -> "剩余 --:--" placeholder,
  never a stale number presented as current. See service_status.py.
- Lock screen: polls lock.json once a second. Fresh "locked" marker ->
  show the full-screen LockScreen; marker cleared -> dismiss it. The
  lock itself is enforced by the service (Win+L + re-lock loop); the
  file is only a UI signal, so dismissing the screen can never free
  the session.
- PIN unlock: the LockScreen sends the typed PIN over the named pipe
  \\\\.\\pipe\\AttentionTimeOS to the service, which verifies it via
  try_parent_pin (PBKDF2 + brute-force lockout) and replies
  granted/denied/locked_out. See pin_pipe.py. Pipe unreachable ->
  "服务未响应，请用家长账号登录或面板加时".
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from display_state import (default_display_state_path, monotonic_ms,
                           read_display_on)
from overlay import CountdownOverlay, start_display_power_watcher
from pin_pipe import (query_lockout_status_via_pipe,
                      report_display_via_pipe, rest_unlock_via_pipe,
                      verify_pin_via_pipe)
from service_status import (default_lock_path, default_lock_ui_path,
                            default_status_path, load_lock_marker,
                            load_service_status, lock_is_active,
                            status_is_fresh, write_lock_ui_heartbeat)
from winapi import WinApi


def _base_dir() -> str:
    """Frozen (PyInstaller onefile): next to the .exe. Dev: next to source."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


STATUS_PATH = default_status_path()
LOCK_PATH = default_lock_path()
LOCK_UI_PATH = default_lock_ui_path()


def pin_attempt_via_pipe(pin: str, verify_fn=verify_pin_via_pipe):
    """One PIN attempt through the service pipe, mapped onto the
    LockScreen on_pin contract: "granted" closes the screen, False
    shows "PIN 不正确", "locked_out" refreshes the lockout UI,
    "unavailable" shows the service-unreachable message. ``verify_fn``
    is injectable for tests."""
    try:
        reply = verify_fn(pin)
    except Exception:
        return "unavailable"
    if reply is None:
        return "unavailable"
    result = reply.get("result")
    if result == "granted":
        return "granted"
    if result == "locked_out":
        return "locked_out"
    return False


def lockout_status_via_pipe(query_fn=query_lockout_status_via_pipe):
    """(locked, seconds_remaining) from the service, or (False, 0) if
    the pipe is unreachable. Injectable for tests."""
    try:
        status = query_fn()
    except Exception:
        return False, 0
    if status is None:
        return False, 0
    return bool(status[0]), max(0, int(status[1]))


def rest_unlock_result(reply) -> str:
    """Map rest-unlock pipe reply: granted / denied / unavailable
    (pipe down is NOT 'rest not over' — v0.9.25)."""
    if reply is None:
        return "unavailable"
    return "granted" if reply.get("result") == "granted" else "denied"


def rest_status_value(st, now_mono_ms) -> tuple[bool, int]:
    if not status_is_fresh(st, now_mono_ms):
        return False, 0
    return (bool(st.get("resting")),
            int(st.get("rest_remaining_seconds", 0)))


def poll_once(overlay, *, status_path, lock_path, now_mono_ms,
              lock_ui_path=None, pin_attempt_fn=None,
              lockout_status_fn=None, watcher=None) -> None:
    """One poll cycle: refresh the countdown from status.json, show /
    dismiss the lock screen from lock.json, and report whether the
    lock screen is up (lock-UI heartbeat) so the service's re-lock
    loop pauses while the parent is typing the PIN. Pure enough to
    unit test with a mocked overlay; never raises (a failed poll just
    leaves the previous UI state, and the next second retries)."""
    if pin_attempt_fn is None:
        pin_attempt_fn = pin_attempt_via_pipe
    if lockout_status_fn is None:
        lockout_status_fn = lockout_status_via_pipe
    try:
        status = load_service_status(status_path)
    except Exception:
        status = None
    try:
        if status_is_fresh(status, now_mono_ms):
            overlay.set_remaining(status["remaining_seconds"],
                                  status["paused"],
                                  status.get("parent_mode", False))
            # Forced-rest reminder (20/10/1 min): status carries the
            # minutes for 30 s; toast once per new value.
            reminder = status.get("rest_reminder_minutes", 0)
            if reminder and reminder != getattr(
                    overlay, "_last_rest_reminder", 0):
                overlay._last_rest_reminder = reminder
                overlay.show_rest_reminder(reminder)
            elif not reminder:
                overlay._last_rest_reminder = 0
            warn = status.get("warn_minutes", 0)
            if warn and warn != getattr(overlay, "_last_warn", 0):
                overlay._last_warn = warn
                overlay.warn(warn * 60)
            elif not warn:
                overlay._last_warn = 0
        else:
            overlay.set_unknown()
    except Exception:
        pass
    if getattr(overlay, "_resume_dismiss", False):
        overlay._resume_dismiss = False
        if getattr(overlay, "cover_shown", False):
            overlay.dismiss_black_cover(reason='host')
    try:
        marker = load_lock_marker(lock_path)
    except Exception:
        marker = None
    try:
        if lock_is_active(marker, now_mono_ms):
            if getattr(overlay, "cover_shown", False):
                overlay.dismiss_black_cover(reason='host')
            # Hotplug: monitor layout changed while locked -> rebuild
            # lock covers so a newly plugged screen is not uncovered.
            try:
                from winapi import list_monitor_rects as _rects
                _sig = tuple(sorted(_rects()))
                if _sig and overlay.lock_shown and getattr(
                        overlay, "_lock_rect_sig", None) != _sig:
                    overlay.dismiss_lock()
                elif _sig and not overlay.lock_shown:
                    overlay._lock_rect_sig = _sig
            except Exception:
                pass
            if not overlay.lock_shown:
                def _rest_status():
                    return rest_status_value(
                        load_service_status(status_path), monotonic_ms())

                def _rest_unlock():
                    return rest_unlock_result(rest_unlock_via_pipe())

                _st = load_service_status(status_path) or {}
                if _st.get("resting"):
                    _title = "强制休息中"
                elif int(_st.get("remaining_seconds", 0)) > 0:
                    _title = "家长已锁定电脑"
                else:
                    _title = "今天的时间用完了"
                overlay.show_lock(pin_attempt_fn,
                                  lockout_status=lockout_status_fn,
                                  rest_status=_rest_status, title=_title,
                                  on_rest_unlock=_rest_unlock)
        elif overlay.lock_shown:
            overlay.dismiss_lock()
    except Exception:
        pass
    # Lock-UI heartbeat: tells the service the LockScreen is up, so its
    # re-lock loop pauses while the parent types the PIN. Written every
    # poll (1 s) reflecting the current state — when the overlay dies
    # the heartbeat goes stale within 3 s and the service re-locks.
    if lock_ui_path is not None:
        try:
            write_lock_ui_heartbeat(lock_ui_path,
                                    shown=bool(overlay.lock_shown),
                                    now_mono_ms=now_mono_ms)
        except Exception:
            pass
    # Display-layout backstop (v0.9.30): hotplug/lid/dock/taskbar
    # changes that no broadcast caught still rebuild the countdown
    # (debounced in request_rebuild; consumed on the Tk thread).
    try:
        from winapi import monitor_layout_signature
        _layout_sig = monitor_layout_signature()
        if _layout_sig and getattr(overlay, "_countdown_sig", None) != _layout_sig:
            if hasattr(overlay, "request_rebuild"):
                overlay.request_rebuild("layout_sig")
    except Exception:
        pass
    try:
        import threading as _th
        if watcher is None or watcher._is_foreground_session():
            if True:
                _th.Thread(target=report_display_via_pipe,
                           args=(watcher.display_on if watcher else True,
                                 bool(getattr(overlay, "lock_shown",
                                              False))),
                           kwargs={"timeout_s": 0.5}, daemon=True).start()
    except Exception:
        pass


_mutex_handle = None


def _acquire_single_instance() -> bool:
    global _mutex_handle
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        _mutex_handle = kernel32.CreateMutexW(
            None, False, "Local\\AttentionTimeOS-Overlay")
        return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


WAKE_VKS = (0x1B, 0x0D, 0x20, 0x01, 0x02)


def wake_check_once(overlay, watcher, user32=None, now=None) -> None:
    """100ms wake detector while black cover is shown (v0.9.22)."""
    if not getattr(overlay, "cover_shown", False):
        return
    # 4h hold-cap safety net: if watcher exited manual_off, drop cover.
    if watcher is not None and not getattr(watcher, "_manual_off", True):
        overlay.dismiss_black_cover(reason="manual_off_cleared")
        return
    shown_at = getattr(overlay, "_cover_shown_at", 0.0)
    if (now if now is not None else time.monotonic()) - shown_at < 1.5:
        return
    if user32 is None:
        if os.name != "nt":
            return
        import ctypes
        user32 = ctypes.windll.user32
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]

    # Arm only after all wake buttons/keys are released (avoids instant
    # self-dismiss from clicking 熄屏听 button).
    if not getattr(overlay, "_wake_armed", False):
        if any(user32.GetAsyncKeyState(k) & 0x8000 for k in WAKE_VKS):
            return
        for k in WAKE_VKS:
            user32.GetAsyncKeyState(k)  # flush stale 0x0001 transition bits
        overlay._wake_baseline_input_tick = (
            watcher._last_input_tick() if watcher is not None else None)
        overlay._wake_armed = True
        return

    # Primary signal: session-wide GetLastInputInfo (any key/click/move,
    # independent of cover focus and UIPI).
    if watcher is not None:
        base_tick = getattr(overlay, "_wake_baseline_input_tick", None)
        cur_tick = watcher._last_input_tick()
        if base_tick is not None and cur_tick is not None and cur_tick != base_tick:
            overlay.dismiss_black_cover(reason="last_input")
            return

    # Secondary signal: async key state (held OR pressed since last poll).
    if any(user32.GetAsyncKeyState(k) & 0x8001 for k in WAKE_VKS):
        overlay.dismiss_black_cover(reason="async_key")

def should_write_fg_diag(watcher) -> bool:
    """Only the console-foreground session may write the shared
    ov_diag foreground fields (v0.9.52, based on v0.9.33).

    An overlay runs in EVERY logged-on session and all of them write
    the same ProgramData ov_diag.json. The display report was already
    gated this way, but the foreground-app diag write was not: the
    parent's background session kept overwriting Charlie's foreground
    app/title with its own (empty or lock-screen) values every 5 s,
    so the panel showed unknown/wrong app while Charlie was using
    the computer. No watcher (or a watcher that cannot tell) keeps
    the old fail-open behaviour."""
    if watcher is None:
        return True
    try:
        return bool(watcher._is_foreground_session())
    except Exception:
        return True


def main() -> int:
    if os.name != "nt":
        print("overlay_host.py runs on Windows only.", file=sys.stderr)
        return 1
    if not _acquire_single_instance():
        return 0  # another overlay already runs in this session
    # DPI awareness BEFORE any window (v0.9.30): SYSTEM DPI aware
    # (1), not per-monitor (2). Tk 8.6 ignores WM_DPICHANGED and
    # tk scaling is interpreter-global, so with (2) a countdown
    # created on one monitor was clipped ("字大框小", buttons gone)
    # on the other when the two scalings differed. With (1) DWM
    # scales the whole window uniformly — clipping is impossible —
    # and EnumDisplayMonitors coordinates are virtualized into the
    # same space Tk uses. Slight bitmap stretch on the secondary
    # monitor is the accepted trade. (No PerMonitorV2 manifest is
    # injected by the PyInstaller build — checked build-windows.yml.)
    # v0.9.31: SetProcessDpiAwareness returns HRESULT, never raises —
    # a manifest/compat override returns E_ACCESSDENIED silently and
    # coordinates then live in a different space than Tk (countdown
    # landed mid-Dell). Record hr + readback actual into diag.
    _dpi_hr = "none"
    try:
        import ctypes
        _hr = ctypes.windll.shcore.SetProcessDpiAwareness(1)
        _dpi_hr = f"0x{_hr & 0xFFFFFFFF:08x}"
    except Exception as _exc:
        _dpi_hr = f"exc:{type(_exc).__name__}"
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        from winapi import get_process_dpi_awareness_actual
        _dpi_actual = get_process_dpi_awareness_actual()
    except Exception:
        _dpi_actual = -1
    try:
        from overlay import _write_ov_diag
        _write_ov_diag(ov_dpi_mode=1, ov_dpi_hr=_dpi_hr,
                       ov_dpi_actual=_dpi_actual)
    except Exception:
        pass
    api = WinApi()
    # The display-power watcher is what makes 熄屏听 actually pause
    # metering: it reports GUID_CONSOLE_DISPLAY_STATE changes to the
    # shared file the SYSTEM service polls (see display_state.py). If
    # it fails to start, the service falls back to "display ON"
    # (fail closed) — metering keeps counting, never free time.
    watcher = start_display_power_watcher(default_display_state_path())

    overlay = None

    def on_screen_off():
        # Black-cover 熄屏听 (v0.3.3): powering displays off sleeps
        # this S0-standby laptop and stops the music, so cover the
        # screens black and report "off" manually instead. Any
        # input dismisses the cover and metering resumes.
        if watcher is not None:
            watcher.set_manual_off(True,reason='host')
        if overlay is not None:
            overlay.show_black_cover(
                lambda: watcher.set_manual_off(False,reason='host')
                if watcher is not None else None)

    def on_parent():
        if overlay is not None:
            overlay.show_parent_pin(pin_attempt_via_pipe)

    overlay = CountdownOverlay(on_screen_off, on_parent)
    if watcher is not None:
        watcher.restore_persisted_power_state()
        watcher.on_display_resume = None
        watcher.on_hold_timeout = lambda: setattr(overlay, "_resume_dismiss", True)
        # v0.9.30: WM_DISPLAYCHANGE / work-area / display-wake ->
        # debounced countdown rebuild (flag only, watcher thread).
        watcher.on_display_change = (
            lambda reason: overlay.request_rebuild(reason))

    _last_poll_diag = [0.0]

    def wake_poll():
        try:
            wake_check_once(overlay, watcher)
        except Exception:
            pass
        delay_ms = 100 if getattr(overlay, "cover_shown", False) else 500
        overlay.root.after(delay_ms, wake_poll)

    def poll():
        now = time.monotonic()
        if now - _last_poll_diag[0] >= 5.0:
            _last_poll_diag[0] = now
            # v0.9.52: background sessions must not overwrite the
            # foreground session's app/title in the shared diag file.
            if should_write_fg_diag(watcher):
                try:
                    from overlay import _write_ov_diag
                    from winapi import foreground_window_info_detail
                    _fg_app, _fg_title, _fg_err = \
                        foreground_window_info_detail()
                    _write_ov_diag(
                        ov_fg_app=_fg_app, ov_fg_title=_fg_title,
                        ov_fg_err=_fg_err,
                        ov_poll_ts=time.time(),
                        ov_cover_shown=bool(
                            getattr(overlay, "cover_shown", False)),
                        ov_wake_armed=bool(
                            getattr(overlay, "_wake_armed", False)),
                    )
                except Exception as _exc:
                    try:
                        from overlay import _write_ov_diag
                        _write_ov_diag(
                            ov_fg_err=f"overlay_exc:{type(_exc).__name__}",
                            ov_poll_ts=time.time())
                    except Exception:
                        pass
        poll_once(overlay, status_path=STATUS_PATH, lock_path=LOCK_PATH,
                  lock_ui_path=LOCK_UI_PATH, now_mono_ms=monotonic_ms(),
                  watcher=watcher)
        # Consume debounced countdown rebuilds on the Tk thread.
        if hasattr(overlay, "process_pending_rebuild"):
            overlay.process_pending_rebuild()
        overlay.root.after(1000, poll)

    overlay.root.after(200, wake_poll)
    overlay.root.after(1000, poll)
    overlay.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
