"""Unit tests for the v0.2.2 production IPC: service status file,
lock marker, named-pipe PIN channel, and the overlay_host poll loop.

Run on Linux:  python3 -m unittest discover -s tests -v
The named-pipe TRANSPORT is Windows-only (ctypes + Win32 APIs) and is
tested here only for its safe no-ops off Windows; the pure protocol
(build/parse/decide/handle) is platform-independent and fully tested.
No test touches a real Windows machine, the network, or the wall clock
for billing.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pin_pipe import (PIPE_NAME, build_lockout_request, build_pin_reply,
                      build_pin_request, decide_pin_reply,
                      handle_pin_request, parse_pin_reply,
                      parse_pin_request, query_lockout_status_via_pipe,
                      verify_pin_via_pipe)
from service_status import (STATUS_KEYS, default_lock_path,
                            default_status_path, load_lock_marker,
                            load_lock_ui_heartbeat, load_service_status,
                            lock_is_active, lock_ui_is_fresh,
                            status_is_fresh, write_lock_marker,
                            write_lock_ui_heartbeat, write_service_status)


def _status_kwargs(**over):
    kw = {"remaining_seconds": 1800, "paused": False, "locked": False,
          "date": "2026-12-06", "agent_version": "0.9.17",
          "now_mono_ms": 100_000}
    kw.update(over)
    return kw


class TestServiceStatusFile(unittest.TestCase):
    def test_roundtrip_and_exact_key_set(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "status.json")
        write_service_status(path, **_status_kwargs())
        st = load_service_status(path)
        self.assertIsNotNone(st)
        self.assertEqual(set(st.keys()), set(STATUS_KEYS))
        self.assertEqual(st["remaining_seconds"], 1800)
        self.assertIs(st["paused"], False)
        self.assertIs(st["locked"], False)
        self.assertEqual(st["date"], "2026-12-06")
        self.assertEqual(st["agent_version"], "0.9.17")
        self.assertEqual(st["monotonic_ms"], 100_000)

    def test_no_sensitive_keys_ever_written(self):
        """The payload must contain ONLY the documented display keys —
        a regression here would leak tokens / PIN material / usernames
        into a Users-readable file."""
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "status.json")
        write_service_status(path, **_status_kwargs())
        with open(path, "rb") as f:
            raw = json.loads(f.read())
        forbidden = {"token", "device_token", "pin", "pin_salt_hex",
                     "pin_hash_hex", "username", "charlie_username",
                     "parent_usernames", "password"}
        self.assertFalse(forbidden & set(raw.keys()))
        self.assertEqual(set(raw.keys()), set(STATUS_KEYS))

    def test_freshness_window(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "status.json")
        write_service_status(path, **_status_kwargs(now_mono_ms=100_000))
        st = load_service_status(path)
        self.assertTrue(status_is_fresh(st, 100_000))   # just written
        self.assertTrue(status_is_fresh(st, 109_999))   # inside 10 s
        self.assertTrue(status_is_fresh(st, 110_000))   # exactly 10 s
        self.assertFalse(status_is_fresh(st, 110_001))  # stale
        self.assertFalse(status_is_fresh(st, 99_999))   # monotonic reset
        self.assertFalse(status_is_fresh(None, 100_000))

    def test_missing_corrupt_wrong_keys_rejected(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "status.json")
        self.assertIsNone(load_service_status(path))  # missing
        with open(path, "w") as f:
            f.write("{not json")
        self.assertIsNone(load_service_status(path))  # corrupt
        with open(path, "w") as f:
            json.dump({"remaining_seconds": 5}, f)
        self.assertIsNone(load_service_status(path))  # missing keys
        good = _status_kwargs()
        good["extra"] = "smuggled"
        with open(path, "w") as f:
            json.dump(good, f)
        self.assertIsNone(load_service_status(path))  # extra key
        bad = _status_kwargs(remaining_seconds=-1)
        with open(path, "w") as f:
            json.dump(bad, f)
        self.assertIsNone(load_service_status(path))  # negative remaining
        bad = _status_kwargs(paused="yes")
        with open(path, "w") as f:
            json.dump(bad, f)
        self.assertIsNone(load_service_status(path))  # paused not bool

    def test_write_is_atomic_and_replaces(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "status.json")
        write_service_status(path, **_status_kwargs(remaining_seconds=1800))
        write_service_status(path, **_status_kwargs(remaining_seconds=900,
                                                    paused=True))
        st = load_service_status(path)
        self.assertEqual(st["remaining_seconds"], 900)
        self.assertIs(st["paused"], True)
        self.assertFalse(os.path.exists(path + ".tmp"))


class TestLockMarker(unittest.TestCase):
    def test_roundtrip_and_freshness(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "lock.json")
        write_lock_marker(path, locked=True, now_mono_ms=50_000)
        m = load_lock_marker(path)
        self.assertEqual(m, {"locked": True, "monotonic_ms": 50_000})
        self.assertTrue(lock_is_active(m, 50_000))
        self.assertTrue(lock_is_active(m, 60_000))
        self.assertFalse(lock_is_active(m, 60_001))  # stale -> UI stands down
        write_lock_marker(path, locked=False, now_mono_ms=50_000)
        self.assertFalse(lock_is_active(load_lock_marker(path), 50_000))

    def test_malformed_marker_rejected(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "lock.json")
        self.assertIsNone(load_lock_marker(path))
        with open(path, "w") as f:
            json.dump({"locked": True, "monotonic_ms": 1, "x": 2}, f)
        self.assertIsNone(load_lock_marker(path))
        with open(path, "w") as f:
            json.dump({"locked": "yes", "monotonic_ms": 1}, f)
        self.assertIsNone(load_lock_marker(path))
        self.assertFalse(lock_is_active(None, 1_000))


class TestPinPipeProtocol(unittest.TestCase):
    def test_request_roundtrip(self):
        raw = build_pin_request("1234")
        self.assertEqual(parse_pin_request(raw),
                         {"action": "verify", "pin": "1234"})
        raw = build_lockout_request()
        self.assertEqual(parse_pin_request(raw), {"action": "lockout_status"})

    def test_malformed_requests_rejected(self):
        for bad in (b"not json", b'{"action": "verify"}',
                    b'{"action": "verify", "pin": "123"}',   # too short
                    b'{"action": "verify", "pin": "123456789"}',  # too long
                    b'{"action": "verify", "pin": "12ab"}',  # non-digit
                    b'{"action": "verify", "pin": 1234}',    # not a string
                    b'{"action": "explode", "pin": "1234"}',
                    b'{"action": "verify", "pin": "1234", "x": 1}',
                    b"x" * 2000):
            self.assertIsNone(parse_pin_request(bad), bad)

    def test_reply_roundtrip(self):
        for result in ("granted", "denied", "locked_out", "lockout_status"):
            raw = build_pin_reply(result, 300, result == "locked_out")
            parsed = parse_pin_reply(raw)
            self.assertEqual(parsed["result"], result)
        self.assertIsNone(parse_pin_reply(b'{"result": "nope", '
                                          b'"lockout_seconds": 0, '
                                          b'"locked": false}'))
        self.assertIsNone(parse_pin_reply(b"garbage"))

    def test_decide_mapping(self):
        self.assertEqual(decide_pin_reply(True, False, 0)["result"], "granted")
        self.assertEqual(decide_pin_reply(False, False, 0)["result"], "denied")
        r = decide_pin_reply(False, True, 299)
        self.assertEqual((r["result"], r["lockout_seconds"], r["locked"]),
                         ("locked_out", 299, True))


class TestPinPipeHandle(unittest.TestCase):
    """handle_pin_request with fake verify/lockout fns (the Agent's
    try_parent_pin + pin_lockout_status in production)."""

    def _handler(self, verify_results, lockout_states):
        """verify_results: list of bools popped per verify call.
        lockout_states: list of (locked, seconds) popped per status call.
        Returns (reply_dict, calls) where calls records what ran."""
        calls = {"verify": 0, "status": 0}

        def verify(pin):
            calls["verify"] += 1
            return verify_results.pop(0)

        def status():
            calls["status"] += 1
            return lockout_states.pop(0)

        return verify, status, calls

    def test_correct_pin_granted(self):
        verify, status, calls = self._handler([True], [(False, 0)])
        reply = parse_pin_reply(handle_pin_request(
            build_pin_request("1234"), verify, status))
        self.assertEqual(reply["result"], "granted")
        self.assertEqual(calls["verify"], 1)

    def test_wrong_pin_denied_and_counted(self):
        verify, status, calls = self._handler([False], [(False, 0), (False, 0)])
        reply = parse_pin_reply(handle_pin_request(
            build_pin_request("9999"), verify, status))
        self.assertEqual(reply["result"], "denied")
        self.assertEqual(calls["verify"], 1)

    def test_fifth_wrong_pin_reports_locked_out(self):
        # verify fails, and the post-verify status check now says locked.
        verify, status, calls = self._handler([False], [(False, 0), (True, 300)])
        reply = parse_pin_reply(handle_pin_request(
            build_pin_request("9999"), verify, status))
        self.assertEqual(reply["result"], "locked_out")
        self.assertEqual(reply["lockout_seconds"], 300)

    def test_attempt_during_lockout_never_calls_verify(self):
        """The lockout guarantee: while locked out the attempt is not
        counted and the timer is not extended. verify_fn must not run."""
        verify, status, calls = self._handler([True], [(True, 240)])
        reply = parse_pin_reply(handle_pin_request(
            build_pin_request("1234"), verify, status))
        self.assertEqual(reply["result"], "locked_out")
        self.assertEqual(reply["lockout_seconds"], 240)
        self.assertEqual(calls["verify"], 0)  # never consulted

    def test_malformed_request_never_calls_verify(self):
        verify, status, calls = self._handler([True], [(False, 0)])
        reply = parse_pin_reply(handle_pin_request(b"garbage", verify, status))
        self.assertEqual(reply["result"], "denied")
        self.assertEqual(calls["verify"], 0)
        self.assertEqual(calls["status"], 0)

    def test_lockout_status_action(self):
        verify, status, calls = self._handler([], [(True, 123)])
        reply = parse_pin_reply(handle_pin_request(
            build_lockout_request(), verify, status))
        self.assertEqual(reply["result"], "lockout_status")
        self.assertTrue(reply["locked"])
        self.assertEqual(reply["lockout_seconds"], 123)
        self.assertEqual(calls["verify"], 0)


class TestPinPipeClientOffWindows(unittest.TestCase):
    def test_client_returns_none_off_windows(self):
        # No service/pipe on Linux: the client must fail soft, never raise.
        self.assertIsNone(verify_pin_via_pipe("1234", timeout_s=0.5))
        self.assertIsNone(query_lockout_status_via_pipe(timeout_s=0.5))

    def test_malformed_pin_rejected_locally_without_pipe(self):
        # A 3-digit PIN is denied locally — no round trip, no attempt.
        reply = verify_pin_via_pipe("123")
        self.assertEqual(reply, {"result": "denied", "lockout_seconds": 0,
                                 "locked": False})

    def test_pipe_name_constant(self):
        self.assertEqual(PIPE_NAME, r"\\.\pipe\AttentionTimeOS")


class TestAgentWritesStatusAndLock(unittest.TestCase):
    """The service publishes status.json + lock.json every tick."""

    def _make_agent(self, tmp):
        import hashlib
        from agent import Agent
        from core import hash_pin
        from state import StateStore
        from winapi import FakeWinApi
        salt = bytes(range(16))
        config = {"worker_url": "https://example.workers.dev",
                  "device_id": "win-1", "device_token": "t",
                  "charlie_username": "charlie",
                  "parent_admin_username": "xiaoj",
                  "pin_salt_hex": salt.hex(),
                  "pin_hash_hex": hash_pin("1111", salt)}
        api = FakeWinApi(display_on=True, username="charlie", monotonic_ms=0)
        store = StateStore(os.path.join(tmp, "state.bin"))
        return Agent(config, api, None, store,
                     os.path.join(tmp, "config.json"),
                     status_path=os.path.join(tmp, "status.json"),
                     lock_path=os.path.join(tmp, "lock.json"))

    def test_tick_writes_fresh_status_with_no_sensitive_keys(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.consumed_seconds = 60
        agent.tick()
        st = load_service_status(os.path.join(tmp, "status.json"))
        self.assertIsNotNone(st)
        self.assertEqual(st["remaining_seconds"], agent.state.remaining)
        self.assertEqual(st["date"], agent.state.date)
        self.assertEqual(st["agent_version"], "0.9.17")
        self.assertIs(st["paused"], False)
        self.assertIs(st["locked"], False)
        self.assertTrue(status_is_fresh(st, agent.api.monotonic_ms()))
        self.assertEqual(set(st.keys()), set(STATUS_KEYS))

    def test_do_lock_writes_lock_marker_immediately(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.consumed_seconds = agent.state.base_seconds  # 0 left
        agent.tick()  # locks (remaining 0) and writes both files
        self.assertTrue(agent.locked)
        marker = load_lock_marker(os.path.join(tmp, "lock.json"))
        self.assertIsNotNone(marker)
        self.assertTrue(lock_is_active(marker, agent.api.monotonic_ms()))
        st = load_service_status(os.path.join(tmp, "status.json"))
        self.assertTrue(st["locked"])

    def test_parent_mode_clears_lock_marker(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.consumed_seconds = agent.state.base_seconds
        agent.tick()
        self.assertTrue(agent.locked)
        self.assertTrue(agent.try_parent_pin("1111"))  # correct PIN
        self.assertFalse(agent.locked)
        marker = load_lock_marker(os.path.join(tmp, "lock.json"))
        self.assertFalse(lock_is_active(marker, agent.api.monotonic_ms()))
        st = load_service_status(os.path.join(tmp, "status.json"))
        self.assertFalse(st["locked"])

    def test_paused_tick_writes_paused_status(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.paused = True
        agent.tick()
        st = load_service_status(os.path.join(tmp, "status.json"))
        self.assertTrue(st["paused"])


class TestOverlayHostPoll(unittest.TestCase):
    """poll_once: status.json -> countdown, lock.json -> lock screen."""

    def _mock_overlay(self):
        overlay = mock.MagicMock()
        overlay.lock_shown = False
        return overlay

    def _paths(self, tmp, **status_over):
        status_path = os.path.join(tmp, "status.json")
        lock_path = os.path.join(tmp, "lock.json")
        write_service_status(status_path, **_status_kwargs(**status_over))
        write_lock_marker(lock_path, locked=False, now_mono_ms=100_000)
        return status_path, lock_path

    def test_fresh_status_updates_countdown(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        status_path, lock_path = self._paths(tmp, remaining_seconds=1500)
        ov = self._mock_overlay()
        overlay_host.poll_once(ov, status_path=status_path, lock_path=lock_path,
                               now_mono_ms=100_000)
        ov.set_remaining.assert_called_once_with(1500, False, False)
        ov.set_unknown.assert_not_called()
        ov.show_lock.assert_not_called()

    def test_paused_status_shows_paused(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        status_path, lock_path = self._paths(tmp, paused=True,
                                            remaining_seconds=1500)
        ov = self._mock_overlay()
        overlay_host.poll_once(ov, status_path=status_path, lock_path=lock_path,
                               now_mono_ms=100_000)
        ov.set_remaining.assert_called_once_with(1500, True, False)

    def test_stale_status_shows_placeholder_never_old_number(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        status_path, lock_path = self._paths(tmp, remaining_seconds=1500)
        ov = self._mock_overlay()
        # 11 s later: the report is stale — placeholder, not "25:00".
        overlay_host.poll_once(ov, status_path=status_path, lock_path=lock_path,
                               now_mono_ms=111_000)
        ov.set_unknown.assert_called_once_with()
        ov.set_remaining.assert_not_called()

    def test_missing_status_shows_placeholder(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        ov = self._mock_overlay()
        overlay_host.poll_once(ov, status_path=os.path.join(tmp, "no.json"),
                               lock_path=os.path.join(tmp, "no2.json"),
                               now_mono_ms=100_000)
        ov.set_unknown.assert_called_once_with()

    def test_locked_marker_shows_lock_screen(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        status_path, lock_path = self._paths(tmp)
        write_lock_marker(lock_path, locked=True, now_mono_ms=100_000)
        ov = self._mock_overlay()
        overlay_host.poll_once(ov, status_path=status_path, lock_path=lock_path,
                               now_mono_ms=100_000)
        ov.show_lock.assert_called_once()
        args, kwargs = ov.show_lock.call_args
        self.assertTrue(callable(args[0]))          # PIN attempt fn
        self.assertTrue(callable(kwargs["lockout_status"]))

    def test_lock_cleared_dismisses_lock_screen(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        status_path, lock_path = self._paths(tmp)
        ov = self._mock_overlay()
        ov.lock_shown = True
        overlay_host.poll_once(ov, status_path=status_path, lock_path=lock_path,
                               now_mono_ms=100_000)
        ov.dismiss_lock.assert_called_once_with()
        ov.show_lock.assert_not_called()

    def test_stale_lock_marker_does_not_show_lock(self):
        import overlay_host
        tmp = tempfile.mkdtemp()
        status_path, lock_path = self._paths(tmp)
        write_lock_marker(lock_path, locked=True, now_mono_ms=100_000)
        ov = self._mock_overlay()
        overlay_host.poll_once(ov, status_path=status_path, lock_path=lock_path,
                               now_mono_ms=111_000)  # stale marker
        ov.show_lock.assert_not_called()

    def test_pin_attempt_mapping(self):
        import overlay_host
        granted = overlay_host.pin_attempt_via_pipe(
            "1234", verify_fn=lambda pin: {"result": "granted",
                                           "lockout_seconds": 0,
                                           "locked": False})
        self.assertEqual(granted, "granted")
        denied = overlay_host.pin_attempt_via_pipe(
            "1234", verify_fn=lambda pin: {"result": "denied",
                                           "lockout_seconds": 0,
                                           "locked": False})
        self.assertIs(denied, False)
        locked = overlay_host.pin_attempt_via_pipe(
            "1234", verify_fn=lambda pin: {"result": "locked_out",
                                           "lockout_seconds": 300,
                                           "locked": True})
        self.assertEqual(locked, "locked_out")
        down = overlay_host.pin_attempt_via_pipe("1234", verify_fn=lambda pin: None)
        self.assertEqual(down, "unavailable")
        # A lockout-status query that fails reports "not locked out".
        self.assertEqual(
            overlay_host.lockout_status_via_pipe(query_fn=lambda: None),
            (False, 0))
        self.assertEqual(
            overlay_host.lockout_status_via_pipe(query_fn=lambda: (True, 42)),
            (True, 42))


class TestLockScreenPipeResults(unittest.TestCase):
    """LockScreen._submit with the pipe result strings (mocked Tk)."""

    def _mock_tk(self):
        import overlay
        tk_mock = mock.MagicMock()
        tk_mock.Tk.return_value.winfo_screenwidth.return_value = 1920
        tk_mock.Tk.return_value.winfo_screenheight.return_value = 1080
        return overlay, tk_mock

    def _make_lock(self, overlay, tk_mock, on_pin):
        entry_mock = tk_mock.Entry.return_value
        entry_mock.get.return_value = "1234"
        msg_mock = tk_mock.Label.return_value
        msg_mock.cget.return_value = ""
        with mock.patch.object(overlay, "tk", tk_mock):
            lock = overlay.LockScreen(on_pin, lockout_status=lambda: (False, 0))
        return lock, msg_mock

    def test_unavailable_shows_service_message_not_wrong_pin(self):
        overlay, tk_mock = self._mock_tk()
        lock, msg_mock = self._make_lock(
            overlay, tk_mock, lambda pin: "unavailable")
        lock._submit()
        self.assertFalse(lock.closed)
        texts = [c.kwargs.get("text", "")
                 for c in msg_mock.config.call_args_list]
        self.assertTrue(any("服务未响应" in t for t in texts))

    def test_granted_string_closes_screen(self):
        overlay, tk_mock = self._mock_tk()
        lock, _ = self._make_lock(overlay, tk_mock, lambda pin: "granted")
        lock._submit()
        self.assertTrue(lock.closed)

    def test_locked_out_string_refreshes_lockout_ui(self):
        overlay, tk_mock = self._mock_tk()
        lock, msg_mock = self._make_lock(
            overlay, tk_mock, lambda pin: "locked_out")
        # lockout_status now reports locked out after the attempt.
        lock.lockout_status = lambda: (True, 300)
        lock._submit()
        self.assertFalse(lock.closed)
        texts = [c.kwargs.get("text", "")
                 for c in msg_mock.config.call_args_list]
        self.assertTrue(any("输错太多次" in t for t in texts))

    def test_destroy_is_idempotent_and_fires_on_close(self):
        overlay, tk_mock = self._mock_tk()
        closed = []
        with mock.patch.object(overlay, "tk", tk_mock):
            lock = overlay.LockScreen(lambda pin: True, on_close=lambda: closed.append(1))
        lock.destroy()
        lock.destroy()
        self.assertTrue(lock.closed)
        self.assertEqual(closed, [1])


class TestOverlayUnknownAndLockTracking(unittest.TestCase):
    """CountdownOverlay.set_unknown + lock show/dismiss tracking."""

    def _mock_tk(self):
        import overlay
        tk_mock = mock.MagicMock()
        tk_mock.Tk.return_value.winfo_screenwidth.return_value = 1920
        tk_mock.Tk.return_value.winfo_screenheight.return_value = 1080
        return overlay, tk_mock

    def test_unknown_renders_placeholder(self):
        overlay, tk_mock = self._mock_tk()
        with mock.patch.object(overlay, "tk", tk_mock):
            ov = overlay.CountdownOverlay(lambda: None, lambda: None)
        self.assertTrue(ov._unknown)
        ov.set_unknown()  # idempotent, no extra render needed
        ov.set_remaining(1500, False)
        self.assertFalse(ov._unknown)
        ov.set_unknown()
        self.assertTrue(ov._unknown)

    def test_show_lock_twice_is_one_screen(self):
        overlay, tk_mock = self._mock_tk()
        with mock.patch.object(overlay, "tk", tk_mock):
            ov = overlay.CountdownOverlay(lambda: None, lambda: None)
            with mock.patch("threading.Thread") as thread_mock:
                ov.show_lock(lambda pin: False)
                first = ov._lock
                self.assertTrue(ov.lock_shown)
                ov.show_lock(lambda pin: False)  # no-op while shown
                self.assertIs(ov._lock, first)
                self.assertEqual(thread_mock.call_count, 1)
                ov.dismiss_lock()
                # dismiss schedules destroy on the lock window's loop.
                ov._lock.root.after.assert_called()


class TestLockUiHeartbeat(unittest.TestCase):
    """lock_ui.json: the overlay's "LockScreen is up" signal."""

    def test_roundtrip_and_freshness(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "lock_ui.json")
        write_lock_ui_heartbeat(path, shown=True, now_mono_ms=10_000)
        hb = load_lock_ui_heartbeat(path)
        self.assertEqual(hb, {"shown": True, "monotonic_ms": 10_000})
        self.assertTrue(lock_ui_is_fresh(hb, 10_000))
        self.assertTrue(lock_ui_is_fresh(hb, 13_000))   # exactly 3 s
        self.assertFalse(lock_ui_is_fresh(hb, 13_001))  # stale
        self.assertFalse(lock_ui_is_fresh(hb, 9_999))   # monotonic reset
        write_lock_ui_heartbeat(path, shown=False, now_mono_ms=10_000)
        self.assertFalse(lock_ui_is_fresh(
            load_lock_ui_heartbeat(path), 10_000))
        self.assertFalse(lock_ui_is_fresh(None, 10_000))

    def test_malformed_heartbeat_rejected(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "lock_ui.json")
        self.assertIsNone(load_lock_ui_heartbeat(path))
        with open(path, "w") as f:
            json.dump({"shown": True, "monotonic_ms": 1, "x": 2}, f)
        self.assertIsNone(load_lock_ui_heartbeat(path))
        with open(path, "w") as f:
            json.dump({"shown": "yes", "monotonic_ms": 1}, f)
        self.assertIsNone(load_lock_ui_heartbeat(path))


class TestAgentRelockGate(unittest.TestCase):
    """_should_relock: the re-lock loop pauses while the LockScreen is
    up (fresh heartbeat), so the parent can type the PIN after Charlie
    unlocks the workstation — and resumes ~3 s after the overlay dies."""

    def _make_agent(self, tmp):
        from agent import Agent
        from core import hash_pin
        from state import StateStore
        from winapi import FakeWinApi
        salt = bytes(range(16))
        config = {"worker_url": "https://example.workers.dev",
                  "device_id": "win-1", "device_token": "t",
                  "charlie_username": "charlie",
                  "parent_admin_username": "xiaoj",
                  "pin_salt_hex": salt.hex(),
                  "pin_hash_hex": hash_pin("1111", salt)}
        api = FakeWinApi(display_on=True, username="charlie",
                         locked=False, monotonic_ms=1000)
        store = StateStore(os.path.join(tmp, "state.bin"))
        agent = Agent(config, api, None, store,
                      os.path.join(tmp, "config.json"),
                      status_path=os.path.join(tmp, "status.json"),
                      lock_path=os.path.join(tmp, "lock.json"),
                      lock_ui_path=os.path.join(tmp, "lock_ui.json"))
        agent.locked = True
        return agent

    def test_relocks_when_no_lock_screen(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        self.assertFalse(agent._should_relock())  # grace
        agent._relock_grace_since -= 11
        self.assertTrue(agent._should_relock())

    def test_paused_while_lock_screen_up(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent._pipe_display_report(True, lock_ui_up=True)
        self.assertFalse(agent._should_relock())

    def test_resumes_when_heartbeat_goes_stale(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent._pipe_display_report(True, lock_ui_up=True)
        self.assertFalse(agent._should_relock())
        agent._pipe_lock_ui_at -= 6
        self.assertFalse(agent._should_relock())  # grace
        agent._relock_grace_since -= 11
        self.assertTrue(agent._should_relock())

    def test_resumes_when_lock_screen_dismissed(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        write_lock_ui_heartbeat(agent.lock_ui_path, shown=False,
                                now_mono_ms=1000)
        self.assertFalse(agent._should_relock())  # grace
        agent._relock_grace_since -= 11
        self.assertTrue(agent._should_relock())

    def test_no_relock_while_workstation_locked_or_parent_mode(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.api._locked = True  # workstation still locked
        self.assertFalse(agent._should_relock())
        agent.api._locked = False
        agent.parent_mode = True
        self.assertFalse(agent._should_relock())
        agent.parent_mode = False
        agent.locked = False
        self.assertFalse(agent._should_relock())


class TestPinUnlockSuppressesPanelLock(unittest.TestCase):
    """Live bug 2026-12-23: panel forced lock on, parent typed PIN on
    the lock screen, logged in, tick re-locked from the still-on
    server flag — loop forever. PIN grant must suppress the panel
    lock locally until the server flag is seen off."""

    def _make_agent(self, tmp):
        return TestAgentRelockGate()._make_agent(tmp)

    def test_pin_grant_suppresses_and_tick_does_not_relock(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.parent_locked = True
        agent.tick()
        self.assertTrue(agent.locked)  # panel lock bites first
        self.assertTrue(agent.try_parent_pin("1111"))
        self.assertTrue(agent.state.parent_lock_suppressed)
        agent.end_parent_mode()
        agent.tick()
        self.assertFalse(agent.locked)  # no loop

    def test_suppression_clears_when_server_flag_off(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.parent_locked = True
        agent.state.parent_lock_suppressed = True
        # Simulate the heartbeat adoption block's rule directly via
        # sync with a fake client returning locked=False.
        class FakeClient:
            def heartbeat(self, *a, **k):
                return {"ok": True, "locked": False,
                        "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 0, "remaining_seconds": 5400}
        agent.client = FakeClient()
        agent.sync()
        self.assertFalse(agent.state.parent_locked)
        self.assertFalse(agent.state.parent_lock_suppressed)

    def test_new_panel_lock_bites_after_pin_suppression(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.parent_locked = True
        agent.state.parent_locked_at = 1000
        self.assertTrue(agent.try_parent_pin("1111"))
        agent.end_parent_mode()
        agent.tick()
        self.assertFalse(agent.locked)
        # Parent presses lock again later: newer stamp via heartbeat.
        class FakeClient:
            def heartbeat(self, *a, **k):
                return {"ok": True, "locked": True, "locked_at": 2000,
                        "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 0, "remaining_seconds": 5400}
        agent.client = FakeClient()
        agent.sync()
        self.assertFalse(agent.state.parent_lock_suppressed)
        agent.tick()
        self.assertTrue(agent.locked)

    def test_parent_mode_survives_login_screen_lock(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.api._locked = True  # workstation at Windows login
        agent.start_parent_mode()
        agent.tick()
        self.assertTrue(agent.parent_mode)  # not ended by login lock
        agent.api._locked = False  # parent logged in
        agent.tick()
        self.assertTrue(agent.parent_mode)
        agent.api._locked = True  # later real lock ends it
        agent.tick()
        self.assertFalse(agent.parent_mode)


class TestForcedRest(unittest.TestCase):
    """User spec 2026-12-23: 90 min continuous -> 10 min forced rest,
    reminders at 30/20/10 min before, unlock button after rest."""

    def _make_agent(self, tmp):
        agent = TestAgentRelockGate()._make_agent(tmp)
        agent.locked = False
        agent.state.base_seconds = 10 * 3600
        return agent

    def test_rest_locks_at_90min_and_unlocks_after_10(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.streak_seconds = 90 * 60 - 1
        agent.tick()
        self.assertTrue(agent._resting())
        self.assertTrue(agent.locked)
        granted, left = agent.try_rest_unlock()
        self.assertFalse(granted)
        self.assertGreater(left, 0)
        agent.api.advance(10 * 60 * 1000)
        granted, left = agent.try_rest_unlock()
        self.assertTrue(granted)
        self.assertFalse(agent.locked)
        self.assertEqual(agent.state.streak_seconds, 0)

    def test_reminders_fire_at_30_20_10(self):
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        for mins in (30, 20, 10):
            agent.state.streak_seconds = 90 * 60 - mins * 60 - 1
            agent.tick()
            self.assertEqual(agent._rest_reminder_minutes, mins)
            agent._rest_reminder_minutes = 0
        self.assertEqual(agent.state.rest_reminders_fired, (10, 20, 30))

    def test_break_resets_streak(self):
        import time as _time
        tmp = tempfile.mkdtemp()
        agent = self._make_agent(tmp)
        agent.state.streak_seconds = 3600
        agent._last_count_mono = _time.monotonic() - 601
        agent.api._display_on = False  # screen off: not counting
        agent._pipe_display_on = False
        agent._pipe_display_at = _time.monotonic()
        agent.tick()
        self.assertEqual(agent.state.streak_seconds, 0)


class TestOverlayHostLockUiHeartbeat(unittest.TestCase):
    def test_poll_reports_lock_screen_up_and_down(self):
        import overlay_host
        from service_status import load_lock_ui_heartbeat
        tmp = tempfile.mkdtemp()
        status_path = os.path.join(tmp, "status.json")
        lock_path = os.path.join(tmp, "lock.json")
        ui_path = os.path.join(tmp, "lock_ui.json")
        write_service_status(status_path, **_status_kwargs())
        write_lock_marker(lock_path, locked=True, now_mono_ms=100_000)
        ov = mock.MagicMock()
        ov.lock_shown = True
        overlay_host.poll_once(ov, status_path=status_path,
                               lock_path=lock_path, lock_ui_path=ui_path,
                               now_mono_ms=100_000)
        hb = load_lock_ui_heartbeat(ui_path)
        self.assertIsNotNone(hb)
        self.assertTrue(hb["shown"])
        # Lock dismissed: the next poll reports shown=False.
        write_lock_marker(lock_path, locked=False, now_mono_ms=100_000)
        ov.lock_shown = False
        overlay_host.poll_once(ov, status_path=status_path,
                               lock_path=lock_path, lock_ui_path=ui_path,
                               now_mono_ms=100_000)
        self.assertFalse(load_lock_ui_heartbeat(ui_path)["shown"])


if __name__ == "__main__":
    unittest.main()
