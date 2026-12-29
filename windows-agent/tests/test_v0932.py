"""v0.9.32: list_monitor_infos_detail + ov_monitor_err + rect pos."""
import ctypes
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import winapi  # noqa: E402
from version import APP_VERSION  # noqa: E402

SRC = os.path.join(os.path.dirname(__file__), "..")


def _src(n):
    with open(os.path.join(SRC, n), encoding="utf-8") as f:
        return f.read()


class FakeFunc:
    def __init__(self, impl):
        self._impl = impl
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        return self._impl(*args)


def _fake(rects=((0, 0, 2560, 1440),), enum_ok=True, info_ok=True):
    def enum(_hdc, _lprc, cb, _lparam):
        if not enum_ok:
            return False
        for i, (x, y, w, h) in enumerate(rects):
            r = winapi._WIN_RECT(x, y, x + w, y + h)
            cb(0x1000 + i, None, ctypes.byref(r), 0)
        return True

    def get_info(hmon, mi_ptr):
        if not info_ok:
            return False
        i = int(hmon) - 0x1000
        x, y, w, h = rects[i]
        mi = mi_ptr._obj
        mi.rcMonitor.left, mi.rcMonitor.top = x, y
        mi.rcMonitor.right, mi.rcMonitor.bottom = x + w, y + h
        mi.rcWork.left, mi.rcWork.top = x, y
        mi.rcWork.right, mi.rcWork.bottom = x + w, y + h - 40
        mi.dwFlags = 1 if i == 0 else 0
        return True

    return types.SimpleNamespace(
        user32=types.SimpleNamespace(
            EnumDisplayMonitors=FakeFunc(enum),
            GetMonitorInfoW=FakeFunc(get_info)),
        kernel32=types.SimpleNamespace(GetLastError=FakeFunc(lambda: 31)),
        dxva2=types.SimpleNamespace(),
    )


class DetailCase(unittest.TestCase):
    def setUp(self):
        self._saved = (winapi._WIN_MONITOR_TYPES_READY, winapi._WIN_RECT,
                       winapi._WIN_PHYSICAL_MONITOR,
                       winapi._WIN_MONITOR_ENUM_PROC,
                       winapi._WIN_MONITOR_INFO)
        winapi._WIN_MONITOR_TYPES_READY = False
        winapi._WIN_RECT = None
        winapi._WIN_PHYSICAL_MONITOR = None
        winapi._WIN_MONITOR_ENUM_PROC = None
        winapi._WIN_MONITOR_INFO = None

    def tearDown(self):
        (winapi._WIN_MONITOR_TYPES_READY, winapi._WIN_RECT,
         winapi._WIN_PHYSICAL_MONITOR, winapi._WIN_MONITOR_ENUM_PROC,
         winapi._WIN_MONITOR_INFO) = self._saved

    def run_fake(self, fake, fn):
        with mock.patch.object(ctypes, "windll", fake, create=True), \
                mock.patch.object(winapi.os, "name", "nt"):
            return fn()


class TestDetail(DetailCase):
    def test_version(self):
        self.assertEqual(APP_VERSION, "0.9.33")

    def test_success_err_empty(self):
        infos, err = self.run_fake(_fake(), winapi.list_monitor_infos_detail)
        self.assertEqual(err, "")
        self.assertEqual(infos, [{"monitor": (0, 0, 2560, 1440),
                                  "work": (0, 0, 2560, 1400),
                                  "primary": True}])

    def test_enum_fail_reports_last_error(self):
        infos, err = self.run_fake(_fake(enum_ok=False),
                                   winapi.list_monitor_infos_detail)
        self.assertEqual((infos, err), ([], "enum_fail:31"))

    def test_zero_monitors(self):
        infos, err = self.run_fake(_fake(rects=()),
                                   winapi.list_monitor_infos_detail)
        self.assertEqual((infos, err), ([], "zero_monitors"))

    def test_get_info_all_fail_is_zero_monitors(self):
        infos, err = self.run_fake(_fake(info_ok=False),
                                   winapi.list_monitor_infos_detail)
        self.assertEqual((infos, err), ([], "zero_monitors"))

    def test_off_windows(self):
        if os.name != "nt":
            self.assertEqual(winapi.list_monitor_infos_detail(),
                             ([], "non_nt"))
            self.assertEqual(winapi.list_monitor_infos(), [])

    def test_wrapper_matches_detail(self):
        fake = _fake(rects=((0, 0, 2560, 1440), (-1920, 0, 1920, 1080)))
        self.assertEqual(self.run_fake(fake, winapi.list_monitor_infos),
                         self.run_fake(fake,
                                       winapi.list_monitor_infos_detail)[0])


class TestCountdownPositionRect(unittest.TestCase):
    def test_right_middle(self):
        self.assertEqual(
            winapi.countdown_position_rect((0, 0, 2560, 1400), 300, 120),
            (2560 - 300 - 16, (1400 - 120) // 2))

    def test_negative_coords(self):
        px, py = winapi.countdown_position_rect((-1920, 0, 1920, 1040),
                                                300, 120)
        self.assertEqual((px, py), (-316, 460))

    def test_clamped_oversize(self):
        self.assertEqual(
            winapi.countdown_position_rect((100, 50, 320, 100), 400, 200),
            (100, 50))

    def test_custom_margin(self):
        self.assertEqual(
            winapi.countdown_position_rect((0, 0, 1920, 1040), 300, 120, 0),
            (1620, 460))

    def test_place_uses_rect_helper(self):
        self.assertIn("countdown_position_rect(work_rect, w, h, margin_px)",
                      _src("winapi.py"))


class TestMonitorErrPassthrough(unittest.TestCase):
    def test_agent_whitelist(self):
        self.assertIn('"ov_monitor_err"', _src("agent.py"))

    def test_overlay_writes_diag(self):
        s = _src("overlay.py")
        self.assertIn("list_monitor_infos_detail()", s)
        self.assertIn("ov_monitor_err=", s)


if __name__ == "__main__":
    unittest.main()
