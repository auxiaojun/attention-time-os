"""Named-pipe IPC between the SYSTEM service and the user-session overlay.

THE BUG THIS FIXES (2026-12-06, three-pass review of v0.2.0): in
service mode agent.overlay is None and there was no IPC at all, so the
full-screen LockScreen with PIN entry never appeared in production.
Only Win+L + the re-lock loop enforced the lock, and the parent could
only unlock via Switch User or panel add-time. The user explicitly
wants PIN unlock on the laptop.

DESIGN (security first):
- Pipe: \\\\.\\pipe\\AttentionTimeOS, message mode, one client at a time.
  SDDL DACL: Builtin Users may read+write (connect + talk), SYSTEM and
  Builtin Admins have full control. Charlie (a standard user) CAN
  connect — that is the point — but the pipe only ever carries one
  thing: a PIN attempt in, a granted/denied/locked_out verdict out.
- PIN VERIFICATION HAPPENS ONLY IN THE SERVICE. The overlay never sees
  the PIN salt/hash (they live in config.json, SYSTEM + Admins only)
  and the plaintext PIN is never written to any file. The overlay
  sends the typed PIN over the pipe; the service runs it through the
  SAME try_parent_pin choke point as the in-process overlay (PBKDF2
  verify + the 5-attempt brute-force lockout), and replies with a
  verdict. A correct verdict makes the service clear the lock itself;
  the overlay then sees lock.json clear and dismisses the screen.
- LOCKOUT RULE (decided here, documented): an attempt made WHILE
  locked out is rejected WITHOUT calling verify and WITHOUT touching
  the lockout timer — spamming attempts during a lockout cannot extend
  it forever. A malformed PIN (not 4-8 ASCII digits) is rejected
  locally by the client without a round trip and does NOT count as a
  failed attempt (it is a typo, not a guess).
- FAILURE MODES: pipe unavailable (service down) -> the client gets
  None and the LockScreen shows "服务未响应，请用家长账号登录或面板
  加时"; the Win+L lock still stands. A client that connects and
  never sends is bounded: the server aborts the connection after
  10 s, so one stuck client cannot hold the pipe forever.
- Off Windows every transport call is a safe no-op (server start
  returns False, client returns None); the pure protocol functions
  (build/parse/decide/handle) are platform-independent and unit-tested
  on Linux.
"""
from __future__ import annotations

import json
import re as _re
import threading
import time

PIPE_NAME = r"\\.\pipe\AttentionTimeOS"

# SDDL: BU (Builtin Users) read+write, SY + BA full control. The
# service (SYSTEM) creates the pipe; the overlay (Charlie, standard
# user) connects as BU.
PIPE_SDDL = "O:SYD:(A;;GRGW;;;BU)(A;;GA;;;SY)(A;;GA;;;BA)"

MAX_REQUEST_BYTES = 1024
CONNECTION_TIMEOUT_S = 2.0  # a connected-but-silent client is aborted

_PIN_RE = _re.compile(r"^[0-9]{4,8}$")  # ASCII digits only (cf. core)


# ----------------------------------------------------------------------
# Pure protocol (platform-independent, unit-tested)
# ----------------------------------------------------------------------

def build_pin_request(pin: str) -> bytes:
    """Encode a verify request. Raises ValueError on a malformed PIN."""
    if not isinstance(pin, str) or _PIN_RE.match(pin) is None:
        raise ValueError("PIN must be 4-8 ASCII digits")
    return (json.dumps({"action": "verify", "pin": pin},
                       sort_keys=True) + "\n").encode()


def build_rest_unlock_request() -> bytes:
    """Encode a forced-rest unlock request (no PIN; the service only
    grants it once the 10-minute rest has actually elapsed)."""
    return (json.dumps({"action": "rest_unlock"},
                       sort_keys=True) + "\n").encode()


def build_lockout_request() -> bytes:
    """Encode a lockout-status query."""
    return (json.dumps({"action": "lockout_status"},
                       sort_keys=True) + "\n").encode()


def parse_pin_request(data: bytes) -> dict | None:
    """Decode + validate one request. Returns {"action", "pin"?} or None
    for anything malformed (bad JSON, wrong types, bad PIN format,
    unknown action, oversize). A malformed request never counts as a
    failed PIN attempt."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_REQUEST_BYTES:
        return None
    try:
        obj = json.loads(bytes(data).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    action = obj.get("action")
    if action == "lockout_status":
        if set(obj.keys()) != {"action"}:
            return None
        return {"action": "lockout_status"}
    if action == "rest_unlock":
        if set(obj.keys()) != {"action"}:
            return None
        return {"action": "rest_unlock"}
    if action == "display_report":
        if set(obj.keys()) not in ({"action", "display_on"},
                                   {"action", "display_on",
                                    "lock_ui_up"}):
            return None
        if not isinstance(obj.get("display_on"), bool):
            return None
        if not isinstance(obj.get("lock_ui_up", False), bool):
            return None
        return {"action": "display_report",
                "display_on": obj["display_on"],
                "lock_ui_up": obj.get("lock_ui_up", False)}
    if action == "verify":
        if set(obj.keys()) != {"action", "pin"}:
            return None
        pin = obj.get("pin")
        if not isinstance(pin, str) or _PIN_RE.match(pin) is None:
            return None
        return {"action": "verify", "pin": pin}
    return None


def build_pin_reply(result: str, lockout_seconds: int = 0,
                    locked: bool = False) -> bytes:
    """Encode one reply. ``result`` is one of granted / denied /
    locked_out / lockout_status."""
    return (json.dumps({"result": result,
                        "lockout_seconds": max(0, int(lockout_seconds)),
                        "locked": bool(locked)},
                       sort_keys=True) + "\n").encode()


def parse_pin_reply(data: bytes) -> dict | None:
    """Decode + validate one reply. None on anything malformed."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_REQUEST_BYTES:
        return None
    try:
        obj = json.loads(bytes(data).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    if set(obj.keys()) != {"result", "lockout_seconds", "locked"}:
        return None
    if obj["result"] not in ("granted", "denied", "locked_out",
                             "lockout_status"):
        return None
    if not isinstance(obj["lockout_seconds"], int) or isinstance(
            obj["lockout_seconds"], bool) or obj["lockout_seconds"] < 0:
        return None
    if not isinstance(obj["locked"], bool):
        return None
    return obj


def decide_pin_reply(verified: bool, locked: bool,
                     lockout_seconds: int) -> dict:
    """Map (verify outcome, lockout state) to a reply dict. Pure."""
    if verified:
        return {"result": "granted", "lockout_seconds": 0, "locked": False}
    if locked:
        return {"result": "locked_out",
                "lockout_seconds": max(0, int(lockout_seconds)),
                "locked": True}
    return {"result": "denied", "lockout_seconds": 0, "locked": False}


def handle_pin_request(data: bytes, verify_fn, lockout_status_fn,
                       rest_unlock_fn=None, display_report_fn=None) -> bytes:
    """Serve one request (server side). ``verify_fn(pin) -> bool`` is
    the choke point (Agent.try_parent_pin: PBKDF2 + lockout).
    ``lockout_status_fn() -> (locked: bool, seconds: int)``.

    Order matters and is the lockout guarantee: while locked out we
    reply locked_out WITHOUT calling verify_fn at all — the attempt is
    not counted and the timer is not extended. After a failed verify
    we re-check the lockout (this attempt may just have triggered it)
    so the reply is locked_out instead of a plain denied.
    """
    req = parse_pin_request(data)
    if req is None:
        return build_pin_reply("denied")
    if req["action"] == "display_report":
        if display_report_fn is None:
            return build_pin_reply("denied")
        try:
            ok = display_report_fn(req["display_on"], req.get("lock_ui_up", False))
        except Exception:
            ok = False
        return build_pin_reply("granted" if ok else "denied")
    if req["action"] == "rest_unlock":
        if rest_unlock_fn is None:
            return build_pin_reply("denied")
        try:
            granted, rest_left = rest_unlock_fn()
        except Exception:
            granted, rest_left = False, 0
        if granted:
            return build_pin_reply("granted")
        return build_pin_reply("denied", max(0, int(rest_left)), True)
    if req["action"] == "lockout_status":
        try:
            locked, seconds = lockout_status_fn()
        except Exception:
            locked, seconds = False, 0
        return build_pin_reply("lockout_status", seconds, bool(locked))
    # action == "verify"
    try:
        locked, seconds = lockout_status_fn()
    except Exception:
        locked, seconds = False, 0
    if locked:
        return build_pin_reply("locked_out", seconds, True)
    try:
        verified = bool(verify_fn(req["pin"]))
    except Exception:
        verified = False
    if verified:
        return build_pin_reply("granted")
    try:
        locked, seconds = lockout_status_fn()
    except Exception:
        locked, seconds = False, 0
    return build_pin_reply(**decide_pin_reply(verified, locked, seconds))


# ----------------------------------------------------------------------
# Windows transport (ctypes only; safe no-ops off Windows)
# ----------------------------------------------------------------------

def _load_win32():
    """Return (kernel32, advapi32) with explicit restype/argtypes, or
    (None, None) off Windows. Without explicit signatures ctypes
    truncates pointer-sized values on 64-bit Windows."""
    import ctypes
    from ctypes import wintypes

    if not hasattr(ctypes, "windll"):
        return None, None, None
    try:
        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
    except Exception:
        return None, None, None

    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
    kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL
    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD)]
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL
    kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.GetNamedPipeServerProcessId.restype = wintypes.BOOL
    kernel32.GetNamedPipeServerProcessId.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    kernel32.GetNamedPipeClientProcessId.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD)]
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
    kernel32.ProcessIdToSessionId.argtypes = [
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.GetLastError.restype = wintypes.DWORD
    kernel32.GetLastError.argtypes = []
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
        wintypes.BOOL)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.DWORD)]
    kernel32.LocalFree.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [wintypes.HANDLE]
    # GetSecurityInfo returns the Win32 error code directly (0 = ok),
    # NOT a BOOL + GetLastError (v0.9.25 owner-SID pipe verification).
    advapi32.GetSecurityInfo.restype = wintypes.DWORD
    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    return kernel32, advapi32, wintypes


TRUSTED_SERVER_OWNER_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544"})


def _is_trusted_server_owner_sid(sid_str) -> bool:
    return isinstance(sid_str, str) and sid_str in TRUSTED_SERVER_OWNER_SIDS


def _verify_pipe_server_owner(kernel32, advapi32, wintypes, handle):
    """Verify connected pipe handle is owned by SYSTEM/Administrators.

    Works for standard users: querying the pipe object's owner needs
    only READ_CONTROL (inside GENERIC_READ), unlike
    ProcessIdToSessionId on the SYSTEM process, which a standard user
    cannot open (ERROR_ACCESS_DENIED 5 — root cause of the dead
    rest-unlock button, v0.9.25). Returns (ok, stage, err)."""
    import ctypes
    SE_FILE_OBJECT = 1
    OWNER_SECURITY_INFORMATION = 0x00000001
    owner_sid = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    rc = int(advapi32.GetSecurityInfo(
        handle, SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION,
        ctypes.byref(owner_sid), None, None, None, ctypes.byref(sd)))
    if rc != 0 or not owner_sid.value:
        if sd.value:
            kernel32.LocalFree(sd)
        return False, "srv_owner_info", rc
    sid_str_ptr = ctypes.c_void_p()
    try:
        if not advapi32.ConvertSidToStringSidW(
                owner_sid, ctypes.byref(sid_str_ptr)) or not sid_str_ptr.value:
            return False, "srv_owner_sid_str", int(kernel32.GetLastError())
        sid_str = ctypes.wstring_at(sid_str_ptr.value)
        if not _is_trusted_server_owner_sid(sid_str):
            return False, f"srv_owner:{sid_str}", 0
        return True, "ok", 0
    finally:
        if sid_str_ptr.value:
            kernel32.LocalFree(sid_str_ptr)
        if sd.value:
            kernel32.LocalFree(sd)


class PinPipeServer:
    """Named-pipe server owned by the SYSTEM service.

    start(verify_fn, lockout_status_fn) -> bool (False off Windows or
    on failure — the caller logs a warning; the Win+L lock still
    stands without the pipe). stop() is idempotent. The accept loop
    runs on a daemon thread; each connection is handled on a worker
    thread with a 10 s abort so a silent client cannot hold the pipe.
    """

    def __init__(self, pipe_name: str = PIPE_NAME):
        self.pipe_name = pipe_name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._verify_fn = None
        self._lockout_status_fn = None

    def start(self, verify_fn, lockout_status_fn, rest_unlock_fn=None,
              display_report_fn=None) -> bool:
        import os
        if os.name != "nt":
            return False
        self._verify_fn = verify_fn
        self._lockout_status_fn = lockout_status_fn
        self._rest_unlock_fn = rest_unlock_fn
        self._display_report_fn = display_report_fn
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, daemon=True,
                                        name="pin-pipe-server")
        self._thread.start()
        return True

    def diag_snapshot(self):
        return {
            "pipe_accept_count": getattr(self, "_accept_count", 0),
            "pipe_reject_count": getattr(self, "_reject_count", 0),
            "pipe_worker_timeouts": getattr(self, "_worker_timeouts", 0),
            "pipe_read_fail_count": getattr(self, "_read_fail_count", 0),
            "pipe_parse_none_count": getattr(self, "_parse_none_count", 0),
            "pipe_exc_count": getattr(self, "_exc_count", 0),
            "pipe_last_stage": getattr(self, "_last_stage", ""),
            "pipe_last_err": getattr(self, "_last_err", 0),
            "pipe_last_read_err": getattr(self, "_last_read_err", 0),
            "pipe_last_action": getattr(self, "_last_action", ""),
            "pipe_last_disp_ret": int(getattr(self, "_last_disp_ret", -1)),
            "pipe_last_client_img": getattr(self, "_last_client_img", ""),
            "pipe_last_reject_reason": getattr(self, "_last_reject_reason", ""),
        }

    def stop(self) -> None:
        self._stop.set()
        # Unblock a pending ConnectNamedPipe by connecting once ourselves.
        try:
            _pipe_roundtrip(build_lockout_request(), self.pipe_name, 1.0)
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _make_security_attributes(self, kernel32, advapi32, wintypes):
        """SECURITY_ATTRIBUTES with the BU/SY/BA DACL, or None if the
        SDDL conversion fails (pipe is then created with the default
        descriptor — SYSTEM-only — and the overlay cannot connect;
        the caller logs this, the lock still stands)."""
        import ctypes
        try:
            sd = ctypes.c_void_p()
            sd_size = wintypes.DWORD()
            if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    PIPE_SDDL, 1, ctypes.byref(sd), ctypes.byref(sd_size)):
                return None, None

            class SECURITY_ATTRIBUTES(ctypes.Structure):
                _fields_ = [("nLength", wintypes.DWORD),
                            ("lpSecurityDescriptor", wintypes.LPVOID),
                            ("bInheritHandle", wintypes.BOOL)]

            sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES),
                                     sd.value, False)
            return sa, sd
        except Exception:
            return None, None

    def _serve(self) -> None:
        import ctypes
        from ctypes import wintypes
        loaded = _load_win32()
        kernel32, advapi32, _ = loaded
        if kernel32 is None:
            return
        PIPE_ACCESS_DUPLEX = 0x00000003  # v0.9.24: no FIRST_PIPE_INSTANCE
        PIPE_TYPE_MESSAGE = 0x00000004
        PIPE_READMODE_MESSAGE = 0x00000002
        PIPE_WAIT = 0x00000000
        ERROR_PIPE_CONNECTED = 535
        INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
        while not self._stop.is_set():
            sa, sd = self._make_security_attributes(kernel32, advapi32,
                                                    wintypes)
            sa_ptr = ctypes.byref(sa) if sa is not None else None
            try:
                handle = kernel32.CreateNamedPipeW(
                    self.pipe_name, PIPE_ACCESS_DUPLEX,
                    PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
                    4, 4096, 4096, 0, sa_ptr)  # nMaxInstances=4
            except Exception:
                time.sleep(0.5)
                continue
            if sd is not None:
                try:
                    kernel32.LocalFree(sd)
                except Exception:
                    pass
            if handle == INVALID_HANDLE_VALUE or not handle:
                time.sleep(0.5)
                continue
            try:
                connected = kernel32.ConnectNamedPipe(handle, None)
                if not connected:
                    if kernel32.GetLastError() != ERROR_PIPE_CONNECTED:
                        continue
                self._accept_count = getattr(self,'_accept_count',0)+1; self._last_stage='accept'
                self._handle_connection(kernel32, handle)
            except Exception:
                pass
            finally:
                try:
                    kernel32.DisconnectNamedPipe(handle)
                except Exception:
                    pass
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass

    def _handle_connection(self, kernel32, handle) -> None:
        """Read one request, reply once, with a 10 s abort bound."""
        import ctypes
        from ctypes import wintypes
        result: dict = {}

        def _work() -> None:
            try:
                buf = ctypes.create_string_buffer(MAX_REQUEST_BYTES)
                read = wintypes.DWORD(0)
                ok = kernel32.ReadFile(handle, buf, MAX_REQUEST_BYTES - 1,
                                       ctypes.byref(read), None)
                if not ok or read.value == 0:
                    err = int(kernel32.GetLastError()) if not ok else 0
                    self._read_fail_count = getattr(self, "_read_fail_count", 0) + 1
                    self._last_read_err = err
                    self._last_stage = "read_empty" if ok else "read_fail"
                    result["reply"] = None
                    return
                raw = buf.raw[:read.value]
                while not raw.endswith(b"\n") and len(raw) < MAX_REQUEST_BYTES:
                    ok = kernel32.ReadFile(handle, buf, MAX_REQUEST_BYTES - 1,
                                           ctypes.byref(read), None)
                    if not ok or read.value == 0:
                        break
                    raw += buf.raw[:read.value]
                disp_fn = getattr(self, "_display_report_fn", None)
                _req = parse_pin_request(raw)
                if _req is None:
                    self._parse_none_count = getattr(self, "_parse_none_count", 0) + 1
                    self._last_stage = "parse_none"
                    self._last_action = f"bad:{len(raw)}"
                else:
                    self._last_action = str(_req.get("action", ""))
                if _req and _req.get("action") == "display_report":
                    img, img_err = _client_image_detail(kernel32, handle)
                    if not _is_overlay_image_path(img):
                        disp_fn = None
                        self._reject_count = getattr(self, "_reject_count", 0) + 1
                        self._last_stage = "reject_client"
                        self._last_reject_reason = "client_not_overlay"
                        self._last_err = img_err
                        self._last_client_img = img
                    else:
                        self._last_stage = "disp_ok" if disp_fn is not None else "disp_fn_none"
                def _tracked_disp(on, lock_up=False):
                    ret = bool(disp_fn(on, lock_up))
                    self._last_disp_ret = 1 if ret else 0
                    return ret
                result["reply"] = handle_pin_request(
                    raw, self._verify_fn, self._lockout_status_fn,
                    getattr(self, "_rest_unlock_fn", None),
                    _tracked_disp if disp_fn is not None else None)
            except Exception as exc:
                self._exc_count = getattr(self, "_exc_count", 0) + 1
                self._last_stage = f"exc:{type(exc).__name__}"
                result["reply"] = None

        worker = threading.Thread(target=_work, daemon=True)
        worker.start()
        worker.join(timeout=CONNECTION_TIMEOUT_S)
        if worker.is_alive():
            self._worker_timeouts = getattr(self,'_worker_timeouts',0)+1; self._last_stage='worker_timeout'
        reply = result.get("reply")
        if reply is None:
            return  # silent / timed-out client: connection is dropped
        try:
            written = wintypes.DWORD(0)
            kernel32.WriteFile(handle, reply, len(reply),
                               ctypes.byref(written), None)
            try:
                kernel32.FlushFileBuffers(handle)
            except Exception:
                pass
        except Exception:
            pass


def _pipe_roundtrip_ex(request: bytes, pipe_name: str,
                       timeout_s: float) -> tuple[bytes | None, str, int]:
    """Like _pipe_roundtrip, returning (reply, stage, win_err)."""
    import os
    if os.name != "nt":
        return None, "non_nt", 0
    loaded = _load_win32()
    kernel32, advapi32, wintypes = loaded
    if kernel32 is None or advapi32 is None:
        return None, "no_win32", 0
    import ctypes
    GENERIC_READ_WRITE = 0xC0000000
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    deadline = time.monotonic() + max(0.5, timeout_s)
    handle = INVALID_HANDLE_VALUE
    last_err = 0
    while time.monotonic() < deadline:
        handle = kernel32.CreateFileW(
            pipe_name, GENERIC_READ_WRITE, 0, None, OPEN_EXISTING,
            0x00100000 | 0x00010000, None)
        if handle != INVALID_HANDLE_VALUE and handle:
            break
        last_err = int(kernel32.GetLastError())
        handle = INVALID_HANDLE_VALUE
        if not kernel32.WaitNamedPipeW(pipe_name, 200):
            time.sleep(0.1)
    if handle == INVALID_HANDLE_VALUE or not handle:
        return None, "create_file", last_err
    try:
        ok_owner, owner_stage, owner_err = _verify_pipe_server_owner(
            kernel32, advapi32, wintypes, handle)
        if not ok_owner:
            return None, owner_stage, owner_err
        written = wintypes.DWORD(0)
        if not kernel32.WriteFile(handle, request, len(request),
                                  ctypes.byref(written), None):
            return None, "write", int(kernel32.GetLastError())
        buf = ctypes.create_string_buffer(MAX_REQUEST_BYTES)
        while time.monotonic() < deadline:
            avail = wintypes.DWORD(0)
            if kernel32.PeekNamedPipe(handle, None, 0, None,
                                      ctypes.byref(avail), None):
                if avail.value > 0:
                    read = wintypes.DWORD(0)
                    if kernel32.ReadFile(handle, buf, MAX_REQUEST_BYTES - 1,
                                         ctypes.byref(read), None) and read.value:
                        return buf.raw[:read.value], "ok", 0
                    return None, "read", int(kernel32.GetLastError())
            else:
                return None, "peek_err", int(kernel32.GetLastError())
            time.sleep(0.05)
        return None, "peek_timeout", 0
    except Exception as exc:
        return None, f"exc:{type(exc).__name__}", 0
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def _pipe_roundtrip(request: bytes, pipe_name: str,
                    timeout_s: float) -> bytes | None:
    raw, _stage, _err = _pipe_roundtrip_ex(request, pipe_name, timeout_s)
    return raw


def verify_pin_via_pipe(pin: str, pipe_name: str = PIPE_NAME,
                        timeout_s: float = 5.0) -> dict | None:
    """Ask the service to verify a PIN. Returns the parsed reply dict
    (granted / denied / locked_out), or None if the pipe is unavailable.
    A malformed PIN is rejected locally as denied (no round trip, no
    attempt counted). Never raises."""
    try:
        request = build_pin_request(pin)
    except ValueError:
        return {"result": "denied", "lockout_seconds": 0, "locked": False}
    try:
        raw = _pipe_roundtrip(request, pipe_name, timeout_s)
    except Exception:
        return None
    if raw is None:
        return None
    return parse_pin_reply(raw)


def query_lockout_status_via_pipe(pipe_name: str = PIPE_NAME,
                                  timeout_s: float = 2.0) -> tuple[bool, int] | None:
    """Ask the service for the current PIN lockout state. Returns
    (locked, seconds_remaining), or None if the pipe is unavailable."""
    try:
        raw = _pipe_roundtrip(build_lockout_request(), pipe_name, timeout_s)
    except Exception:
        return None
    if raw is None:
        return None
    reply = parse_pin_reply(raw)
    if reply is None or reply["result"] != "lockout_status":
        return None
    return reply["locked"], reply["lockout_seconds"]


def rest_unlock_via_pipe(pipe_name: str = PIPE_NAME,
                         timeout_s: float = 5.0) -> dict | None:
    """Ask the service to end the forced rest (granted only after the
    rest elapsed). Returns parsed reply or None if pipe unavailable."""
    try:
        raw, stage, err = _pipe_roundtrip_ex(
            build_rest_unlock_request(), pipe_name, timeout_s)
    except Exception:
        return None
    if raw is None:
        try:
            from diag_log import log_event
            from overlay import _write_ov_diag
            log_event("overlay", "pipe_client_fail",
                      stage=f"rest:{stage}", err=int(err))
            _write_ov_diag(ov_pipe_fail_stage=f"rest:{stage}",
                           ov_pipe_fail_err=int(err))
        except Exception:
            pass
        return None
    return parse_pin_reply(raw)


_last_pipe_diag_ts = 0.0


def report_display_via_pipe(display_on: bool, lock_ui_up: bool = False,
                            pipe_name: str = PIPE_NAME,
                            timeout_s: float = 2.0) -> bool:
    global _last_pipe_diag_ts
    try:
        req = (json.dumps({"action": "display_report",
                           "display_on": bool(display_on),
                           "lock_ui_up": bool(lock_ui_up)}) + "\n").encode()
        raw, stage, err = _pipe_roundtrip_ex(req, pipe_name, timeout_s)
        now = time.monotonic()
        if not raw:
            if now - _last_pipe_diag_ts >= 5.0:
                _last_pipe_diag_ts = now
                try:
                    from diag_log import log_event
                    from overlay import _write_ov_diag
                    log_event("overlay", "pipe_client_fail", stage=stage, err=err)
                    _write_ov_diag(ov_pipe_fail_stage=stage, ov_pipe_fail_err=int(err))
                except Exception:
                    pass
            return False
        ok = json.loads(raw.decode()).get("result") == "granted"
        if ok and now - _last_pipe_diag_ts >= 10.0:
            _last_pipe_diag_ts = now
            try:
                from overlay import _write_ov_diag
                _write_ov_diag(ov_pipe_fail_stage="", ov_pipe_fail_err=0,
                               ov_pipe_ok_ts=time.time())
            except Exception:
                pass
        return ok
    except Exception as exc:
        if time.monotonic() - _last_pipe_diag_ts >= 5.0:
            _last_pipe_diag_ts = time.monotonic()
            try:
                from overlay import _write_ov_diag
                _write_ov_diag(ov_pipe_fail_stage=f"report_exc:{type(exc).__name__}",
                               ov_pipe_fail_err=0)
            except Exception:
                pass
        return False


def _client_image_detail(kernel32, handle) -> tuple[str, int]:
    try:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD(0)
        if not kernel32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)) or pid.value == 0:
            return "", int(kernel32.GetLastError())
        proc = kernel32.OpenProcess(0x1000, False, pid.value)
        if not proc:
            return "", int(kernel32.GetLastError())
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if not kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                return "", int(kernel32.GetLastError())
            return buf.value, 0
        finally:
            kernel32.CloseHandle(proc)
    except Exception:
        return "", -1


def _is_overlay_image_path(img: str) -> bool:
    if not img:
        return False
    import os as _os, sys as _sys
    expected = _os.path.join(
        _os.path.dirname(_os.path.abspath(_sys.executable)),
        "AttentionTimeOverlay.exe")
    return img.lower() == expected.lower()


def _client_image(kernel32, handle) -> str:
    try:
        import ctypes
        from ctypes import wintypes
        pid=wintypes.DWORD(0)
        if not kernel32.GetNamedPipeClientProcessId(handle,ctypes.byref(pid)): return ""
        proc=kernel32.OpenProcess(0x1000,False,pid.value)
        if not proc: return ""
        try:
            buf=ctypes.create_unicode_buffer(1024); size=wintypes.DWORD(1024)
            if not kernel32.QueryFullProcessImageNameW(proc,0,buf,ctypes.byref(size)): return ""
            return buf.value
        finally: kernel32.CloseHandle(proc)
    except Exception: return ""

def _client_is_overlay(kernel32, handle) -> bool:
    """True only if pipe client process image is the overlay exe."""
    try:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD(0)
        if not kernel32.GetNamedPipeClientProcessId(
                handle, ctypes.byref(pid)) or pid.value == 0:
            return False
        proc = kernel32.OpenProcess(0x1000, False, pid.value)
        if not proc:
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if not kernel32.QueryFullProcessImageNameW(
                    proc, 0, buf, ctypes.byref(size)):
                return False
            import os as _os, sys as _sys
            expected = _os.path.join(
                _os.path.dirname(_os.path.abspath(_sys.executable)),
                "AttentionTimeOverlay.exe")
            return buf.value.lower() == expected.lower()
        finally:
            kernel32.CloseHandle(proc)
    except Exception:
        return False
