"""v0.9.25: pipe owner-SID verification (rest button root cause),
rest-unlock unavailable/denied/granted, 1-min rest reminder."""
import ctypes
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import overlay
import overlay_host
import pin_pipe
from core import REST_REMINDER_MINUTES
from version import APP_VERSION


class FakeWintypes:
    DWORD = ctypes.c_ulong
    HANDLE = ctypes.c_void_p


class FakeKernel32:
    def __init__(self):
        self.freed = []
        self.process_id_to_session_calls = 0
        self.closed = []

    def GetLastError(self):
        return 5

    def LocalFree(self, ptr):
        self.freed.append(ptr.value if hasattr(ptr, "value") else ptr)
        return None

    def ProcessIdToSessionId(self, pid, sess):
        self.process_id_to_session_calls += 1
        return False  # err=5 for standard user querying SYSTEM

    def CreateFileW(self, *a):
        return 123

    def WaitNamedPipeW(self, *a):
        return True

    def WriteFile(self, handle, req, n, written, _):
        written._obj.value = n
        return True

    def PeekNamedPipe(self, handle, _a, _b, _c, avail, _d):
        avail._obj.value = 10
        return True

    def ReadFile(self, handle, buf, n, read, _):
        data = b'{"ok":1}\n'
        ctypes.memmove(buf, data, len(data))
        read._obj.value = len(data)
        return True

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


class FakeAdvapi32:
    def __init__(self, sid="S-1-5-18", rc=0):
        self.sid = sid
        self.rc = rc
        self._buf = ctypes.create_unicode_buffer(sid)

    def GetSecurityInfo(self, handle, obj, info, owner, *rest):
        if self.rc == 0:
            owner._obj.value = 111
            rest[-1]._obj.value = 222  # sd
        return self.rc

    def ConvertSidToStringSidW(self, owner, out):
        out._obj.value = ctypes.addressof(self._buf)
        return True


class TestOwnerSid(unittest.TestCase):
    def test_trusted(self):
        self.assertTrue(pin_pipe._is_trusted_server_owner_sid("S-1-5-18"))
        self.assertTrue(pin_pipe._is_trusted_server_owner_sid("S-1-5-32-544"))
        self.assertFalse(pin_pipe._is_trusted_server_owner_sid(
            "S-1-5-21-1-2-3-1001"))
        self.assertFalse(pin_pipe._is_trusted_server_owner_sid(""))
        self.assertFalse(pin_pipe._is_trusted_server_owner_sid(None))

    def test_verify_ok_frees_both(self):
        k, a = FakeKernel32(), FakeAdvapi32()
        ok, stage, err = pin_pipe._verify_pipe_server_owner(
            k, a, FakeWintypes, 123)
        self.assertEqual((ok, stage, err), (True, "ok", 0))
        self.assertEqual(len(k.freed), 2)  # sid_str + sd

    def test_verify_rc5_not_getlasterror(self):
        k, a = FakeKernel32(), FakeAdvapi32(rc=5)
        ok, stage, err = pin_pipe._verify_pipe_server_owner(
            k, a, FakeWintypes, 123)
        self.assertEqual((ok, stage, err), (False, "srv_owner_info", 5))

    def test_verify_untrusted_owner(self):
        k, a = FakeKernel32(), FakeAdvapi32(sid="S-1-5-21-1-2-3-1001")
        ok, stage, err = pin_pipe._verify_pipe_server_owner(
            k, a, FakeWintypes, 123)
        self.assertFalse(ok)
        self.assertTrue(stage.startswith("srv_owner:S-1-5-21"))
        self.assertEqual(len(k.freed), 2)

    def test_roundtrip_never_calls_process_id_to_session(self):
        k, a = FakeKernel32(), FakeAdvapi32()
        with mock.patch.object(pin_pipe, "_load_win32",
                               return_value=(k, a, FakeWintypes)), \
                mock.patch.object(os, "name", "nt"):
            raw, stage, err = pin_pipe._pipe_roundtrip_ex(
                b"{}\n", pin_pipe.PIPE_NAME, 1.0)
        self.assertEqual(stage, "ok")
        self.assertIn(b'"ok"', raw)
        self.assertEqual(k.process_id_to_session_calls, 0)


class TestRestUnlockMapping(unittest.TestCase):
    def test_results(self):
        self.assertEqual(overlay_host.rest_unlock_result(None), "unavailable")
        self.assertEqual(overlay_host.rest_unlock_result(
            {"result": "denied"}), "denied")
        self.assertEqual(overlay_host.rest_unlock_result(
            {"result": "granted"}), "granted")

    def test_status_freshness(self):
        stale = {"resting": True, "rest_remaining_seconds": 5,
                 "monotonic_ms": 0}
        self.assertEqual(overlay_host.rest_status_value(stale, 10**9),
                         (False, 0))
        self.assertEqual(overlay_host.rest_status_value(None, 0), (False, 0))
        fresh = dict(stale, monotonic_ms=1000)
        self.assertEqual(overlay_host.rest_status_value(fresh, 1500),
                         (True, 5))


class FakeWidget:
    def __init__(self):
        self.kw = {}

    def config(self, **kw):
        self.kw.update(kw)


class TestLockScreenRestUnlock(unittest.TestCase):
    def _screen(self, result):
        s = object.__new__(overlay.LockScreen)
        s.on_rest_unlock = lambda: result
        s.rest_btn = FakeWidget()
        s.msg = FakeWidget()
        s.destroyed = False
        s.destroy = lambda: setattr(s, "destroyed", True)
        s._refresh_rest = lambda: None
        return s

    def test_unavailable_shows_msg_no_close(self):
        s = self._screen("unavailable")
        with mock.patch.object(overlay, "_write_ov_diag"):
            s._rest_unlock()
        self.assertFalse(s.destroyed)
        self.assertIn("服务未响应", s.msg.kw["text"])
        self.assertEqual(s.rest_btn.kw["text"], "休息好了，解锁继续")

    def test_denied_shows_msg_no_close(self):
        s = self._screen("denied")
        with mock.patch.object(overlay, "_write_ov_diag"):
            s._rest_unlock()
        self.assertFalse(s.destroyed)
        self.assertIn("休息尚未结束", s.msg.kw["text"])

    def test_granted_closes(self):
        s = self._screen("granted")
        s._rest_unlock()
        self.assertTrue(s.destroyed)


class TestReminderAndVersion(unittest.TestCase):
    def test_one_minute_reminder(self):
        self.assertEqual(REST_REMINDER_MINUTES, ())  # TEMP v0.9.27 paused

    def test_version(self):
        self.assertEqual(APP_VERSION, "0.9.27")


if __name__ == "__main__":
    unittest.main()
