"""v0.9.52 (based on v0.9.33): foreground-app upload fix.

Root causes addressed, both in the read-only reporting path only:
1. Every logged-on session's overlay wrote the shared ov_diag.json
   foreground fields every 5 s; the parent's background session
   overwrote Charlie's app/title with empty/lock-screen values.
   Only the console-foreground session may write now.
2. foreground_window_info() swallowed every failure as ("","") and
   OpenProcess had no HANDLE restype (64-bit handle truncated).
   Detail variant returns an err code the panel can show.
(The third cause, Worker diag 2000-char whole-packet discard, was
fixed server-side: limit is 8192 with priority-key retention.)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from overlay_host import should_write_fg_diag
from version import APP_VERSION
from winapi import foreground_window_info, foreground_window_info_detail


class _Watcher:
    def __init__(self, fg):
        self._fg = fg

    def _is_foreground_session(self):
        return self._fg


class _BrokenWatcher:
    def _is_foreground_session(self):
        raise RuntimeError("boom")


class TestFgDiagGate(unittest.TestCase):
    def test_version(self):
        self.assertEqual(APP_VERSION, "0.9.52")

    def test_foreground_session_writes(self):
        self.assertTrue(should_write_fg_diag(_Watcher(True)))

    def test_background_session_does_not_write(self):
        # The actual bug: parent background session overwriting
        # Charlie's foreground app in the shared diag file.
        self.assertFalse(should_write_fg_diag(_Watcher(False)))

    def test_no_watcher_fail_open(self):
        self.assertTrue(should_write_fg_diag(None))

    def test_broken_watcher_fail_open(self):
        self.assertTrue(should_write_fg_diag(_BrokenWatcher()))


class TestFgDetail(unittest.TestCase):
    def test_detail_shape(self):
        app, title, err = foreground_window_info_detail()
        self.assertIsInstance(app, str)
        self.assertIsInstance(title, str)
        self.assertIsInstance(err, str)
        if os.name != "nt":
            self.assertEqual((app, title, err), ("", "", "non_nt"))

    def test_legacy_wrapper_matches_detail(self):
        app, title, _err = foreground_window_info_detail()
        self.assertEqual(foreground_window_info(), (app, title))


if __name__ == "__main__":
    unittest.main()
