"""Unit tests for Attention Time OS Windows agent core logic.
Run on Linux:  python3 -m unittest discover -s tests -v
All Windows APIs are mocked (FakeWinApi); nothing here touches a real
Windows machine, the wall clock for billing, or the network.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core import (DayState, base_limit_seconds, base_limit_seconds_for_date,
                  date_noon_unix_ny, estimated_date_ny, format_remaining,
                  lease_to_issue, normalize_username, parse_day_anchor,
                  parse_paused, parse_pin_mapping, parse_username_mapping,
                  pin_lockout_delay_seconds, pin_lockout_remaining,
                  record_pin_failure, reset_pin_lockout, remaining_seconds,
                  should_count, should_lock, today_ny, validate_pin,
                  verify_pin, hash_pin, warnings_to_fire)
from version import APP_VERSION, is_valid_version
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

    def test_paused_does_not_count(self):
        # Pause (parent panel): computer stays usable, nothing deducted.
        self.assertFalse(should_count(True, True, False, False, True))
        self.assertFalse(should_count(True, True, False, False, paused=True))
        self.assertTrue(should_count(True, True, False, False, False))
        self.assertTrue(should_count(True, True, False, False))  # default: unpaused

    def test_paused_suppresses_time_lock_but_not_parent_lock(self):
        # Remaining 0 while paused: no lock (balance is frozen).
        self.assertFalse(should_lock(0, 1800, False, True, True, paused=True))
        # Lease exhausted while paused: no lock (lease is not being spent).
        self.assertFalse(should_lock(5400, 0, False, True, True, paused=True))
        # Parent forced lock still locks while paused.
        self.assertTrue(should_lock(5400, 1800, True, True, True, paused=True))
        # Unpaused behaviour is unchanged.
        self.assertTrue(should_lock(0, 1800, False, True, True, paused=False))

    def test_parse_paused(self):
        self.assertIs(parse_paused({"paused": True}), True)
        self.assertIs(parse_paused({"paused": False}), False)
        self.assertIsNone(parse_paused({}))            # absent: keep last-known
        self.assertIsNone(parse_paused({"paused": "yes"}))  # not a bool
        self.assertIsNone(parse_paused({"paused": 1}))      # 1 is not True
        self.assertIsNone(parse_paused(None))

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
            def heartbeat(self, *a, **kw):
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
            def heartbeat(self, *a, **kw):
                raise urllib.error.URLError("offline")
        agent.client = FailingClient()
        agent.sync()  # offline: keep last-known mapping, do not crash/reset
        self.assertEqual(agent.charlie, "charlie2")
        self.assertEqual(agent.state.consumed_seconds, 1000)

    def test_sync_adopts_remaining_seconds_add_time_unlocks(self):
        # Regression (Xiaomi cross-impact audit, 2026-12-07): the panel's
        # add-time changes ONLY the server remaining (base + adjustments -
        # consumed); the agent used to adopt consumed but never remaining,
        # so a locked laptop stayed locked after a remote add-time.
        agent = self._make_agent(client=None)
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 5400  # pool fully spent, remaining 0
        agent.locked = True
        self.assertEqual(agent.state.remaining, 0)

        class AddTimeClient:
            def heartbeat(self, *a, **kw):
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 600,
                        "consumed_seconds": 5400, "remaining_seconds": 600,
                        "locked": False}
        agent.client = AddTimeClient()
        agent.sync()
        self.assertEqual(agent.state.adjustments_seconds, 600)
        self.assertEqual(agent.state.remaining, 600)
        # Next tick must unlock: remaining > 0 and no parent lock.
        agent.tick()
        self.assertFalse(agent.locked)

    def test_sync_adopts_remaining_seconds_subtract_time(self):
        # Same path in reverse: panel subtracts 10 min, local remaining
        # must fall at once instead of overstaying until tomorrow.
        agent = self._make_agent(client=None)
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 1000  # remaining 4400 locally
        self.assertEqual(agent.state.remaining, 4400)

        class SubtractTimeClient:
            def heartbeat(self, *a, **kw):
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 1000, "remaining_seconds": 3800,
                        "locked": False}
        agent.client = SubtractTimeClient()
        agent.sync()
        self.assertEqual(agent.state.adjustments_seconds, -600)
        self.assertEqual(agent.state.remaining, 3800)

    def test_sync_without_remaining_seconds_keeps_local_adjustments(self):
        # Old Worker without the field: keep last-known, do not reset to 0.
        agent = self._make_agent(client=None)
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 1000
        agent.state.adjustments_seconds = 600
        self.assertEqual(agent.state.remaining, 5000)

        class OldWorkerClient:
            def heartbeat(self, *a, **kw):
                return {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 1000, "locked": False}
        agent.client = OldWorkerClient()
        agent.sync()
        self.assertEqual(agent.state.adjustments_seconds, 600)
        self.assertEqual(agent.state.remaining, 5000)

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
            def heartbeat(self, *a, **kw):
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
            def heartbeat(self, *a, **kw):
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
            def heartbeat(self, *a, **kw):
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


class TestEstimatedDate(unittest.TestCase):
    """The pool day is derived from the anchor + monotonic elapsed time,
    never from the wall clock."""

    def _anchor(self):
        # Anchor: 2026-12-07 (Mon) 12:00 EST, monotonic 0.
        unix = int(datetime(2026, 12, 7, 12, 0, tzinfo=NY).timestamp())
        return "2026-12-07", unix, 0

    def test_same_day_within_anchor_day(self):
        d, u, m = self._anchor()
        self.assertEqual(estimated_date_ny(d, u, m, 0), "2026-12-07")
        self.assertEqual(estimated_date_ny(d, u, m, 11 * 3600 * 1000 + 59 * 60 * 1000),
                         "2026-12-07")  # 23:59 EST, still Dec 7

    def test_midnight_crossing_by_monotonic_time_only(self):
        d, u, m = self._anchor()
        self.assertEqual(estimated_date_ny(d, u, m, 12 * 3600 * 1000),
                         "2026-12-08")  # 12 h later = 00:00 EST Dec 8
        self.assertEqual(estimated_date_ny(d, u, m, 13 * 3600 * 1000),
                         "2026-12-08")

    def test_reboot_resets_monotonic_hold_anchor_date(self):
        # GetTickCount64 restarts at 0 on reboot: now_mono < anchor_mono
        # means elapsed time is unknowable — hold the anchor date.
        d, u, m = self._anchor()
        self.assertEqual(estimated_date_ny(d, u, 50_000_000, 60_000),
                         "2026-12-07")

    def test_invalid_anchor_returns_none(self):
        d, u, m = self._anchor()
        self.assertIsNone(estimated_date_ny("2026-13-40", u, m, 0))  # bad date
        self.assertIsNone(estimated_date_ny("07/12/2026", u, m, 0))  # bad format
        self.assertIsNone(estimated_date_ny(d, 0, m, 0))             # no unix
        self.assertIsNone(estimated_date_ny(d, -5, m, 0))            # negative unix
        self.assertIsNone(estimated_date_ny(d, u, -1, 0))            # negative mono
        self.assertIsNone(estimated_date_ny(d, u, m, -1))
        self.assertIsNone(estimated_date_ny(d, True, m, 0))          # bool is not int

    def test_parse_day_anchor_accepts_and_rejects(self):
        unix = int(datetime(2026, 12, 7, 12, 0, tzinfo=NY).timestamp())
        self.assertEqual(parse_day_anchor({"date": "2026-12-07",
                                           "server_time_unix": unix}),
                         ("2026-12-07", unix))
        self.assertIsNone(parse_day_anchor({}))                       # absent
        self.assertIsNone(parse_day_anchor({"date": "2026-12-07"}))  # no unix
        self.assertIsNone(parse_day_anchor({"server_time_unix": unix}))  # no date
        self.assertIsNone(parse_day_anchor({"date": "2026-02-30",
                                            "server_time_unix": unix}))  # not a date
        self.assertIsNone(parse_day_anchor({"date": "2026-12-07",
                                            "server_time_unix": unix * 1000}))  # ms, not s
        self.assertIsNone(parse_day_anchor({"date": "2026-12-07",
                                            "server_time_unix": "1765123456"}))  # str, not int
        self.assertIsNone(parse_day_anchor(None))

    def test_base_limit_for_date(self):
        self.assertEqual(base_limit_seconds_for_date("2026-12-07"), 90 * 60)   # Mon
        self.assertEqual(base_limit_seconds_for_date("2026-12-12"), 180 * 60)  # Sat
        with self.assertRaises(ValueError):
            base_limit_seconds_for_date("2026-13-01")

    def test_noon_unix_roundtrip(self):
        unix = date_noon_unix_ny("2026-12-07")
        self.assertEqual(datetime.fromtimestamp(unix, tz=NY).strftime("%Y-%m-%d"),
                         "2026-12-07")
        self.assertEqual(datetime.fromtimestamp(unix, tz=NY).hour, 12)
        with self.assertRaises(ValueError):
            date_noon_unix_ny("not-a-date")


class TestAgentDayAnchor(unittest.TestCase):
    """Wall-clock jumps must not grant a day; monotonic time and the
    server anchor are the only things that move the pool day."""

    def _unix(self, year, month, day, hour=12):
        return int(datetime(year, month, day, hour, 0, tzinfo=NY).timestamp())

    def _make_agent(self, store_path=None):
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        api = FakeWinApi(display_on=True, username="charlie")
        store = StateStore(store_path or os.path.join(tmp, "state.bin"))
        return Agent(config, api, None, store)

    def _set_anchor(self, agent, date, hour=12, mono=0, consumed=0):
        """Point the agent at a known day + anchor, as if a heartbeat
        had just confirmed it."""
        agent.state.date = date
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = consumed
        agent.state.anchor_date = date
        agent.state.anchor_server_unix = self._unix(*[int(x) for x in date.split("-")], hour)
        agent.state.anchor_monotonic_ms = mono
        agent.api._mono = mono

    def _patch_wall(self, date):
        import agent as agent_module
        orig = agent_module.today_ny
        agent_module.today_ny = lambda: date
        self.addCleanup(setattr, agent_module, "today_ny", orig)

    def test_wall_jump_forward_offline_grants_nothing(self):
        agent = self._make_agent()
        self._set_anchor(agent, "2026-12-07", consumed=5400)  # exhausted Mon
        self._patch_wall("2026-12-08")  # Charlie moves the system date +1 day
        agent.tick()
        self.assertEqual(agent.state.date, "2026-12-07")
        # +1: the tick itself is metered (display on, Charlie); the day is
        # NOT reset, so remaining stays 0 and the lock fires.
        self.assertEqual(agent.state.consumed_seconds, 5401)
        self.assertEqual(agent.state.remaining, 0)
        self.assertTrue(agent.locked)

    def test_wall_jump_backward_does_not_regrant(self):
        agent = self._make_agent()
        self._set_anchor(agent, "2026-12-07", consumed=5400)
        self._patch_wall("2026-12-06")  # clock moved back a day
        agent.tick()
        self.assertEqual(agent.state.date, "2026-12-07")
        self.assertEqual(agent.state.consumed_seconds, 5401)  # +1 metered tick

    def test_monotonic_past_midnight_rolls_the_day(self):
        agent = self._make_agent()
        self._set_anchor(agent, "2026-12-07", consumed=5000)
        agent.api.advance(13 * 3600 * 1000)  # 13 real hours pass, screen on
        agent.tick()
        self.assertEqual(agent.state.date, "2026-12-08")  # Tue
        self.assertEqual(agent.state.consumed_seconds, 1)  # new day, 1 s metered
        self.assertEqual(agent.state.base_seconds, 5400)
        # Anchor itself is unchanged by a local rollover.
        self.assertEqual(agent.state.anchor_date, "2026-12-07")

    def test_heartbeat_new_server_date_advances_day_and_anchor(self):
        agent = self._make_agent()
        self._set_anchor(agent, "2026-12-07", consumed=5000)

        class FakeClient:
            def heartbeat(self, *a, **kw):
                return {"ok": True, "date": "2026-12-08",
                        "server_time_unix": 0,  # replaced below
                        "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 100, "locked": False,
                        "settings": {"charlie_username": "charlie",
                                     "parent_usernames": ["xiaojun"]}}
        srv_unix = self._unix(2026, 12, 8, 0) + 1800  # Dec 8 00:30 EST

        class FakeClient:
            def heartbeat(self, *a, **kw):
                return {"ok": True, "date": "2026-12-08",
                        "server_time_unix": srv_unix,
                        "lease_id": 1, "lease_remaining_seconds": 1800,
                        "consumed_seconds": 100, "locked": False,
                        "settings": {"charlie_username": "charlie",
                                     "parent_usernames": ["xiaojun"]}}
        agent.client = FakeClient()
        agent.sync()
        self.assertEqual(agent.state.date, "2026-12-08")
        self.assertEqual(agent.state.anchor_date, "2026-12-08")
        self.assertEqual(agent.state.anchor_server_unix, srv_unix)
        self.assertEqual(agent.state.anchor_monotonic_ms, agent.api.monotonic_ms())
        self.assertEqual(agent.state.consumed_seconds, 100)  # server wins

    def test_heartbeat_same_date_refreshes_anchor_only(self):
        agent = self._make_agent()
        self._set_anchor(agent, "2026-12-07", consumed=1000)
        srv_unix = self._unix(2026, 12, 7, 15)

        class FakeClient:
            def heartbeat(self, *a, **kw):
                return {"ok": True, "date": "2026-12-07",
                        "server_time_unix": srv_unix,
                        "lease_id": 1, "lease_remaining_seconds": 1500,
                        "consumed_seconds": 1000, "locked": False,
                        "settings": {"charlie_username": "charlie",
                                     "parent_usernames": ["xiaojun"]}}
        agent.client = FakeClient()
        agent.sync()
        self.assertEqual(agent.state.date, "2026-12-07")
        self.assertEqual(agent.state.anchor_server_unix, srv_unix)
        self.assertEqual(agent.state.consumed_seconds, 1000)

    def test_first_boot_offline_seed_then_wall_jump_ignored(self):
        # Fresh install, offline: the wall date is trusted ONCE at seeding,
        # and the seed is pinned to the monotonic clock. Use the real wall
        # date here so the seed is self-consistent.
        agent = self._make_agent()
        real_today = today_ny()
        self.assertEqual(agent.state.date, real_today)
        self.assertEqual(agent.state.anchor_date, real_today)
        self.assertGreater(agent.state.anchor_server_unix, 0)
        self.assertEqual(agent.state.anchor_monotonic_ms,
                         agent.api.monotonic_ms())
        # Exhaust the day, then move the wall clock a day forward: nothing.
        agent.state.consumed_seconds = agent.state.base_seconds
        next_day = (datetime.strptime(real_today, "%Y-%m-%d")
                    + timedelta(days=1)).strftime("%Y-%m-%d")
        self._patch_wall(next_day)
        agent.tick()
        self.assertEqual(agent.state.date, real_today)
        # +1: the tick itself is metered; the day is NOT reset.
        self.assertEqual(agent.state.consumed_seconds,
                         agent.state.base_seconds + 1)

    def test_reboot_resets_monotonic_hold_day_no_backward_roll(self):
        agent = self._make_agent()
        # Day advanced offline to Dec 8 before the reboot; anchor is Dec 7.
        self._set_anchor(agent, "2026-12-08", hour=12, mono=50_000_000,
                         consumed=1000)
        agent.state.anchor_date = "2026-12-07"
        agent.state.anchor_server_unix = self._unix(2026, 12, 7, 12)
        agent.api._mono = 60_000  # reboot: monotonic restarted near 0
        agent.tick()
        self.assertEqual(agent.state.date, "2026-12-08")
        self.assertEqual(agent.state.consumed_seconds, 1001)  # +1 metered tick

    def test_legacy_state_without_anchor_seeds_once_and_holds(self):
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        store = StateStore(os.path.join(tmp, "state.bin"))
        # State file as the pre-anchor build wrote it: no anchor fields.
        # Use the real wall date so the seed is self-consistent.
        real_today = today_ny()
        store.save(DayState(date=real_today, base_seconds=5400,
                            consumed_seconds=1000))
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        agent = Agent(config, FakeWinApi(display_on=True, username="charlie"),
                      None, store)
        self.assertEqual(agent.state.date, real_today)
        self.assertEqual(agent.state.consumed_seconds, 1000)
        self.assertEqual(agent.state.anchor_date, real_today)
        self.assertGreater(agent.state.anchor_server_unix, 0)
        # A later wall jump is now measured against the seed, not the clock.
        next_day = (datetime.strptime(real_today, "%Y-%m-%d")
                    + timedelta(days=1)).strftime("%Y-%m-%d")
        self._patch_wall(next_day)
        agent.tick()
        self.assertEqual(agent.state.date, real_today)
        self.assertEqual(agent.state.consumed_seconds, 1001)  # +1 metered tick

    def test_anchor_persists_in_state_file(self):
        import tempfile
        from state import StateStore
        tmp = tempfile.mkdtemp()
        store = StateStore(os.path.join(tmp, "state.bin"))
        s = DayState(date="2026-12-07", base_seconds=5400, consumed_seconds=500,
                     anchor_date="2026-12-07", anchor_server_unix=1765123456,
                     anchor_monotonic_ms=123456)
        store.save(s)
        loaded = store.load()
        self.assertEqual(loaded.anchor_date, "2026-12-07")
        self.assertEqual(loaded.anchor_server_unix, 1765123456)
        self.assertEqual(loaded.anchor_monotonic_ms, 123456)


if __name__ == "__main__":
    unittest.main()


class TestAgentPause(unittest.TestCase):
    """Pause (parent panel): metering stops, the computer stays usable,
    no warnings fire, no time-expiry lock fires. The flag is per-day
    (a new day starts unpaused), survives restart via state.bin, and is
    adopted from the heartbeat — absent/non-boolean keeps last-known."""

    def _make_agent(self):
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        api = FakeWinApi(display_on=True, username="charlie")
        return Agent(config, api, None, StateStore(os.path.join(tmp, "state.bin")))

    def _heartbeat(self, **extra):
        resp = {"ok": True, "lease_id": 1, "lease_remaining_seconds": 1800,
                "consumed_seconds": 1000, "locked": False,
                "settings": {"charlie_username": "charlie",
                             "parent_usernames": ["xiaojun"]}}
        resp.update(extra)
        return resp

    def test_tick_paused_consumes_nothing_no_warning_no_lock(self):
        agent = self._make_agent()
        # Remaining just above the 15-min threshold: an unpaused tick
        # would cross it and fire a warning. Paused: nothing happens.
        agent.state.base_seconds = 10800
        agent.state.consumed_seconds = 10800 - 901
        agent.state.lease_remaining_seconds = 1800
        agent.state.lease_id = 1
        agent.state.paused = True
        agent.tick()
        self.assertEqual(agent.state.consumed_seconds, 10800 - 901)
        self.assertEqual(agent.state.lease_remaining_seconds, 1800)
        self.assertEqual(agent.state.warnings_fired, ())
        self.assertFalse(agent.locked)
        self.assertEqual(agent._used_since_sync, 0)

    def test_tick_paused_at_zero_does_not_lock(self):
        agent = self._make_agent()
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 5400  # remaining 0
        agent.state.lease_remaining_seconds = 1800
        agent.state.lease_id = 1
        agent.state.paused = True
        agent.tick()
        self.assertFalse(agent.locked)
        self.assertEqual(agent.state.consumed_seconds, 5400)

    def test_tick_paused_parent_lock_still_locks(self):
        agent = self._make_agent()
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 1000
        agent.state.lease_remaining_seconds = 1800
        agent.state.lease_id = 1
        agent.state.paused = True
        agent.state.parent_locked = True
        agent.tick()
        self.assertTrue(agent.locked)

    def test_day_rollover_clears_paused(self):
        agent = self._make_agent()
        agent.state.date = "2026-12-07"
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 5000
        agent.state.paused = True
        agent.state.anchor_date = "2026-12-07"
        agent.state.anchor_server_unix = int(datetime(2026, 12, 7, 12, 0, tzinfo=NY).timestamp())
        agent.state.anchor_monotonic_ms = 0
        agent.api._mono = 0
        agent.api.advance(13 * 3600 * 1000)  # 13 real hours pass
        agent.tick()
        self.assertEqual(agent.state.date, "2026-12-08")
        self.assertFalse(agent.state.paused)  # new day starts unpaused
        self.assertEqual(agent.state.consumed_seconds, 1)  # metering resumes

    def test_sync_adopts_paused_and_keeps_last_known_when_absent(self):
        agent = self._make_agent()
        self.assertFalse(agent.state.paused)

        class FakeClient:
            def __init__(self, resp): self.resp = resp
            def heartbeat(self, *a, **kw): return self.resp

        agent.client = FakeClient(self._heartbeat(paused=True))
        agent.sync()
        self.assertTrue(agent.state.paused)

        agent.client = FakeClient(self._heartbeat())  # no paused field
        agent.sync()
        self.assertTrue(agent.state.paused)  # kept last-known (offline-safe)

        agent.client = FakeClient(self._heartbeat(paused="yes"))  # not a bool
        agent.sync()
        self.assertTrue(agent.state.paused)

        agent.client = FakeClient(self._heartbeat(paused=False))
        agent.sync()
        self.assertFalse(agent.state.paused)

    def test_paused_persists_in_state_file(self):
        import tempfile
        from state import StateStore
        tmp = tempfile.mkdtemp()
        store = StateStore(os.path.join(tmp, "state.bin"))
        s = DayState(date="2026-12-07", base_seconds=5400, consumed_seconds=500,
                     paused=True)
        store.save(s)
        self.assertTrue(store.load().paused)
        # A state written without a pause flag loads as unpaused.
        store.save(DayState(date="2026-12-07", base_seconds=5400))
        self.assertFalse(store.load().paused)

class TestPinLockout(unittest.TestCase):
    """Parent PIN brute-force lockout (2026-12-06 fix): 5 consecutive
    failures lock PIN entry for 5 min, doubling per block (5/10/20/30 min
    cap). A correct PIN resets everything. The state persists in
    state.bin, so restarting the overlay/agent does not clear it. The
    panel PIN-change path is unaffected (different auth)."""

    def _fresh_state(self):
        return DayState(date="2026-12-07", base_seconds=5400)

    def test_delay_doubles_then_caps_at_30_min(self):
        self.assertEqual(pin_lockout_delay_seconds(0), 300)
        self.assertEqual(pin_lockout_delay_seconds(1), 600)
        self.assertEqual(pin_lockout_delay_seconds(2), 1200)
        self.assertEqual(pin_lockout_delay_seconds(3), 1800)
        self.assertEqual(pin_lockout_delay_seconds(4), 1800)
        self.assertEqual(pin_lockout_delay_seconds(99), 1800)
        self.assertEqual(pin_lockout_delay_seconds(-1), 300)

    def test_five_failures_lock_for_five_minutes(self):
        s = self._fresh_state()
        now = 1_000_000
        for i in range(4):
            self.assertFalse(record_pin_failure(s, now))
            locked, _ = pin_lockout_remaining(s, now)
            self.assertFalse(locked, f"locked after {i + 1} failures")
        self.assertTrue(record_pin_failure(s, now))  # 5th triggers it
        locked, remaining = pin_lockout_remaining(s, now)
        self.assertTrue(locked)
        self.assertEqual(remaining, 300)
        # Still locked 1 s before expiry, free 1 s after.
        self.assertTrue(pin_lockout_remaining(s, now + 299_000)[0])
        self.assertFalse(pin_lockout_remaining(s, now + 300_000)[0])
        self.assertEqual(s.pin_failed_attempts, 0)  # counter reset on lockout

    def test_second_block_is_ten_minutes(self):
        s = self._fresh_state()
        now = 1_000_000
        for _ in range(5):
            record_pin_failure(s, now)
        self.assertEqual(s.pin_lockout_level, 1)
        now += 300_000  # first lockout expires
        self.assertFalse(pin_lockout_remaining(s, now)[0])
        for _ in range(5):
            record_pin_failure(s, now)
        _, remaining = pin_lockout_remaining(s, now)
        self.assertEqual(remaining, 600)

    def test_correct_pin_resets_counter_and_level(self):
        s = self._fresh_state()
        now = 1_000_000
        for _ in range(5):
            record_pin_failure(s, now)
        self.assertEqual(s.pin_lockout_level, 1)
        reset_pin_lockout(s)
        self.assertEqual((s.pin_failed_attempts, s.pin_lockout_level,
                          s.pin_lockout_until_mono_ms), (0, 0, 0))
        self.assertFalse(pin_lockout_remaining(s, now)[0])
        # After a reset, 4 failures do NOT lock.
        for _ in range(4):
            record_pin_failure(s, now)
        self.assertFalse(pin_lockout_remaining(s, now)[0])

    def test_lockout_survives_state_file_reload(self):
        import tempfile
        from state import StateStore
        tmp = tempfile.mkdtemp()
        store = StateStore(os.path.join(tmp, "state.bin"))
        s = self._fresh_state()
        for _ in range(5):
            record_pin_failure(s, 1_000_000)
        store.save(s)
        loaded = store.load()
        self.assertEqual(loaded.pin_lockout_level, 1)
        self.assertEqual(loaded.pin_lockout_until_mono_ms, 1_300_000)
        self.assertTrue(pin_lockout_remaining(loaded, 1_000_000)[0])
        # A legacy state file without the fields loads unlocked.
        store.save(DayState(date="2026-12-07", base_seconds=5400))
        loaded = store.load()
        self.assertEqual((loaded.pin_failed_attempts,
                          loaded.pin_lockout_until_mono_ms,
                          loaded.pin_lockout_level), (0, 0, 0))


class TestAgentPinLockout(unittest.TestCase):
    """try_parent_pin enforces the lockout; the panel PIN-change path
    (apply_pin) does not consult it."""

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
        api = FakeWinApi(display_on=True, username="charlie", monotonic_ms=1_000_000)
        agent = Agent(config, api, None,
                      StateStore(os.path.join(tmp, "state.bin")), cfg_path)
        return agent, cfg_path

    def test_five_wrong_then_correct_rejected_during_lockout(self):
        agent, _ = self._make_agent(pin="1111")
        for _ in range(5):
            self.assertFalse(agent.try_parent_pin("9999"))
        locked, remaining = agent.pin_lockout_status()
        self.assertTrue(locked)
        self.assertEqual(remaining, 300)
        # Even the CORRECT pin is rejected while locked out.
        self.assertFalse(agent.try_parent_pin("1111"))
        self.assertFalse(agent.parent_mode)

    def test_correct_pin_after_expiry_works_and_resets(self):
        agent, _ = self._make_agent(pin="1111")
        for _ in range(5):
            agent.try_parent_pin("9999")
        agent.api.advance(300_000)  # lockout expires
        self.assertFalse(agent.pin_lockout_status()[0])
        self.assertTrue(agent.try_parent_pin("1111"))
        self.assertTrue(agent.parent_mode)
        self.assertEqual(agent.state.pin_lockout_level, 0)

    def test_four_wrong_then_correct_does_not_lock(self):
        agent, _ = self._make_agent(pin="1111")
        for _ in range(4):
            self.assertFalse(agent.try_parent_pin("9999"))
        self.assertFalse(agent.pin_lockout_status()[0])
        self.assertTrue(agent.try_parent_pin("1111"))
        # Counter reset by the correct PIN: 4 more failures still fine.
        agent.parent_mode = False
        for _ in range(4):
            self.assertFalse(agent.try_parent_pin("9999"))
        self.assertFalse(agent.pin_lockout_status()[0])

    def test_lockout_survives_agent_restart(self):
        import tempfile
        from agent import Agent
        from state import StateStore
        agent, cfg_path = self._make_agent(pin="1111")
        for _ in range(5):
            agent.try_parent_pin("9999")
        # New Agent instance over the SAME state file: still locked out.
        store_path = agent.store.path
        agent2 = Agent(agent.cfg, FakeWinApi(display_on=True, username="charlie",
                                             monotonic_ms=1_000_000),
                       None, StateStore(store_path), cfg_path)
        self.assertTrue(agent2.pin_lockout_status()[0])
        self.assertFalse(agent2.try_parent_pin("1111"))

    def test_panel_pin_change_ignores_lockout(self):
        import secrets
        agent, _ = self._make_agent(pin="1111")
        for _ in range(5):
            agent.try_parent_pin("9999")
        self.assertTrue(agent.pin_lockout_status()[0])
        # Panel sets a new PIN while locked out: apply_pin still works.
        salt = secrets.token_bytes(16)
        changed = agent.apply_pin({"pin_salt_hex": salt.hex(),
                                   "pin_hash_hex": hash_pin("2222", salt)})
        self.assertTrue(changed)
        # Still locked out (the lockout is about guessing, not the PIN
        # value) — but after expiry the NEW pin works and the old one does not.
        agent.api.advance(300_000)
        self.assertTrue(agent.try_parent_pin("2222"))
        agent.parent_mode = False
        self.assertFalse(agent.try_parent_pin("1111"))

    def test_lockout_carries_across_day_rollover(self):
        agent, _ = self._make_agent(pin="1111")
        for _ in range(5):
            agent.try_parent_pin("9999")
        new_day = agent._new_day("2026-12-08")
        self.assertEqual(new_day.pin_lockout_level, 1)
        self.assertEqual(new_day.pin_lockout_until_mono_ms, 1_300_000)
        self.assertTrue(pin_lockout_remaining(new_day, 1_000_000)[0])


class TestAgentSafeMode(unittest.TestCase):
    """Safe Mode: the first-heartbeat lease grace is removed (fail closed).
    A Safe Mode boot with no lease credit locks instead of getting a free
    window; a lease with remaining credit still spends normally. Normal
    boot behaviour is unchanged."""

    def _make_agent(self, safe_mode):
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        api = FakeWinApi(display_on=True, username="charlie",
                         monotonic_ms=1_000_000, safe_mode=safe_mode)
        agent = Agent(config, api, None, StateStore(os.path.join(tmp, "state.bin")))
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 1000  # remaining 4400 > 0
        agent.state.lease_remaining_seconds = 0
        agent.state.lease_id = None  # no lease issued yet
        return agent

    def test_safe_mode_no_lease_no_grace_locks(self):
        agent = self._make_agent(safe_mode=True)
        self.assertTrue(agent._safe_mode)
        agent.tick()
        self.assertTrue(agent.locked)

    def test_normal_boot_no_lease_grace_does_not_lock(self):
        agent = self._make_agent(safe_mode=False)
        self.assertFalse(agent._safe_mode)
        agent.tick()
        self.assertFalse(agent.locked)
        self.assertEqual(agent.state.consumed_seconds, 1001)  # metering continues

    def test_safe_mode_with_lease_credit_meters_normally(self):
        agent = self._make_agent(safe_mode=True)
        agent.state.lease_id = 7
        agent.state.lease_remaining_seconds = 1800
        agent.tick()
        self.assertFalse(agent.locked)
        self.assertEqual(agent.state.consumed_seconds, 1001)
        self.assertEqual(agent.state.lease_remaining_seconds, 1799)

    def test_safe_mode_at_zero_locks_like_normal(self):
        agent = self._make_agent(safe_mode=True)
        agent.state.consumed_seconds = 5400  # remaining 0
        agent.tick()
        self.assertTrue(agent.locked)


class TestAgentDisplay(unittest.TestCase):
    """Display state feeds metering: off => no consume, on => consume.
    The display change must not disturb pause/lock counting."""

    def _make_agent(self, display_on):
        import tempfile
        from agent import Agent
        from state import StateStore
        tmp = tempfile.mkdtemp()
        config = {"worker_url": "https://example.workers.dev", "device_id": "win-1",
                  "device_token": "t", "charlie_username": "charlie",
                  "parent_admin_username": "xiaojun",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        api = FakeWinApi(display_on=display_on, username="charlie")
        agent = Agent(config, api, None, StateStore(os.path.join(tmp, "state.bin")))
        agent.state.base_seconds = 5400
        agent.state.consumed_seconds = 1000
        agent.state.lease_remaining_seconds = 1800
        agent.state.lease_id = 1
        import time as _t
        agent._pipe_display_on = display_on
        agent._pipe_display_at = _t.monotonic()
        return agent

    def test_display_off_tick_consumes_nothing(self):
        agent = self._make_agent(display_on=False)
        agent.tick()
        self.assertEqual(agent.state.consumed_seconds, 1000)
        self.assertEqual(agent.state.lease_remaining_seconds, 1800)
        self.assertFalse(agent.locked)

    def test_display_on_tick_consumes_one_second(self):
        agent = self._make_agent(display_on=True)
        agent.tick()
        self.assertEqual(agent.state.consumed_seconds, 1001)
        self.assertEqual(agent.state.lease_remaining_seconds, 1799)

    def test_display_on_plus_paused_consumes_nothing(self):
        agent = self._make_agent(display_on=True)
        agent.state.paused = True
        agent.tick()
        self.assertEqual(agent.state.consumed_seconds, 1000)
        self.assertFalse(agent.locked)

    def test_display_off_at_zero_locks_fail_closed(self):
        # Screen off with no remaining: the machine DOES lock (Win+L does
        # not stop audio; Charlie finds it locked when he wakes the
        # screen). should_lock decides on balance, not on display state —
        # its docstring's "screen-off does not need a lock" line describes
        # the intent, but the code locks on balance and that is the safe
        # (fail-closed) behaviour. What must NOT happen is consumption.
        agent = self._make_agent(display_on=False)
        agent.state.consumed_seconds = 5400  # remaining 0
        agent.tick()
        self.assertEqual(agent.state.consumed_seconds, 5400)
        self.assertTrue(agent.locked)


class TestVersion(unittest.TestCase):
    """APP_VERSION (version.py) is the single source of truth: every
    build must be identifiable on the running app (overlay, installer,
    panel). This batch is 0.9.20."""

    def test_version_is_0_2_3_and_well_formed(self):
        self.assertEqual(APP_VERSION, "0.9.20")
        self.assertTrue(is_valid_version(APP_VERSION))
        self.assertTrue(is_valid_version("0.1.0"))
        self.assertTrue(is_valid_version("10.20.30"))
        self.assertFalse(is_valid_version("0.2"))
        self.assertFalse(is_valid_version("v0.2.0"))
        self.assertFalse(is_valid_version("0.2.0-windows"))
        self.assertFalse(is_valid_version(""))
        self.assertFalse(is_valid_version(None))
        self.assertFalse(is_valid_version(1))

    def test_sync_client_heartbeat_body_includes_version(self):
        # The real SyncClient builds the POST body: agent_version must be
        # in it. Intercept urlopen instead of hitting the network.
        import json
        import urllib.request
        from agent import SyncClient
        captured = {}

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return b'{"ok": true}'

        orig = urllib.request.urlopen
        urllib.request.urlopen = lambda req, timeout=None: (
            captured.update(json.loads(req.data.decode())), FakeResp())[1]
        try:
            SyncClient("https://example.workers.dev", "win-1", "t").heartbeat(
                5, True, 12345, None)
        finally:
            urllib.request.urlopen = orig
        self.assertEqual(captured.get("agent_version"), "0.9.20")
        self.assertEqual(captured.get("device_id"), "win-1")
        self.assertEqual(captured.get("used_seconds"), 5)

    def test_heartbeat_carries_gate_diagnostics(self):
        # v0.9.20: sync() must attach what the metering gates see, so a
        # frozen countdown is diagnosable from the server.
        import tempfile
        from agent import Agent
        from state import StateStore
        captured = {}

        class DiagClient:
            def heartbeat(self, *a, **kw):
                captured.update(kw)
                return {"ok": True, "lease_id": 1,
                        "lease_remaining_seconds": 1800,
                        "consumed_seconds": 0, "locked": False}

        tmp = tempfile.mkdtemp()
        config = {"worker_url": "https://example.workers.dev",
                  "device_id": "win-1", "device_token": "t",
                  "charlie_username": "charl",
                  "parent_admin_username": "xiaoj",
                  "pin_salt_hex": "00" * 16, "pin_hash_hex": "00" * 32}
        api = FakeWinApi(display_on=True, username="charl")
        agent = Agent(config, api, DiagClient(),
                      StateStore(os.path.join(tmp, "state.bin")))
        agent.sync()
        diag = captured.get("diag")
        self.assertIsInstance(diag, dict)
        for key in ("console_username", "session_flags",
                    "workstation_locked", "display_on",
                    "display_report_on", "is_charlie",
                    "charlie_username_setting", "paused",
                    "remaining_seconds"):
            self.assertIn(key, diag)
        self.assertEqual(diag["console_username"], "charl")
        self.assertTrue(diag["is_charlie"])
