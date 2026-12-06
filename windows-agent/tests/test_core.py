"""Unit tests for Attention Time OS Windows agent core logic.
Run on Linux:  python3 -m unittest discover -s tests -v
All Windows APIs are mocked (FakeWinApi); nothing here touches a real
Windows machine, the wall clock for billing, or the network.
"""
import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core import (DayState, base_limit_seconds, format_remaining,
                  lease_to_issue, normalize_username, parse_pin_mapping,
                  parse_username_mapping,
                  remaining_seconds, should_count,
                  should_lock, today_ny, validate_pin, verify_pin, hash_pin,
                  warnings_to_fire)
from winapi import FakeWinApi

NY = ZoneInfo("America/New_York")


class TestPoolMath(unittest.TestCase):
    def test_weekday_90_weekend_180(self):
        mon = datetime(2026, 12, 7, 12, 0, tzinfo=NY)   # Monday
        sat = datetime(2026, 12, 12, 12, 0, tzinfo=NY)  # Saturday
        self.assertEqual(base_limit_seconds(mon), 90 * 60)
        self.assertEqual(base_limit_seconds(sat), 180 * 60)

    def test_today_ny_uses_ny_not_local(self):
        # 01:30 UTC on Dec 8 = 20:30 EST Dec 7 (still Dec 7 in NY).
        dt = datetime(2026, 12, 8, 1, 30, tzinfo=ZoneInfo("UTC"))
        self.assertEqual(today_ny(dt), "2026-12-07")

    def test_remaining_never_negative(self):
        self.assertEqual(remaining_seconds(5400, 0, 6000), 0)
        self.assertEqual(remaining_seconds(5400, 600, 1000), 5000)
        self.assertEqual(remaining_seconds(5400, -600, 1000), 3800)

    def test_lease_capped_by_pool_and_size(self):
        self.assertEqual(lease_to_issue(5400), 1800)   # 30 min lease
        self.assertEqual(lease_to_issue(600), 600)     # pool smaller than lease
        self.assertEqual(lease_to_issue(0), 0)

    def test_format_remaining(self):
        self.assertEqual(format_remaining(5400), "1:30:00")
        self.assertEqual(format_remaining(65), "01:05")
        self.assertEqual(format_remaining(0), "00:00")


class TestShouldLockAndCount(unittest.TestCase):
    def test_parent_never_locked_or_counted(self):
        self.assertFalse(should_lock(0, 0, False, False, True))
        self.assertFalse(should_lock(0, 0, True, False, True))
        self.assertFalse(should_count(True, False, False, False))

    def test_charlie_locks_at_zero(self):
        self.assertTrue(should_lock(0, 1800, False, True, True))

    def test_charlie_locks_when_lease_exhausted_offline(self):
        self.assertTrue(should_lock(5400, 0, False, True, True))

    def test_no_lease_yet_does_not_lock(self):
        # Fresh start before the first heartbeat must not lock.
        self.assertFalse(should_lock(5400, 0, False, True, True, lease_issued=False))

    def test_parent_forced_lock_locks_charlie_only(self):
        self.assertTrue(should_lock(5400, 1800, True, True, True))

    def test_screen_off_does_not_count(self):
        self.assertFalse(should_count(False, True, False, False))
        self.assertTrue(should_count(True, True, False, False))

    def test_parent_mode_does_not_count(self):
        self.assertFalse(should_count(True, True, True, False))

    def test_warnings_fire_once_per_threshold(self):
        self.assertEqual(warnings_to_fire(16 * 60, 14 * 60), [15 * 60])
        self.assertEqual(warnings_to_fire(6 * 60, 59), [5 * 60, 1 * 60])
        self.assertEqual(warnings_to_fire(100, 90), [])

    def test_day_state_spendable_is_min_of_pool_and_lease(self):
        s = DayState(date="2026-12-07", base_seconds=5400, consumed_seconds=5000,
                     lease_remaining_seconds=100)
        self.assertEqual(s.remaining, 400)
        self.assertEqual(s.spendable(), 100)


class TestPin(unittest.TestCase):
    def test_pin_hash_verify_roundtrip(self):
        import secrets
        salt = secrets.token_bytes(16)
        h = hash_pin("123456", salt)
        self.assertTrue(verify_pin("123456", salt.hex(), h))
        self.assertFalse(verify_pin("654321", salt.hex(), h))
        self.assertFalse(verify_pin("123456", "00" * 16, h))

    def test_pin_validation_4_to_8_digits_only(self):
        self.assertTrue(validate_pin("1234"))
        self.assertTrue(validate_pin("123456"))
        self.assertTrue(validate_pin("12345678"))
        self.assertFalse(validate_pin("123"))       # too short
        self.assertFalse(validate_pin("123456789"))  # too long
        self.assertFalse(validate_pin("12a4"))      # non-digit
        self.assertFalse(validate_pin("123 4"))     # space is not a digit
        self.assertFalse(validate_pin(""))          # empty
        self.assertFalse(validate_pin(None))        # not a string
        self.assertFalse(validate_pin(1234))        # int, not a string
        self.assertFalse(validate_pin("１２３４"))  # full-width digits are not ASCII digits

    def test_worker_pbkdf2_vector_verifies_in_python(self):
        # Compatibility with the Worker: this vector was produced by the
        # Worker's own algorithm (WebCrypto PBKDF2-HMAC-SHA256, 200_000
        # iterations, 16-byte salt) in Node's WebCrypto and must verify
        # with core.verify_pin / match core.hash_pin byte-for-byte.
        # PIN "123456", salt 00112233445566778899aabbccddeeff.
        salt_hex = "00112233445566778899aabbccddeeff"
        hash_hex = "9a22915291a2630a52cd0cfd11ceb87ac96fe8128a62ace3cf923b643422f826"
        self.assertTrue(verify_pin("123456", salt_hex, hash_hex))
        self.assertFalse(verify_pin("000000", salt_hex, hash_hex))
        self.assertEqual(hash_pin("123456", bytes.fromhex(salt_hex)), hash_hex)

    def test_parse_pin_mapping_accepts_and_rejects(self):
        good = {"pin_salt_hex": "ab" * 16, "pin_hash_hex": "cd" * 32}
        self.assertEqual(parse_pin_mapping(good), ("ab" * 16, "cd" * 32))
        self.assertIsNone(parse_pin_mapping({}))  # absent: keep local PIN
        self.assertIsNone(parse_pin_mapping({"pin_salt_hex": "ab" * 16}))
        self.assertIsNone(parse_pin_mapping({"pin_salt_hex": "ab" * 15,
                                             "pin_hash_hex": "cd" * 32}))  # salt too short
        self.assertIsNone(parse_pin_mapping({"pin_salt_hex": "zz" * 16,
                                             "pin_hash_hex": "cd" * 32}))  # not hex
        self.assertIsNone(parse_pin_mapping({"pin_salt_hex": "ab" * 16,
                                             "pin_hash_hex": "cd" * 31}))  # hash too short
        self.assertIsNone(parse_pin_mapping(None))


class TestFakeWinApiDisplayLogic(unittest.TestCase):
    def test_screen_off_counts_zero_even_with_audio(self):
        # The metering rule: display_on=False => should_count False,
        # regardless of which audio app is playing (LX Music whitelist
        # only matters in that it is allowed to keep playing while off).
        api = FakeWinApi(display_on=False, username="charlie")
        self.assertFalse(api.display_on())
        self.assertTrue(should_count(api.display_on(), True, False, False) is False)

    def test_external_monitor_on_counts(self):
        # Two monitors attached and display reported on => counts.
        api = FakeWinApi(display_on=True, username="charlie")
        self.assertEqual(api.count_monitors(), 1)  # Fake reports 1; real WinApi enumerates
        self.assertTrue(should_count(api.display_on(), True, False, False))

    def test_lock_call_marks_locked(self):
        api = FakeWinApi(display_on=True, username="charlie")
        self.assertTrue(api.lock_workstation())
        self.assertEqual(api.lock_calls, 1)
        self.assertTrue(api.is_workstation_locked())

    def test_monotonic_advances_without_wall_clock(self):
        api = FakeWinApi(monotonic_ms=1000)
        api.advance(5000)
        self.assertEqual(api.monotonic_ms(), 6000)


class TestUsernameMapping(unittest.TestCase):
    def test_normalize_lowercases_and_rejects_bad_chars(self):
        self.assertEqual(normalize_username("  Charlie "), "charlie")
        self.assertIsNone(normalize_username(""))
        self.assertIsNone(normalize_username("a/b"))
        self.assertIsNone(normalize_username("a:b"))
        self.assertIsNone(normalize_username(None))

    def test_parse_accepts_array_and_comma_string(self):
        self.assertEqual(
            parse_username_mapping({"charlie_username": "Charlie",
                                    "parent_usernames": ["Xiaojun", "Hui"]}),
            ("charlie", ("xiaojun", "hui")))
        self.assertEqual(
            parse_username_mapping({"charlie_username": "charlie",
                                    "parent_usernames": "xiaojun, hui"}),
            ("charlie", ("xiaojun", "hui")))

    def test_parse_rejects_invalid(self):
        self.assertIsNone(parse_username_mapping({"charlie_username": "", "parent_usernames": ["a"]}))
        self.assertIsNone(parse_username_mapping({"charlie_username": "charlie", "parent_usernames": []}))
        self.assertIsNone(parse_username_mapping({"charlie_username": "charlie", "parent_usernames": ["a/b"]}))
        self.assertIsNone(parse_username_mapping({"charlie_username": "charlie", "parent_usernames": ["a"] * 5}))
        self.assertIsNone(parse_username_mapping(None))
        self.assertIsNone(parse_username_mapping({"charlie_username": "charlie"}))


class TestAgentUsernameChange(unittest.TestCase):
    """Agent applies the server mapping on heartbeat; pool never resets."""

    def _make_agent(self, client):
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        api = FakeWinApi(display_on=True, username="charlie")
        return Agent(config, api, client, StateStore(os.path.join(tmp, "state.bin")))

    def test_old_user_stops_new_user_starts_pool_unchanged(self):
        from agent import Agent  # noqa: F401  (import check)
        agent = self._make_agent(client=None)
        agent.state.consumed_seconds = 1000
        self.assertTrue(agent.is_charlie())
        # Panel renames charlie -> charlie2: next tick old name no longer counts.
        changed = agent.apply_settings({"charlie_username": "charlie2",
                                        "parent_usernames": ["xiaojun"]})
        self.assertTrue(changed)
        self.assertFalse(agent.is_charlie())  # active user still "charlie"
        agent.api.username = "charlie2"
        self.assertTrue(agent.is_charlie())
        self.assertEqual(agent.state.consumed_seconds, 1000)  # pool untouched

    def test_sync_applies_settings_and_offline_keeps_last_known(self):
        import urllib.error
        agent = self._make_agent(client=None)

        class FakeClient:
            def __init__(self): self.calls = 0
            def heartbeat(self, *a):
                self.calls += 1
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 1000, "locked": False,
                        "settings": {"charlie_username": "charlie2",
                                     "parent_usernames": ["xiaojun", "hui"]}}
        agent.client = FakeClient()
        agent.sync()
        self.assertEqual(agent.charlie, "charlie2")
        self.assertEqual(agent.parent_usernames, ("xiaojun", "hui"))
        self.assertEqual(agent.state.charlie_username, "charlie2")

        class FailingClient:
            def heartbeat(self, *a):
                raise urllib.error.URLError("offline")
        agent.client = FailingClient()
        agent.sync()  # offline: keep last-known mapping, do not crash/reset
        self.assertEqual(agent.charlie, "charlie2")
        self.assertEqual(agent.state.consumed_seconds, 1000)

    def test_mapping_persists_in_state(self):
        import tempfile
        from state import StateStore
        tmp = tempfile.mkdtemp()
        store = StateStore(os.path.join(tmp, "state.bin"))
        s = DayState(date="2026-12-07", base_seconds=5400, consumed_seconds=500,
                     charlie_username="charlie2", parent_usernames=("xiaojun", "hui"))
        store.save(s)
        loaded = store.load()
        self.assertEqual(loaded.charlie_username, "charlie2")
        self.assertEqual(loaded.parent_usernames, ("xiaojun", "hui"))
        self.assertEqual(loaded.consumed_seconds, 500)


class TestAgentPinSync(unittest.TestCase):
    """A PIN changed in the panel is applied on the next heartbeat:
    old PIN stops working, new PIN works, config.json on disk is updated,
    and the pool/lease are untouched. No PIN in the payload = no change."""

    def _make_agent(self, pin="1111"):
        import json
        import secrets
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        salt = secrets.token_bytes(16)
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": salt.hex(),
                  "pin_hash_hex": hash_pin(pin, salt)}
        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        api = FakeWinApi(display_on=True, username="charlie")
        agent = Agent(config, api, None,
                      StateStore(os.path.join(tmp, "state.bin")), cfg_path)
        return agent, cfg_path

    def _server_pin(self, pin):
        import secrets
        salt = secrets.token_bytes(16)
        return {"pin_salt_hex": salt.hex(), "pin_hash_hex": hash_pin(pin, salt)}

    def test_sync_applies_new_pin_and_old_pin_stops_working(self):
        import json
        import urllib.error
        agent, cfg_path = self._make_agent(pin="1111")
        self.assertTrue(agent.try_parent_pin("1111"))
        agent.state.consumed_seconds = 1000
        agent.state.lease_remaining_seconds = 1800

        server_pin = self._server_pin("2222")

        class FakeClient:
            def heartbeat(self, *a):
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 1000, "locked": False,
                        "settings": {"charlie_username": "charlie",
                                     "parent_usernames": ["xiaojun"],
                                     **server_pin}}
        agent.client = FakeClient()
        agent.sync()
        self.assertTrue(agent.try_parent_pin("2222"))
        self.assertFalse(agent.try_parent_pin("1111"))
        # Persisted to config.json on disk (in place, same file).
        with open(cfg_path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["pin_salt_hex"], server_pin["pin_salt_hex"])
        self.assertEqual(saved["pin_hash_hex"], server_pin["pin_hash_hex"])
        # Pool/lease untouched by the PIN change.
        self.assertEqual(agent.state.consumed_seconds, 1000)
        self.assertEqual(agent.state.lease_remaining_seconds, 1800)

    def test_sync_without_pin_keeps_local_pin(self):
        agent, _ = self._make_agent(pin="1111")

        class FakeClient:
            def heartbeat(self, *a):
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 1000, "locked": False,
                        "settings": {"charlie_username": "charlie",
                                     "parent_usernames": ["xiaojun"]}}
        agent.client = FakeClient()
        agent.sync()
        self.assertTrue(agent.try_parent_pin("1111"))

    def test_sync_with_invalid_pin_payload_keeps_local_pin(self):
        agent, _ = self._make_agent(pin="1111")

        class FakeClient:
            def heartbeat(self, *a):
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 1000, "locked": False,
                        "settings": {"charlie_username": "charlie",
                                     "parent_usernames": ["xiaojun"],
                                     "pin_salt_hex": "zz" * 16,
                                     "pin_hash_hex": "cd" * 32}}
        agent.client = FakeClient()
        agent.sync()
        self.assertTrue(agent.try_parent_pin("1111"))
        self.assertFalse(agent.try_parent_pin("2222"))

    def test_apply_pin_same_hash_is_noop(self):
        import json
        agent, cfg_path = self._make_agent(pin="1111")
        with open(cfg_path, encoding="utf-8") as f:
            before = json.load(f)
        changed = agent.apply_pin({"pin_salt_hex": before["pin_salt_hex"],
                                   "pin_hash_hex": before["pin_hash_hex"]})
        self.assertFalse(changed)
        self.assertTrue(agent.try_parent_pin("1111"))


if __name__ == "__main__":
    unittest.main()
