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
import time as _time

from display_state import (default_display_state_path,
                           display_on_from_report, idle_ms_from_report,
                           load_display_report,
                           monotonic_ms as _monotonic_ms)

_WIN_MONITOR_TYPES_READY = False
_WIN_RECT = None
_WIN_PHYSICAL_MONITOR = None
_WIN_MONITOR_ENUM_PROC = None
_WIN_MONITOR_INFO = None

MONITORINFOF_PRIMARY = 0x00000001


def _ensure_monitor_win32():
    """Bind user32/dxva2 signatures once with module-level ctypes types.

    IMPORTANT: never assign locally-defined Structure/WINFUNCTYPE classes
    to global ctypes function .argtypes — subsequent callers with their own
    local classes will hit ArgumentError and silently return [].
    (v0.9.23: that pollution made ov_monitor_rects="[]" on the real laptop.)
    """
    global _WIN_MONITOR_TYPES_READY, _WIN_RECT, _WIN_PHYSICAL_MONITOR, _WIN_MONITOR_ENUM_PROC, _WIN_MONITOR_INFO
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if not _WIN_MONITOR_TYPES_READY:
        class RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                        ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        class PHYSICAL_MONITOR(ctypes.Structure):
            _fields_ = [("hPhysicalMonitor", wintypes.HANDLE),
                        ("szPhysicalMonitorDescription",
                         wintypes.WCHAR * 128)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD),
                        ("rcMonitor", RECT),
                        ("rcWork", RECT),
                        ("dwFlags", wintypes.DWORD)]

        _WIN_RECT = RECT
        _WIN_PHYSICAL_MONITOR = PHYSICAL_MONITOR
        _WIN_MONITOR_INFO = MONITORINFO
        # WINFUNCTYPE on Windows; CFUNCTYPE fallback only so Linux unit
        # tests can inject a fake windll and exercise this binding code.
        _functype = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        _WIN_MONITOR_ENUM_PROC = _functype(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
            ctypes.POINTER(RECT), wintypes.LPARAM)

        user32.EnumDisplayMonitors.restype = wintypes.BOOL
        user32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC, ctypes.POINTER(RECT),
            _WIN_MONITOR_ENUM_PROC, wintypes.LPARAM]
        kernel32.GetLastError.restype = wintypes.DWORD
        kernel32.GetLastError.argtypes = []
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        user32.GetMonitorInfoW.argtypes = [
            wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
        _WIN_MONITOR_TYPES_READY = True
    return ctypes, wintypes, user32, kernel32


def _bind_dxva2(ctypes, wintypes):
    dxva2 = ctypes.windll.dxva2
    dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
    dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [
        wintypes.HMONITOR, ctypes.POINTER(wintypes.DWORD)]
    dxva2.GetPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
    dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [
        wintypes.HMONITOR, wintypes.DWORD, ctypes.POINTER(_WIN_PHYSICAL_MONITOR)]
    dxva2.SetVCPFeature.restype = wintypes.BOOL
    dxva2.SetVCPFeature.argtypes = [
        wintypes.HANDLE, ctypes.c_ubyte, wintypes.DWORD]
    dxva2.GetVCPFeatureAndVCPFeatureReply.restype = wintypes.BOOL
    dxva2.GetVCPFeatureAndVCPFeatureReply.argtypes = [
        wintypes.HANDLE, ctypes.c_ubyte, ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    dxva2.DestroyPhysicalMonitors.restype = wintypes.BOOL
    dxva2.DestroyPhysicalMonitors.argtypes = [
        wintypes.DWORD, ctypes.POINTER(_WIN_PHYSICAL_MONITOR)]
    return dxva2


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


def list_monitor_rects() -> list[tuple[int, int, int, int]]:
    """[(x, y, width, height)] for every attached monitor, in
    virtual-screen coordinates. [] off Windows / on failure.

    The overlay needs this because each Windows user has their own
    display arrangement: on Charlie's laptop the Dell external
    monitor is primary in the parent account but the (dark) laptop
    panel is primary in Charlie's, so a countdown positioned from
    winfo_screenwidth() landed on the black laptop screen after a
    reboot (2026-12-23) while metering ran correctly. The overlay
    therefore draws on EVERY monitor.

    v0.9.23: uses the module-level _WIN_RECT/_WIN_MONITOR_ENUM_PROC
    bound once by _ensure_monitor_win32(); locally-defined ctypes
    types here previously collided with the argtypes that
    set_monitors_power_ddc_detail had installed globally, and this
    silently returned [] (ov_monitor_rects="[]" on the real laptop).
    """
    if os.name != "nt":
        return []
    try:
        _ct, _wt, user32, _k32 = _ensure_monitor_win32()
        rects: list[tuple[int, int, int, int]] = []

        def _cb(_hmon, _hdc, lprc, _lparam):
            r = lprc.contents
            rects.append((int(r.left), int(r.top),
                          int(r.right - r.left), int(r.bottom - r.top)))
            return True

        cb = _WIN_MONITOR_ENUM_PROC(_cb)
        if not user32.EnumDisplayMonitors(None, None, cb, 0):
            return []
        return [r for r in rects if r[2] > 0 and r[3] > 0]
    except Exception:
        return []


def list_monitor_infos_detail() -> tuple[list[dict], str]:
    """(infos, err) — list_monitor_infos with the failure reason
    (v0.9.32). err is "" on success; "non_nt" off Windows;
    "enum_fail:{GetLastError}" when EnumDisplayMonitors fails;
    "zero_monitors" when enumeration succeeds but yields no usable
    monitor (GetMonitorInfoW failing for every HMONITOR lands here
    too); "exc:{type}:{msg}" on exception. The overlay reports err
    as ov_monitor_err so an empty list is never silently swallowed
    (v0.9.30 fell back to winfo_screenwidth with no trace)."""
    if os.name != "nt":
        return [], "non_nt"
    try:
        ct, _wt, user32, k32 = _ensure_monitor_win32()
        infos: list[dict] = []

        def _cb(hmon, _hdc, _lprc, _lparam):
            mi = _WIN_MONITOR_INFO()
            mi.cbSize = ct.sizeof(_WIN_MONITOR_INFO)
            if user32.GetMonitorInfoW(hmon, ct.byref(mi)):
                m, w = mi.rcMonitor, mi.rcWork
                mon = (int(m.left), int(m.top),
                       int(m.right - m.left), int(m.bottom - m.top))
                wrk = (int(w.left), int(w.top),
                       int(w.right - w.left), int(w.bottom - w.top))
                if mon[2] > 0 and mon[3] > 0 and wrk[2] > 0 and wrk[3] > 0:
                    infos.append({
                        "monitor": mon,
                        "work": wrk,
                        "primary": bool(mi.dwFlags & MONITORINFOF_PRIMARY),
                    })
            return True

        cb = _WIN_MONITOR_ENUM_PROC(_cb)
        if not user32.EnumDisplayMonitors(None, None, cb, 0):
            return [], f"enum_fail:{int(k32.GetLastError())}"
        if not infos:
            return [], "zero_monitors"
        return infos, ""
    except Exception as exc:
        return [], f"exc:{type(exc).__name__}:{str(exc)[:80]}"


def list_monitor_infos() -> list[dict]:
    """[{monitor: (x,y,w,h), work: (x,y,w,h), primary: bool}] for
    every attached monitor (v0.9.30). `work` is rcWork — the area
    excluding the taskbar — which is where the countdown must sit;
    positioning from rcMonitor could put it under a docked taskbar.
    [] off Windows / on failure. Uses the module-level MONITORINFO
    bound once by _ensure_monitor_win32() (never a local class —
    see the v0.9.23 argtypes-pollution note there). Callers that
    need the failure reason use list_monitor_infos_detail()."""
    return list_monitor_infos_detail()[0]


def countdown_position_rect(rect, width: int, height: int,
                            margin_px: int = 16) -> tuple[int, int]:
    """Top-left for a width x height box at the right-middle of
    `rect` (x, y, w, h), margin_px from the right edge, clamped
    fully inside (v0.9.32; pure, negative coords fine). Single
    source for place_tk_window_right_middle so the Win32 placement
    and any fallback compute the identical target."""
    wx, wy, ww, wh = (int(v) for v in rect)
    width, height = int(width), int(height)
    px = wx + ww - width - int(margin_px)
    py = wy + (wh - height) // 2
    px = max(wx, min(px, wx + ww - width))
    py = max(wy, min(py, wy + wh - height))
    return int(px), int(py)


def monitor_layout_signature(infos: list[dict] | None = None) -> tuple:
    """Stable comparable signature for display topology / work-area
    changes (v0.9.30): order-independent; any monitor rect, work
    rect or primary-flag change changes the signature. The overlay
    host polls this and rebuilds the countdown windows on change
    (hotplug / lid / USB-C dock / taskbar move)."""
    items = list_monitor_infos() if infos is None else infos
    return tuple(sorted(
        (tuple(i["monitor"]), tuple(i["work"]), bool(i["primary"]))
        for i in items
    ))


SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
GA_ROOT = 2


def get_process_dpi_awareness_actual() -> int:
    """Actual PROCESS_DPI_AWARENESS: 0=unaware,1=system,2=per_monitor,
    -1=unknown/off Windows (v0.9.31). SetProcessDpiAwareness returns
    HRESULT (no exception): a manifest/compat override yields
    E_ACCESSDENIED and the requested mode silently never applies —
    only this readback proves what is really in effect."""
    if os.name != "nt":
        return -1
    try:
        import ctypes
        val = ctypes.c_int(-1)
        hr = int(ctypes.windll.shcore.GetProcessDpiAwareness(
            None, ctypes.byref(val)))
        return int(val.value) if hr == 0 else -1
    except Exception:
        return -1


def place_tk_window_right_middle(win, work_rect, margin_px: int = 16):
    """Place realized Tk toplevel at right-middle of work_rect via
    Win32 GetWindowRect+SetWindowPos (v0.9.31): coordinates and size
    share the exact Win32 space (negative X included), unlike Tk
    geometry("+x+y") whose -X means distance from primary right edge
    and which withdraw-state overrideredirect windows often ignore.
    <=2px already-correct -> skip move (no flicker). Returns
    (ok, info dict with target/actual/moved or err)."""
    if os.name != "nt":
        return False, {"err": "non_nt"}
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _ensure_monitor_win32()
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_WIN_RECT)]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        hwnd = None
        try:
            frame_hex = win.wm_frame()
            if frame_hex and int(frame_hex, 16):
                hwnd = wintypes.HWND(int(frame_hex, 16))
        except Exception:
            hwnd = None
        if not hwnd:
            hwnd = user32.GetAncestor(wintypes.HWND(win.winfo_id()), GA_ROOT)
        if not hwnd:
            return False, {"err": "no_hwnd"}
        r = _WIN_RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return False, {"err": f"get_rect:{kernel32.GetLastError()}"}
        w = int(r.right - r.left); h = int(r.bottom - r.top)
        if w <= 0 or h <= 0:
            return False, {"err": f"bad_size:{w}x{h}"}
        px, py = countdown_position_rect(work_rect, w, h, margin_px)
        if abs(int(r.left) - px) <= 2 and abs(int(r.top) - py) <= 2:
            return True, {"target": (px, py),
                          "actual": (int(r.left), int(r.top), w, h),
                          "moved": False}
        if not user32.SetWindowPos(hwnd, None, px, py, 0, 0,
                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE):
            return False, {"err": f"swp:{kernel32.GetLastError()}"}
        r2 = _WIN_RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r2))
        return True, {"target": (px, py),
                      "actual": (int(r2.left), int(r2.top),
                                 int(r2.right - r2.left),
                                 int(r2.bottom - r2.top)),
                      "moved": True}
    except Exception as exc:
        return False, {"err": f"exc:{type(exc).__name__}:{str(exc)[:80]}"}


def foreground_window_info_detail() -> tuple[str, str, str]:
    """(process exe basename, window title, err) of foreground window.

    v0.9.52 (based on v0.9.33): err is "" on success, else a short
    code the parent panel can show (no_fg / no_pid / open / query /
    exc:<type> / non_nt) instead of silently reporting empty — the
    v0.9.33 silent ("","") made "not uploaded" undiagnosable.
    Also declares full ctypes signatures: without restype=HANDLE,
    OpenProcess's 64-bit handle was truncated to a 32-bit int, so
    QueryFullProcessImageNameW could fail intermittently and the
    process name came back empty while the title was present."""
    if os.name != "nt":
        return "", "", "non_nt"
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetForegroundWindow.argtypes = []
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "", "", "no_fg"
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        title = title_buf.value.strip()[:200]
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return "", title, "no_pid"
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return "", title, "open"
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if not kernel32.QueryFullProcessImageNameW(
                    handle, 0, buf, ctypes.byref(size)):
                return "", title, "query"
            return os.path.basename(buf.value), title, ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception as exc:
        return "", "", f"exc:{type(exc).__name__}"


def foreground_window_info() -> tuple[str, str]:
    """(process exe basename, window title) of foreground window.
    ("","") off-Windows or on any failure. v0.9.33 parent panel."""
    app, title, _err = foreground_window_info_detail()
    return app, title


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


def parse_session_info_ex(raw: bytes) -> tuple[int, int, int] | None:
    """(SessionId, SessionState, SessionFlags) from a WTSINFOEXW
    buffer, or None if too short.

    Layout (verified against live diagnostics 2026-12-23): DWORD
    Level at +0, then 4 bytes of padding — WTSINFOEX_LEVEL1_W
    contains LARGE_INTEGER fields, so the union is 8-byte aligned
    and Level1 starts at +8, NOT +4. SessionId +8, SessionState
    +12, SessionFlags +16. v0.2.5-v0.2.8 read flags at +12, which
    is actually SessionState (0 = WTSActive while Charlie sat at
    his unlocked desktop), so the agent believed the workstation
    was permanently locked and never counted a second."""
    if len(raw) < 20:
        return None
    import struct
    session_id, state, flags = struct.unpack_from("<Iii", raw, 8)
    return int(session_id), int(state), int(flags)


def _read_vcp(dxva2, hpm, code: int, wintypes, ctypes) -> int | None:
    cur = wintypes.DWORD(0)
    mx = wintypes.DWORD(0)
    if dxva2.GetVCPFeatureAndVCPFeatureReply(
            hpm, code, None, ctypes.byref(cur), ctypes.byref(mx)):
        return int(cur.value)
    return None


def set_monitors_power_ddc_detail(
    on: bool,
    *,
    use_luminance: bool = True,
    ddc_mode: str | None = None,
    saved_luminance: dict[str, int] | None = None,
    cmd_gap_s: float = 0.08,
) -> tuple[int, str, dict[str, int]]:
    """DDC/CI control for physical monitors.

    ddc_mode:
      - "none": no DDC calls (black cover + internal panel brightness only).
      - "luminance" (default): VCP 0x10 brightness 0 / restore saved value.
      - "luminance_contrast": VCP 0x10 + VCP 0x12 to 0 / restore saved values.
      - "power": legacy VCP 0xD6 (1=on, 4=standby) — avoid on USB-C
        Dell S2725DC: 0xD6=4 drops its DDC/CI responder and every later
        command fails err=31 until the monitor power button is pressed
        (v0.9.22 real-machine diag, 2026-12-26).

    If ddc_mode is None, derives from use_luminance for backward
    compatibility. Unknown modes fall back to "luminance" (never to
    "power": a typo must not send 0xD6=4). Adjacent DDC commands are
    spaced cmd_gap_s apart (USB-C DP-Aux bridges return err=31 when
    Get/Set VCP calls land back-to-back).
    Returns (ok_count, summary_str, new_saved_vcp_map).
    """
    mode = (ddc_mode or ("luminance" if use_luminance else "power")).strip().lower()
    if mode not in ("none", "luminance", "luminance_contrast", "power"):
        mode = "luminance"
    if mode == "none":
        return 0, "mode:none", dict(saved_luminance or {})
    if os.name != "nt":
        return 0, "non_nt", dict(saved_luminance or {})
    try:
        ctypes, wintypes, user32, kernel32 = _ensure_monitor_win32()
        dxva2 = _bind_dxva2(ctypes, wintypes)

        hmonitors: list[int] = []

        def _cb(hmon, _hdc, _lprc, _lparam):
            if hmon:
                hmonitors.append(int(hmon))
            return True

        cb = _WIN_MONITOR_ENUM_PROC(_cb)
        if not user32.EnumDisplayMonitors(None, None, cb, 0):
            return 0, f"enum_fail:{kernel32.GetLastError()}", dict(saved_luminance or {})

        done = 0
        notes: list[str] = []
        new_saved: dict[str, int] = dict(saved_luminance or {})

        for idx, hmon in enumerate(hmonitors):
            count = wintypes.DWORD(0)
            if not dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(
                    wintypes.HMONITOR(hmon), ctypes.byref(count)) or count.value == 0:
                notes.append(f"h{idx}:num_fail:{kernel32.GetLastError()}")
                continue
            arr = (_WIN_PHYSICAL_MONITOR * count.value)()
            if not dxva2.GetPhysicalMonitorsFromHMONITOR(
                    wintypes.HMONITOR(hmon), count.value, arr):
                notes.append(f"h{idx}:get_fail:{kernel32.GetLastError()}")
                continue
            try:
                for p_idx, pm in enumerate(arr):
                    desc = (pm.szPhysicalMonitorDescription or f"m{idx}_{p_idx}").strip()[:24]
                    base_key = f"{idx}:{p_idx}:{desc}"
                    if mode in ("luminance", "luminance_contrast"):
                        codes = ((0x10, 70), (0x12, 75)) if mode == "luminance_contrast" else ((0x10, 70),)
                        ok_all = True
                        last_err = 0
                        for c_idx, (vcp, fallback_val) in enumerate(codes):
                            k = base_key if vcp == 0x10 else f"{base_key}:c{vcp:02x}"
                            if on:
                                target = int(new_saved.get(k, fallback_val))
                                if target <= 0:
                                    target = fallback_val
                                ok = bool(dxva2.SetVCPFeature(pm.hPhysicalMonitor, vcp, target))
                                if not ok:
                                    last_err = int(kernel32.GetLastError())
                                    ok_all = False
                            else:
                                cur = _read_vcp(dxva2, pm.hPhysicalMonitor, vcp, wintypes, ctypes)
                                if cur is not None and cur > 0:
                                    new_saved[k] = cur
                                if cmd_gap_s > 0:
                                    _time.sleep(cmd_gap_s)
                                ok = bool(dxva2.SetVCPFeature(pm.hPhysicalMonitor, vcp, 0))
                                if not ok:
                                    last_err = int(kernel32.GetLastError())
                                    ok_all = False
                            if c_idx + 1 < len(codes) and cmd_gap_s > 0:
                                _time.sleep(cmd_gap_s)
                        if ok_all:
                            done += 1
                            notes.append(f"{desc}:{mode}:ok")
                        else:
                            notes.append(f"{desc}:{mode}:err={last_err}")
                    else:
                        ok = bool(dxva2.SetVCPFeature(
                            pm.hPhysicalMonitor, 0xD6, 1 if on else 4))
                        if ok:
                            done += 1
                            notes.append(f"{desc}:pwr:ok")
                        else:
                            notes.append(f"{desc}:pwr:err={kernel32.GetLastError()}")
            finally:
                dxva2.DestroyPhysicalMonitors(count.value, arr)
        return done, ";".join(notes)[:180], new_saved
    except Exception as exc:
        return 0, f"exc:{type(exc).__name__}", dict(saved_luminance or {})


def set_monitors_power_ddc(on: bool) -> int:
    """Backward-compatible wrapper returning ok monitor count.
    Defaults to luminance mode (never 0xD6) since v0.9.23."""
    done, _detail, _saved = set_monitors_power_ddc_detail(on, ddc_mode="luminance")
    return done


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
        """Number of attached monitors (EnumDisplayMonitors). 1 off Windows.

        v0.9.23: goes through list_monitor_rects() so it shares the
        module-level ctypes types instead of installing its own local
        callback type over the global EnumDisplayMonitors argtypes."""
        if not self._is_windows:
            return 1
        rects = list_monitor_rects()
        return max(1, len(rects))

    def screen_off_mode(self) -> None:
        """Power ALL displays off (SC_MONITORPOWER, 2). Audio keeps playing.
        This is the explicit '熄屏听' action: the user taps it in the overlay,
        displays go dark, metering pauses until any input wakes them.

        NOTE (v0.3.3): no longer used by 熄屏听 on the real laptop —
        S0 Modern Standby sleeps the whole machine on display-off.
        Kept for completeness; black cover + DDC is the live path."""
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
    # SESSION-0 RULE (v0.2.5, first real install): the agent runs as a
    # SYSTEM service in session 0. Anything that asks about "this
    # session" — the getpass module (the process owner: SYSTEM),
    # OpenInputDesktop, LockWorkStation, GetLastInputInfo — answers
    # for session 0, never for the person at the console. v0.2.4
    # shipped exactly that: active_username() always returned
    # "SYSTEM", so Charlie was never recognised and the countdown
    # never moved. Everything below therefore goes through WTS
    # (console-session queries) or the overlay's report file.
    _WTS_USER_NAME = 5          # WTS_INFO_CLASS.WTSUserName
    _WTS_SESSION_INFO_EX = 25   # WTS_INFO_CLASS.WTSSessionInfoEx
    _WTS_SESSIONSTATE_LOCK = 0
    _WTS_SESSIONSTATE_UNLOCK = 1

    def _console_session_id(self) -> int | None:
        try:
            sid = self._ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
            if sid == 0xFFFFFFFF:
                return None
            return int(sid)
        except Exception:
            return None

    def _wts_query(self, session_id: int, info_class: int):
        """(buffer, byte_count) from WTSQuerySessionInformationW, or
        None. Caller MUST free the buffer with WTSFreeMemory."""
        import ctypes
        buf = ctypes.c_void_p()
        nbytes = ctypes.c_ulong(0)
        ok = self._ctypes.windll.wtsapi32.WTSQuerySessionInformationW(
            None, session_id, info_class,
            ctypes.byref(buf), ctypes.byref(nbytes))
        if not ok or not buf.value:
            return None
        return buf, int(nbytes.value)

    def active_username(self) -> str:
        """Username logged on at the console ("" if nobody is).

        WTS, not getpass: the service process runs as SYSTEM, so the
        process owner is never Charlie."""
        if not self._is_windows:
            return os.environ.get("USERNAME") or os.environ.get("USER") or ""
        sid = self._console_session_id()
        if sid is None:
            return ""
        try:
            got = self._wts_query(sid, self._WTS_USER_NAME)
            if got is None:
                return ""
            buf, _ = got
            try:
                import ctypes
                return ctypes.wstring_at(buf.value) or ""
            finally:
                self._ctypes.windll.wtsapi32.WTSFreeMemory(buf)
        except Exception:
            return ""

    def _session_info_ex(self) -> tuple[int, int, int] | None:
        """(SessionId, SessionState, SessionFlags) for the console
        session, or None if the query failed. Raw values, for
        diagnostics. Offsets: see parse_session_info_ex."""
        sid = self._console_session_id()
        if sid is None:
            return None
        try:
            got = self._wts_query(sid, self._WTS_SESSION_INFO_EX)
            if got is None:
                return None
            buf, nbytes = got
            try:
                import ctypes
                return parse_session_info_ex(
                    ctypes.string_at(buf.value, nbytes))
            finally:
                self._ctypes.windll.wtsapi32.WTSFreeMemory(buf)
        except Exception:
            return None

    def is_workstation_locked(self) -> bool:
        """True if the console session is locked or nobody is logged on.

        WTSSessionInfoEx SessionFlags: 0 = lock, 1 = unlock,
        0xFFFFFFFF = unknown. Unknown/failure returns False so metering
        is not silently paused; the display-state report still gates
        counting. Nobody logged on returns True (nothing to meter)."""
        if not self._is_windows:
            return False
        if not self.active_username():
            return True
        info = self._session_info_ex()
        if info is None:
            return False
        return info[2] == self._WTS_SESSIONSTATE_LOCK

    def diagnostics(self) -> dict:
        """What the metering gates actually see, for the heartbeat.

        Added 2026-12-23 after the installed countdown still did not
        move in Charlie's session (v0.2.7): reading the code could
        not distinguish a wrong console username, a reversed lock
        flag, or a display report stuck off. The agent now reports
        the raw gate inputs to the server every heartbeat so the
        failure is visible in data, not guessed at."""
        report = None
        report_age = None
        try:
            report = load_display_report(self._display_state_path)
            if report is not None:
                report_age = self.monotonic_ms() - int(report["monotonic_ms"])
        except Exception:
            report = None
        info = self._session_info_ex() if self._is_windows else None
        return {
            "console_session_id": (self._console_session_id()
                                   if self._is_windows else None),
            "console_username": self.active_username(),
            "struct_session_id": info[0] if info else None,
            "session_state": info[1] if info else None,
            "session_flags": info[2] if info else None,
            "workstation_locked": self.is_workstation_locked(),
            "display_on": self.display_on(),
            "display_report_on": (bool(report["on"])
                                  if report is not None else None),
            "display_report_age_ms": report_age,
        }

    def lock_workstation(self) -> bool:
        """Lock the console session (disconnect it to the logon screen).

        The Win32 lock call from session 0 does not lock the console
        user's session; WTSDisconnectSession does. The session and
        its programs are preserved; logging back in reconnects to
        the same desktop, where the overlay lock screen is waiting.
        Callers gate on Charlie being the console user."""
        if not self._is_windows:
            return False
        sid = self._console_session_id()
        if sid is None:
            return False
        try:
            return bool(self._ctypes.windll.wtsapi32.WTSDisconnectSession(
                None, sid, False))
        except Exception:
            return False

    def last_input_idle_ms(self) -> int:
        """ms since last keyboard/mouse input at the console.

        Measured by the overlay in the user session and read from its
        report file (GetLastInputInfo here would measure session 0,
        which never receives input). Unknown/stale returns a huge
        value so parent mode times out — fail safe, never assume
        activity."""
        if not self._is_windows:
            return 0
        try:
            idle = idle_ms_from_report(
                load_display_report(self._display_state_path),
                self.monotonic_ms())
            if idle is not None:
                return idle
        except Exception:
            pass
        return 10 ** 9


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
