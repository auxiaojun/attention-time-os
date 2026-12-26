"""v0.9.27: sync loop fixed cadence + one short-backoff retry.

Emergency reset could take ~1 minute to land because the old loop
slept a full 15 s AFTER each heartbeat (10 s timeout) and never
retried a transient failure until the next cycle.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent as agent_module
from agent import Agent, next_sync_deadline
from version import APP_VERSION


class FakeStop:
    def __init__(self, stop_on_wait=False):
        self.waits = []
        self.stop_on_wait = stop_on_wait

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.stop_on_wait

    def is_set(self):
        return False


def bare_agent(sync_results, stop=None):
    obj = Agent.__new__(Agent)
    obj._stop = stop or FakeStop()
    calls = []

    def fake_sync():
        calls.append(1)
        result = sync_results[len(calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    obj.sync = fake_sync
    return obj, calls


class TestNextSyncDeadline(unittest.TestCase):
    def test_elapsed_time_is_deducted(self):
        # Beat at t=100, heartbeat took until t=103: next beat is the
        # fixed t=115, not 103+15.
        self.assertEqual(next_sync_deadline(100.0, 103.0), 115.0)

    def test_fast_heartbeat_keeps_cadence(self):
        self.assertEqual(next_sync_deadline(100.0, 100.2), 115.0)

    def test_missed_beats_skipped_not_burst(self):
        # Timeout (10 s) + retry delay + retry timeout overran past
        # t=115: next attempt waits for t=130, no immediate burst.
        self.assertEqual(next_sync_deadline(100.0, 122.5), 130.0)
        self.assertEqual(next_sync_deadline(100.0, 200.0), 205.0)

    def test_retry_delay_is_short_backoff(self):
        self.assertGreaterEqual(agent_module.SYNC_RETRY_DELAY_SECONDS, 2)
        self.assertLessEqual(agent_module.SYNC_RETRY_DELAY_SECONDS, 3)


class TestSyncWithRetry(unittest.TestCase):
    def test_success_no_retry(self):
        obj, calls = bare_agent([True])
        obj._sync_with_retry()
        self.assertEqual(len(calls), 1)
        self.assertEqual(obj._stop.waits, [])

    def test_failure_retries_once_after_short_delay(self):
        obj, calls = bare_agent([False, True])
        obj._sync_with_retry()
        self.assertEqual(len(calls), 2)
        self.assertEqual(obj._stop.waits,
                         [agent_module.SYNC_RETRY_DELAY_SECONDS])

    def test_double_failure_stops_after_one_retry(self):
        obj, calls = bare_agent([False, False, True])
        obj._sync_with_retry()
        self.assertEqual(len(calls), 2)

    def test_exception_counts_as_failure(self):
        obj, calls = bare_agent([OSError("timeout"), True])
        obj._sync_with_retry()
        self.assertEqual(len(calls), 2)

    def test_stop_during_backoff_skips_retry(self):
        obj, calls = bare_agent([False, True],
                                stop=FakeStop(stop_on_wait=True))
        obj._sync_with_retry()
        self.assertEqual(len(calls), 1)

    def test_version(self):
        self.assertEqual(APP_VERSION, "0.9.27")


if __name__ == "__main__":
    unittest.main()
