"""v0.9.29: countdown box height from requested size, not fixed 84.

Real machine 2026-12-26 (v0.9.28 photo): the hard-coded 300x84
geometry clipped the version label and hid the 熄屏听 / 家长 button
row entirely under DPI scaling. The window must size itself from
winfo_reqheight() and sit right-middle, fully inside the monitor.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from overlay import countdown_position
from version import APP_VERSION

SRC = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "overlay.py")


class CountdownPositionTests(unittest.TestCase):
    def test_right_middle_primary(self):
        # 2560x1440, box 300x120: 16 px from right, vertically centred
        self.assertEqual(
            countdown_position((0, 0, 2560, 1440), 300, 120),
            (2560 - 300 - 16, 720 - 60))

    def test_secondary_monitor_offset(self):
        self.assertEqual(
            countdown_position((2560, 0, 1920, 1080), 300, 120),
            (2560 + 1920 - 300 - 16, 540 - 60))

    def test_negative_origin_monitor(self):
        px, py = countdown_position((-1920, 0, 1920, 1080), 300, 120)
        self.assertEqual((px, py), (-300 - 16, 540 - 60))

    def test_clamped_inside_small_monitor(self):
        # Box taller/wider than the monitor: never off the top/left
        px, py = countdown_position((0, 0, 320, 100), 300, 120)
        self.assertGreaterEqual(px, 0)
        self.assertGreaterEqual(py, 0)
        self.assertLessEqual(px + 300, 320 + 300)  # sanity, no crash

    def test_tall_box_fully_inside(self):
        px, py = countdown_position((0, 0, 1920, 1080), 300, 200)
        self.assertGreaterEqual(py, 0)
        self.assertLessEqual(py + 200, 1080)


class CountdownSizingSourceTests(unittest.TestCase):
    def test_no_fixed_height_geometry(self):
        with open(SRC, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('geometry(f"300x84', src)
        self.assertIn("winfo_reqheight()", src)
        self.assertIn("countdown_position(work, req_w, req_h)", src)

    def test_version(self):
        self.assertEqual(APP_VERSION, "0.9.52")


if __name__ == "__main__":
    unittest.main()
