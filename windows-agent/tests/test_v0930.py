"""v0.9.31: countdown dual-monitor / DPI rebuild (Antigravity plan).

Root causes fixed: per-monitor DPI awareness with Tk 8.6 (no
WM_DPICHANGED, global tk scaling) clipped the box; WxH locked into
geometry froze size at the creating monitor; no display-change
rebuild; single-monitor branch discarded the real offset; rcMonitor
instead of rcWork. Linux-runnable with mocked Tk.
"""
import os
import re
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import overlay
import overlay_host
import winapi
from overlay import _countdown_text, countdown_position
from version import APP_VERSION

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


def _mock_tk(req_w=300, req_h=120):
    tk_mock = mock.MagicMock()
    tk_mock.Tk.return_value.winfo_screenwidth.return_value = 1920
    tk_mock.Tk.return_value.winfo_screenheight.return_value = 1080
    top = tk_mock.Toplevel.return_value
    top.winfo_reqwidth.return_value = req_w
    top.winfo_reqheight.return_value = req_h
    top.winfo_x.return_value = 0
    top.winfo_y.return_value = 0
    top.winfo_width.return_value = req_w
    top.winfo_height.return_value = req_h
    return tk_mock


def _info(mon, work=None, primary=False):
    return {"monitor": mon, "work": work or mon, "primary": primary}


class TestCountdownPosition(unittest.TestCase):
    def test_negative_coordinate_secondary(self):
        px, py = countdown_position((-1920, 0, 1920, 1040), 300, 120)
        self.assertEqual((px, py), (-316, 460))
        self.assertGreaterEqual(px, -1920)
        self.assertLessEqual(px + 300, 0)

    def test_offset_single_monitor(self):
        px, py = countdown_position((2560, 0, 1920, 1040), 300, 120)
        self.assertEqual((px, py), (2560 + 1920 - 316, 460))

    def test_oversized_box_clamped(self):
        px, py = countdown_position((100, 50, 320, 100), 400, 200)
        self.assertEqual(px, 100)
        self.assertEqual(py, 50)


class TestMonitorLayoutSignature(unittest.TestCase):
    def test_order_independent(self):
        a = [_info((0, 0, 1920, 1080), primary=True),
             _info((1920, 0, 2560, 1440))]
        self.assertEqual(winapi.monitor_layout_signature(a),
                         winapi.monitor_layout_signature(list(reversed(a))))

    def test_any_change_changes_signature(self):
        base = [_info((0, 0, 1920, 1080), (0, 0, 1920, 1040), True)]
        sig = winapi.monitor_layout_signature(base)
        for changed in (
                [_info((0, 0, 2560, 1440), (0, 0, 1920, 1040), True)],
                [_info((0, 0, 1920, 1080), (0, 0, 1920, 1000), True)],
                [_info((0, 0, 1920, 1080), (0, 0, 1920, 1040), False)],
                base + [_info((1920, 0, 1920, 1080))]):
            self.assertNotEqual(winapi.monitor_layout_signature(changed), sig)

    def test_empty_off_windows(self):
        self.assertIsInstance(winapi.list_monitor_infos(), list)
        self.assertEqual(winapi.monitor_layout_signature([]), ())


class TestCountdownRebuild(unittest.TestCase):
    def _make(self, infos, tk_mock=None):
        tk_mock = tk_mock or _mock_tk()
        with mock.patch.object(overlay, "tk", tk_mock), \
                mock.patch.object(overlay, "list_monitor_infos_detail",
                                  return_value=(infos, "")), \
                mock.patch.object(overlay, "_write_ov_diag") as diag:
            ov = overlay.CountdownOverlay(lambda: None, lambda: None)
        return ov, tk_mock, diag

    def test_geometry_never_contains_wxh(self):
        infos = [_info((0, 0, 1920, 1080), (0, 0, 1920, 1040), True),
                 _info((-1920, 0, 1920, 1080), (-1920, 0, 1920, 1040))]
        _ov, tk_mock, _diag = self._make(infos)
        geoms = [c.args[0] for c in
                 tk_mock.Toplevel.return_value.geometry.call_args_list]
        self.assertEqual(len(geoms), 2)
        for g in geoms:
            self.assertRegex(g, r"^[+-]\d+[+-]\d+$")
            self.assertNotIn("x", g)
        self.assertIn("+1604+460", geoms)
        self.assertIn("-316+460", geoms)

    def test_root_always_withdrawn_single_offset_monitor(self):
        # Single active monitor at x=2560: real work rect used,
        # root hidden, window is a Toplevel (not root).
        infos = [_info((2560, 0, 1920, 1080), (2560, 0, 1920, 1040), True)]
        ov, tk_mock, _diag = self._make(infos)
        tk_mock.Tk.return_value.withdraw.assert_called()
        self.assertEqual(tk_mock.Toplevel.call_count, 1)
        geoms = [c.args[0] for c in
                 tk_mock.Toplevel.return_value.geometry.call_args_list]
        self.assertEqual(geoms, ["+4164+460"])
        self.assertEqual(ov._countdown_windows[0][1], (2560, 0, 1920, 1040))

    def test_empty_infos_transition_keeps_windows(self):
        infos = [_info((0, 0, 1920, 1080), primary=True)]
        ov, tk_mock, _diag = self._make(infos)
        before = list(ov._countdown_windows)
        with mock.patch.object(overlay, "tk", tk_mock), \
                mock.patch.object(overlay, "list_monitor_infos_detail",
                                  return_value=([], "zero_monitors")):
            self.assertFalse(ov.rebuild_countdown_windows(reason="hotplug"))
        self.assertEqual(ov._countdown_windows, before)
        tk_mock.Toplevel.return_value.destroy.assert_not_called()

    def test_rebuild_keeps_current_text(self):
        infos = [_info((0, 0, 1920, 1080), primary=True)]
        ov, tk_mock, _diag = self._make(infos)
        ov._unknown = False
        ov._remaining = 1500
        ov._paused = False
        ov._parent_mode = False
        tk_mock.Label.reset_mock()
        with mock.patch.object(overlay, "tk", tk_mock), \
                mock.patch.object(overlay, "list_monitor_infos_detail",
                                  return_value=(infos, "")), \
                mock.patch.object(overlay, "_write_ov_diag"):
            self.assertTrue(ov.rebuild_countdown_windows(reason="test"))
        texts = [c.kwargs.get("text") for c in tk_mock.Label.call_args_list]
        self.assertIn("剩余 25:00", texts)
        self.assertNotIn("剩余 --:--", texts)

    def test_request_rebuild_debounce_merges(self):
        infos = [_info((0, 0, 1920, 1080), primary=True)]
        ov, tk_mock, _diag = self._make(infos)
        ov.request_rebuild("wm_displaychange")
        ov.request_rebuild("wm_workarea")
        ov.request_rebuild("layout_sig")
        # Not due yet: no rebuild.
        self.assertFalse(ov.process_pending_rebuild())
        count_before = ov._rebuild_count
        ov._rebuild_due_at = time.monotonic() - 1
        with mock.patch.object(overlay, "tk", tk_mock), \
                mock.patch.object(overlay, "list_monitor_infos_detail",
                                  return_value=(infos, "")), \
                mock.patch.object(overlay, "_write_ov_diag"):
            self.assertTrue(ov.process_pending_rebuild())
        self.assertEqual(ov._rebuild_count, count_before + 1)
        self.assertFalse(ov._rebuild_pending)

    def test_diag_geometry_written(self):
        infos = [_info((0, 0, 1920, 1080), (0, 0, 1920, 1040), True)]
        _ov, _tk, diag = self._make(infos)
        kwargs = diag.call_args.kwargs
        self.assertIn("ov_placement_err", kwargs)
        self.assertIn("ov_monitor_infos", kwargs)
        self.assertIn("ov_countdown_geoms", kwargs)
        self.assertEqual(kwargs["ov_last_rebuild_reason"], "init")
        self.assertEqual(kwargs["ov_rebuild_count"], 1)

    def test_countdown_text_states(self):
        self.assertEqual(_countdown_text(True, 0, False, False),
                         "剩余 --:--")
        self.assertEqual(_countdown_text(False, 5714, False, True),
                         "家长模式 1:35:14")
        self.assertEqual(_countdown_text(False, 600, True, False),
                         "已暂停 10:00")
        self.assertEqual(_countdown_text(False, 600, False, False),
                         "剩余 10:00")


class TestPollOnceLayoutSignature(unittest.TestCase):
    def test_signature_change_requests_rebuild(self):
        ov = mock.MagicMock()
        ov._countdown_sig = (("old",),)
        ov.lock_shown = False
        ov.cover_shown = False
        sig = (((0, 0, 1920, 1080), (0, 0, 1920, 1040), True),)
        with mock.patch("winapi.monitor_layout_signature",
                        return_value=sig):
            overlay_host.poll_once(
                ov, status_path="/nonexistent/status.json",
                lock_path="/nonexistent/lock.json", now_mono_ms=0)
        ov.request_rebuild.assert_called_once_with("layout_sig")

    def test_same_signature_no_rebuild(self):
        ov = mock.MagicMock()
        sig = (((0, 0, 1920, 1080), (0, 0, 1920, 1040), True),)
        ov._countdown_sig = sig
        ov.lock_shown = False
        ov.cover_shown = False
        with mock.patch("winapi.monitor_layout_signature",
                        return_value=sig):
            overlay_host.poll_once(
                ov, status_path="/nonexistent/status.json",
                lock_path="/nonexistent/lock.json", now_mono_ms=0)
        ov.request_rebuild.assert_not_called()


class TestSourceContract(unittest.TestCase):
    def test_dpi_system_aware(self):
        src = _src("overlay_host.py")
        self.assertIn("SetProcessDpiAwareness(1)", src)
        self.assertNotIn("SetProcessDpiAwareness(2)", src)
        self.assertIn("on_display_change", src)
        self.assertIn("process_pending_rebuild", src)

    def test_watcher_messages_and_top_level_window(self):
        src = _src("overlay.py")
        self.assertIn("WM_DISPLAYCHANGE = 0x007E", src)
        self.assertIn("WM_SETTINGCHANGE = 0x001A", src)
        self.assertIn("SPI_SETWORKAREA = 0x002F", src)
        self.assertIn('cb("wm_displaychange")', src)
        self.assertIn('cb("wm_workarea")', src)
        self.assertIn('cb("display_wake")', src)
        self.assertNotIn("HWND(-3)", src)  # message-only: no broadcasts

    def test_no_fixed_wxh_in_countdown_reminder_warn(self):
        src = _src("overlay.py")
        self.assertNotIn('geometry(f"360x110', src)
        self.assertNotIn('geometry("320x120', src)
        self.assertIn("width=14", src)
        self.assertIn('request_rebuild("cover_dismiss")', src)

    def test_winapi_monitor_infos(self):
        src = _src("winapi.py")
        self.assertIn("def list_monitor_infos()", src)
        self.assertIn("def monitor_layout_signature(", src)
        self.assertIn("GetMonitorInfoW", src)
        self.assertIn("MONITORINFOF_PRIMARY", src)
        # list_monitor_rects kept for black cover / DDC paths.
        self.assertIn("def list_monitor_rects()", src)

    def test_version(self):
        self.assertEqual(APP_VERSION, "0.9.32")


if __name__ == "__main__":
    unittest.main()
