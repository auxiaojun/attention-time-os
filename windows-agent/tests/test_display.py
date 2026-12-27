"""Unit tests for the real multi-display monitoring (2026-12-06 fix),
SafeBoot registration payload, and the overlay version/lockout UI.

Run on Linux:  python3 -m unittest discover -s tests -v
Nothing here touches a real Windows machine: the power-notification
payload is parsed from raw bytes, the display-state file is exercised
in a temp dir, and the Tkinter overlay is exercised with mocks (no
display server). The ctypes watcher thread itself cannot run on Linux;
its Windows-only wiring is covered by the real-laptop checklist in
TESTING.md (both-screens-off test, overlay-kill fail-closed test).
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from display_state import (CONSOLE_DISPLAY_STATE_GUID_BYTES,
                           DISPLAY_STATE_STALE_MS,
                           display_on_from_report, guid_string_to_bytes,
                           idle_ms_from_report,
                           load_display_report, parse_console_display_state,
                           read_display_on, write_display_state)
from version import APP_VERSION
from winapi import safeboot_entries, register_safe_boot, unregister_safe_boot


class TestGuidBytes(unittest.TestCase):
    def test_guid_string_to_bytes_matches_constant(self):
        self.assertEqual(
            guid_string_to_bytes("{6FE69556-704A-47A0-8F24-C28D936FDA47}"),
            CONSOLE_DISPLAY_STATE_GUID_BYTES)
        # In-memory GUID layout: Data1/2/3 little-endian, Data4 as-is.
        self.assertEqual(CONSOLE_DISPLAY_STATE_GUID_BYTES.hex(),
                         "5695e66f4a70a0478f24c28d936fda47")

    def test_guid_string_to_bytes_rejects_malformed(self):
        for bad in ("", "6FE69556", "{6FE69556-704A-47A0-8F24}",
                    "6FE69556-704A-47A0-8F24-C28D936FDA4Z",
                    "{6FE69556-704A-47A0-8F24-C28D936FDA47}extra"):
            with self.assertRaises(ValueError, msg=bad):
                guid_string_to_bytes(bad)


class TestParseConsoleDisplayState(unittest.TestCase):
    def _payload(self, value):
        import struct
        return struct.pack("<I", value)

    def test_off_on_dimmed(self):
        g = CONSOLE_DISPLAY_STATE_GUID_BYTES
        self.assertIs(parse_console_display_state(g, self._payload(0)), False)
        self.assertIs(parse_console_display_state(g, self._payload(1)), True)
        # Dimmed (2): screen still visible -> ON (fail closed).
        self.assertIs(parse_console_display_state(g, self._payload(2)), True)

    def test_wrong_guid_or_bad_data_returns_none(self):
        g = CONSOLE_DISPLAY_STATE_GUID_BYTES
        other = bytes([0] * 16)
        self.assertIsNone(parse_console_display_state(other, self._payload(0)))
        self.assertIsNone(parse_console_display_state(g, b""))        # too short
        self.assertIsNone(parse_console_display_state(g, self._payload(3)))  # unknown value
        self.assertIsNone(parse_console_display_state(g, self._payload(0xFFFFFFFF)))
        self.assertIsNone(parse_console_display_state(b"short", self._payload(0)))
        self.assertIsNone(parse_console_display_state(None, self._payload(0)))


class TestDisplayStateFile(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "display_state.json")

    def test_roundtrip_fresh_off_and_on(self):
        write_display_state(self.path, False, 100_000)
        self.assertFalse(read_display_on(self.path, 100_000))
        self.assertFalse(read_display_on(self.path, 100_000 + 9_999))
        write_display_state(self.path, True, 200_000)
        self.assertTrue(read_display_on(self.path, 200_000))

    def test_stale_missing_corrupt_all_count_as_on(self):
        # Missing file.
        self.assertTrue(read_display_on(self.path, 100_000))
        # Stale report (older than 10 s).
        write_display_state(self.path, False, 100_000)
        self.assertTrue(read_display_on(
            self.path, 100_000 + DISPLAY_STATE_STALE_MS + 1))
        # Monotonic reset (reboot): age goes negative -> stale -> ON.
        self.assertTrue(read_display_on(self.path, 5_000))
        # Corrupt JSON / wrong types.
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertTrue(read_display_on(self.path, 100_000))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"on": "yes", "monotonic_ms": 100000}')
        self.assertTrue(read_display_on(self.path, 100_000))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"on": false}')
        self.assertTrue(read_display_on(self.path, 100_000))  # missing monotonic_ms
        # load_display_report distinguishes malformed (None) from real.
        self.assertIsNone(load_display_report(self.path))
        write_display_state(self.path, False, 100_000)
        report = load_display_report(self.path)
        self.assertEqual(report, {"monotonic_ms": 100_000, "on": False})
        self.assertFalse(display_on_from_report(report, 100_000))
        self.assertTrue(display_on_from_report(None, 100_000))

    def test_write_is_atomic_and_replaces(self):
        write_display_state(self.path, True, 1)
        write_display_state(self.path, False, 2)
        self.assertFalse(read_display_on(self.path, 2))
        # No stray temp file left behind.
        self.assertEqual(os.listdir(self.tmp), ["display_state.json"])


class TestSafeBootEntries(unittest.TestCase):
    def test_entries_for_attention_time_os(self):
        entries = safeboot_entries("AttentionTimeOS")
        self.assertEqual(entries, [
            (r"SYSTEM\CurrentControlSet\Control\SafeBoot\Minimal\AttentionTimeOS",
             "Service"),
            (r"SYSTEM\CurrentControlSet\Control\SafeBoot\Network\AttentionTimeOS",
             "Service"),
        ])

    def test_bad_service_name_rejected(self):
        for bad in ("", "a/b", "..\\x", "a b", "a;b", None, 123):
            with self.assertRaises(ValueError, msg=repr(bad)):
                safeboot_entries(bad)

    def test_register_unregister_noop_off_windows(self):
        # Off Windows there is no registry: both report False and never raise.
        if os.name == "nt":
            self.skipTest("Windows has a real registry; see "
                          "test_register_unregister_windows below")
        self.assertFalse(register_safe_boot("AttentionTimeOS"))
        self.assertFalse(unregister_safe_boot("AttentionTimeOS"))

    @unittest.skipUnless(os.name == "nt", "needs the Windows registry")
    def test_register_unregister_windows(self):
        # On Windows (CI runner, admin) register really writes the HKLM
        # SafeBoot keys and returns True — asserting False here is what
        # broke the CI build. Use a test-only service name so the real
        # service's keys are never touched, and clean up in finally.
        import winreg
        name = "AttentionTimeOS-Test"
        try:
            self.assertTrue(register_safe_boot(name))
            for key_path, _ in safeboot_entries(name):
                key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path)
                try:
                    value, _ = winreg.QueryValueEx(key, "")
                    self.assertEqual(value, "Service")
                finally:
                    winreg.CloseKey(key)
            self.assertTrue(unregister_safe_boot(name))
            for key_path, _ in safeboot_entries(name):
                with self.assertRaises(FileNotFoundError):
                    winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path)
        finally:
            unregister_safe_boot(name)


class TestOverlayVersionAndLockout(unittest.TestCase):
    """Overlay rendering with Tkinter mocked (no display server needed):
    the countdown shows the version, the lock screen shows the version
    and enforces the lockout UI (button disabled + countdown message)."""

    def _mock_tk(self):
        """Patch overlay.tk with MagicMocks; return (module, tk_mock)."""
        import overlay
        tk_mock = mock.MagicMock()
        # winfo_screenwidth/height must return ints (geometry math).
        tk_mock.Tk.return_value.winfo_screenwidth.return_value = 1920
        tk_mock.Tk.return_value.winfo_screenheight.return_value = 1080
        return overlay, tk_mock

    def test_countdown_shows_version(self):
        overlay, tk_mock = self._mock_tk()
        with mock.patch.object(overlay, "tk", tk_mock):
            ov = overlay.CountdownOverlay(lambda: None, lambda: None)
        # Labels are constructed as Label(root, text=..., ...): collect
        # the kwargs text values.
        texts = []
        for call in tk_mock.Label.call_args_list:
            kwargs = call.kwargs
            if "text" in kwargs:
                texts.append(kwargs["text"])
        self.assertIn(f"v{APP_VERSION}", texts)
        self.assertEqual(APP_VERSION, "0.9.32")
        self.assertIsNotNone(ov.version_label)

    def test_countdown_on_every_monitor(self):
        # Per-user display arrangement put the countdown on the dark
        # laptop panel in Charlie's account (2026-12-23): with two
        # monitors there must be a window on each.
        overlay, tk_mock = self._mock_tk()
        tk_mock.Toplevel.return_value.winfo_reqwidth.return_value = 300
        tk_mock.Toplevel.return_value.winfo_reqheight.return_value = 120
        infos = [
            {"monitor": (0, 0, 1920, 1080), "work": (0, 0, 1920, 1040),
             "primary": True},
            {"monitor": (1920, 0, 2560, 1440),
             "work": (1920, 0, 2560, 1400), "primary": False},
        ]
        with mock.patch.object(overlay, "tk", tk_mock), \
                mock.patch.object(overlay, "list_monitor_infos_detail",
                                  return_value=(infos, "")):
            ov = overlay.CountdownOverlay(lambda: None, lambda: None)
        self.assertEqual(tk_mock.Toplevel.call_count, 2)
        self.assertEqual(len(ov._labels), 2)
        geoms = [c.args[0] for c in
                 tk_mock.Toplevel.return_value.geometry.call_args_list]
        # v0.9.31: position only (+x+y, no WxH), right-middle of rcWork
        self.assertIn("+1604+460", geoms)   # monitor 1 work area
        self.assertIn("+4164+640", geoms)   # monitor 2 work area
        self.assertTrue(all("x" not in g[1:] for g in geoms))

    def test_lock_screen_shows_version_and_lockout_ui(self):
        overlay, tk_mock = self._mock_tk()
        # Entry.get() returns "" (no PIN typed); msg.cget returns "".
        entry_mock = tk_mock.Entry.return_value
        entry_mock.get.return_value = ""
        msg_mock = tk_mock.Label.return_value
        msg_mock.cget.return_value = ""
        with mock.patch.object(overlay, "tk", tk_mock):
            # Not locked out: submit with empty PIN calls on_pin, shows error.
            calls = []
            lock = overlay.LockScreen(lambda pin: calls.append(pin) or False,
                                      lockout_status=lambda: (False, 0))
            lock._submit()
            self.assertEqual(calls, [""])
            # Now locked out: submit must NOT call on_pin, button disabled.
            calls.clear()
            lock2 = overlay.LockScreen(lambda pin: calls.append(pin) or True,
                                       lockout_status=lambda: (True, 299))
            lock2._submit()
            self.assertEqual(calls, [])
            # The lockout message is set via msg.config(text=...), not via
            # a Label constructor kwarg; the version is a constructor kwarg.
            config_texts = [c.kwargs.get("text", "")
                            for c in msg_mock.config.call_args_list]
            self.assertTrue(any("输错太多次" in t for t in config_texts))
            texts = [c.kwargs.get("text", "")
                     for c in tk_mock.Label.call_args_list]
            self.assertTrue(any("v0.9.32" in t for t in texts))

    def test_format_lockout_message(self):
        from overlay import format_lockout_message
        self.assertEqual(format_lockout_message(300), "输错太多次，请 5 分钟后再试。")
        self.assertEqual(format_lockout_message(61), "输错太多次，请 2 分钟后再试。")
        self.assertEqual(format_lockout_message(60), "输错太多次，请 1 分钟后再试。")
        self.assertEqual(format_lockout_message(59), "输错太多次，请 59 秒后再试。")
        self.assertEqual(format_lockout_message(0), "输错太多次，请 0 秒后再试。")

    def test_watcher_on_setting_writes_off_and_on(self):
        import struct
        import tempfile
        import overlay
        tmp = tempfile.mkdtemp()
        watcher = overlay.DisplayPowerWatcher(
            os.path.join(tmp, "display_state.json"))
        g = CONSOLE_DISPLAY_STATE_GUID_BYTES
        # "off" notification -> fresh report says off.
        watcher._on_setting(g, struct.pack("<I", 0))
        report = load_display_report(watcher.report_path)
        self.assertIsNotNone(report)
        self.assertIs(report["on"], False)
        self.assertFalse(display_on_from_report(report, report["monotonic_ms"]))
        # "on" notification -> fresh report says on.
        watcher._on_setting(g, struct.pack("<I", 1))
        report = load_display_report(watcher.report_path)
        self.assertIs(report["on"], True)
        self.assertTrue(display_on_from_report(report, report["monotonic_ms"]))
        # Unknown GUID / malformed payload -> no write at all.
        before = load_display_report(watcher.report_path)
        watcher._on_setting(bytes([0] * 16), struct.pack("<I", 0))
        self.assertEqual(load_display_report(watcher.report_path), before)


class TestIdleReport(unittest.TestCase):
    """v0.9.22: the overlay reports user-session idle in the display
    report; the SYSTEM service cannot measure console idle itself."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "display_state.json")

    def test_idle_roundtrip_and_age_added(self):
        write_display_state(self.path, True, 100_000, idle_ms=5_000)
        report = load_display_report(self.path)
        self.assertEqual(report["idle_ms"], 5_000)
        # Fresh: idle at write time + age since the report.
        self.assertEqual(idle_ms_from_report(report, 103_000), 8_000)

    def test_stale_or_missing_idle_is_unknown(self):
        write_display_state(self.path, False, 100_000, idle_ms=5_000)
        report = load_display_report(self.path)
        stale = 100_000 + DISPLAY_STATE_STALE_MS + 1
        self.assertIsNone(idle_ms_from_report(report, stale))
        self.assertIsNone(idle_ms_from_report(report, 99_000))  # age < 0
        self.assertIsNone(idle_ms_from_report(None, 100_000))
        # Old-format report without idle_ms still loads; idle unknown.
        write_display_state(self.path, True, 100_000)
        report = load_display_report(self.path)
        self.assertNotIn("idle_ms", report)
        self.assertIsNone(idle_ms_from_report(report, 100_000))

    def test_malformed_idle_dropped_not_fatal(self):
        import json
        with open(self.path, "w") as f:
            json.dump({"on": False, "monotonic_ms": 100_000,
                       "idle_ms": "soon"}, f)
        report = load_display_report(self.path)
        self.assertIsNotNone(report)
        self.assertIs(report["on"], False)
        self.assertNotIn("idle_ms", report)


class TestParseSessionInfoEx(unittest.TestCase):
    """WTSINFOEXW layout regression (live diagnostics 2026-12-23).

    Level1 starts at +8 (8-byte-aligned union), so SessionFlags is
    at +16. Reading +12 gets SessionState — 0 (WTSActive) at
    Charlie's unlocked desktop — which the agent took for
    "locked" and never counted. Live diag that proved it:
    console_session_id=8, value@+8=8, value@+12=0."""

    def _buf(self, session_id, state, flags):
        import struct
        return struct.pack("<II Iii", 1, 0, session_id, state, flags) \
            + b"\x00" * 64

    def test_offsets(self):
        from winapi import parse_session_info_ex
        # Charlie at his unlocked desktop: Active, flags=unlock(1).
        self.assertEqual(parse_session_info_ex(self._buf(8, 0, 1)),
                         (8, 0, 1))
        # Locked: flags=lock(0) must not be confused with state.
        self.assertEqual(parse_session_info_ex(self._buf(8, 0, 0)),
                         (8, 0, 0))
        self.assertIsNone(parse_session_info_ex(b"\x01\x00\x00"))


class TestOverlayTaskSettings(unittest.TestCase):
    """Scheduled-task defaults regression (2026-12-23): without
    explicit settings the overlay task used IgnoreNew (only the
    first logged-on user got a countdown — Charlie got none after
    a reboot), refused to start on battery, and died after 72h."""

    def test_setup_gui_task_settings(self):
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "setup_gui.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("-MultipleInstances Parallel", src)
        self.assertEqual(src.count("-AllowStartIfOnBatteries"), 3)
        self.assertEqual(src.count("-DontStopIfGoingOnBatteries"), 3)
        self.assertEqual(
            src.count("-ExecutionTimeLimit (New-TimeSpan -Seconds 0)"), 3)
        self.assertEqual(src.count("-Settings $S"), 3)

    def test_install_ps1_task_settings(self):
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "install.ps1"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("-MultipleInstances Parallel", src)
        self.assertEqual(src.count("-AllowStartIfOnBatteries"), 2)
        self.assertIn("-Settings $OverlaySettings", src)


class TestWatcherForegroundGate(unittest.TestCase):
    """Parallel overlays (v0.9.22): only the foreground session's
    watcher may write the shared display report."""

    def test_background_session_does_not_write(self):
        import tempfile
        import overlay
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "display_state.json")
        watcher = overlay.DisplayPowerWatcher(path)
        with mock.patch.object(watcher, "_is_foreground_session",
                               return_value=False):
            watcher._write_report()
        self.assertFalse(os.path.exists(path))
        with mock.patch.object(watcher, "_is_foreground_session",
                               return_value=True):
            watcher._write_report()
        self.assertTrue(os.path.exists(path))


class TestAwakeHold(unittest.TestCase):
    """熄屏听 must not sleep the machine (2026-12-23): SC_MONITORPOWER
    off dropped the laptop into Modern Standby (power LED blinking,
    music stopped). The watcher holds ES_SYSTEM_REQUIRED from a
    dedicated thread, set before displays off, cleared on wake."""

    def test_hold_set_and_clear(self):
        import tempfile
        import time as _time
        import overlay
        watcher = overlay.DisplayPowerWatcher(
            os.path.join(tempfile.mkdtemp(), "display_state.json"))
        calls = []
        watcher._set_execution_state = calls.append
        watcher.hold_awake(True)
        for _ in range(50):
            if calls:
                break
            _time.sleep(0.1)
        self.assertEqual(calls, [True])
        watcher.hold_awake(False)
        for _ in range(50):
            if len(calls) >= 2:
                break
            _time.sleep(0.1)
        self.assertEqual(calls, [True, False])
        watcher.stop()

    def test_display_on_releases_hold(self):
        import struct
        import tempfile
        import overlay
        watcher = overlay.DisplayPowerWatcher(
            os.path.join(tempfile.mkdtemp(), "display_state.json"))
        watcher._on = False
        watcher._hold_requested.set()
        watcher._on_setting(CONSOLE_DISPLAY_STATE_GUID_BYTES,
                            struct.pack("<I", 1))
        self.assertFalse(watcher._hold_requested.is_set())


class TestManualOff(unittest.TestCase):
    """Black-cover 熄屏听 (v0.9.22): manual off report must not be
    flipped back by OS display notifications while cover is up."""

    def test_manual_off_ignores_os_notifications(self):
        import struct
        import tempfile
        import overlay
        path = os.path.join(tempfile.mkdtemp(), "display_state.json")
        watcher = overlay.DisplayPowerWatcher(path)
        watcher.set_manual_off(True)
        report = load_display_report(path)
        self.assertIs(report["on"], False)
        # OS says display on (e.g. timeout wake) — still off.
        watcher._on_setting(CONSOLE_DISPLAY_STATE_GUID_BYTES,
                            struct.pack("<I", 1))
        self.assertIs(watcher._on, False)
        watcher.set_manual_off(False)
        report = load_display_report(path)
        self.assertIs(report["on"], True)


class TestSessionZeroGuards(unittest.TestCase):
    """v0.2.4 regression guard: the agent is a SYSTEM service in
    session 0. v0.2.4 asked session 0 who was logged on
    (getpass.getuser() -> "SYSTEM"), whether the workstation was
    locked (OpenInputDesktop), locked it with LockWorkStation, and
    measured idle with GetLastInputInfo — all session-0 answers, so
    Charlie was never recognised and the countdown never moved.
    These must stay WTS / overlay-report based."""

    def _winapi_src(self):
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "winapi.py"), encoding="utf-8") as f:
            return f.read()

    def test_active_username_uses_wts_not_getpass(self):
        src = self._winapi_src()
        self.assertIn("WTSQuerySessionInformationW", src)
        self.assertIn("WTSGetActiveConsoleSessionId", src)
        self.assertNotIn("getpass.getuser", src)

    def test_lock_uses_wts_disconnect_not_lockworkstation(self):
        src = self._winapi_src()
        self.assertIn("WTSDisconnectSession", src)
        self.assertNotIn("user32.LockWorkStation", src)
        self.assertNotIn("user32.OpenInputDesktop", src)

    def test_idle_comes_from_overlay_report(self):
        src = self._winapi_src()
        self.assertIn("idle_ms_from_report", src)
        self.assertNotIn("user32.GetLastInputInfo", src)

    def test_watcher_refreshes_report_periodically(self):
        # Writing only on change let the report go stale 10 s after
        # the screens turned off, resuming metering mid-熄屏听.
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "overlay.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("_refresh_loop", src)
        self.assertIn("REFRESH_SECONDS", src)


if __name__ == "__main__":
    unittest.main()
