"""v0.9.25: Dell DDC luminance default + module-level monitor types.

Linux-runnable: a fake ctypes.windll is injected so the real
_ensure_monitor_win32/_bind_dxva2/set_monitors_power_ddc_detail code
paths execute against scripted user32/dxva2/kernel32 doubles.
"""
import ctypes
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import overlay  # noqa: E402
import winapi  # noqa: E402
from version import APP_VERSION  # noqa: E402


class FakeFunc:
    """Callable Win32 double that accepts restype/argtypes assignment."""

    def __init__(self, impl):
        self._impl = impl
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        return self._impl(*args)


class FakeWin32:
    """One Dell-like physical monitor behind one HMONITOR."""

    def __init__(self, vcp_values=None, rects=((0, 0, 2560, 1440),),
                 set_ok=True, get_ok=True):
        self.vcp_values = dict(vcp_values or {0x10: 80, 0x12: 75})
        self.rects = list(rects)
        self.set_ok = set_ok
        self.get_ok = get_ok
        self.set_calls = []      # (vcp_code, value)
        self.get_calls = []      # vcp_code
        self.dxva_calls = 0
        self.enum_calls = 0

        def enum_display_monitors(_hdc, _lprc, cb, _lparam):
            self.enum_calls += 1
            for i, (x, y, w, h) in enumerate(self.rects):
                r = winapi._WIN_RECT(x, y, x + w, y + h)
                cb(0x1000 + i, None, ctypes.byref(r), 0)
            return True

        def get_number(_hmon, count_ptr):
            self.dxva_calls += 1
            count_ptr._obj.value = 1
            return True

        def get_physical(_hmon, _count, arr):
            self.dxva_calls += 1
            arr[0].hPhysicalMonitor = 0xBEEF
            arr[0].szPhysicalMonitorDescription = "Dell S2725DC (USB-C)"
            return True

        def set_vcp(_hpm, code, value):
            self.dxva_calls += 1
            self.set_calls.append((int(code), int(value)))
            return self.set_ok

        def get_vcp(_hpm, code, _type, cur_ptr, max_ptr):
            self.dxva_calls += 1
            self.get_calls.append(int(code))
            if not self.get_ok:
                return False
            cur_ptr._obj.value = self.vcp_values.get(int(code), 0)
            max_ptr._obj.value = 100
            return True

        def destroy(_count, _arr):
            self.dxva_calls += 1
            return True

        def get_monitor_info(hmon, mi_ptr):
            i = int(hmon) - 0x1000
            if not (0 <= i < len(self.rects)):
                return False
            x, y, w, h = self.rects[i]
            mi = mi_ptr._obj
            mi.rcMonitor.left, mi.rcMonitor.top = x, y
            mi.rcMonitor.right, mi.rcMonitor.bottom = x + w, y + h
            mi.rcWork.left, mi.rcWork.top = x, y
            mi.rcWork.right, mi.rcWork.bottom = x + w, y + h - 40
            mi.dwFlags = 1 if i == 0 else 0  # MONITORINFOF_PRIMARY
            return True

        self.windll = types.SimpleNamespace(
            user32=types.SimpleNamespace(
                EnumDisplayMonitors=FakeFunc(enum_display_monitors),
                GetMonitorInfoW=FakeFunc(get_monitor_info)),
            kernel32=types.SimpleNamespace(
                GetLastError=FakeFunc(lambda: 31)),
            dxva2=types.SimpleNamespace(
                GetNumberOfPhysicalMonitorsFromHMONITOR=FakeFunc(get_number),
                GetPhysicalMonitorsFromHMONITOR=FakeFunc(get_physical),
                SetVCPFeature=FakeFunc(set_vcp),
                GetVCPFeatureAndVCPFeatureReply=FakeFunc(get_vcp),
                DestroyPhysicalMonitors=FakeFunc(destroy)),
        )


class FakeWin32Case(unittest.TestCase):
    def setUp(self):
        self._saved_globals = (winapi._WIN_MONITOR_TYPES_READY,
                               winapi._WIN_RECT,
                               winapi._WIN_PHYSICAL_MONITOR,
                               winapi._WIN_MONITOR_ENUM_PROC,
                               winapi._WIN_MONITOR_INFO)
        winapi._WIN_MONITOR_TYPES_READY = False
        winapi._WIN_RECT = None
        winapi._WIN_PHYSICAL_MONITOR = None
        winapi._WIN_MONITOR_ENUM_PROC = None
        winapi._WIN_MONITOR_INFO = None
        self.sleeps = []

    def tearDown(self):
        (winapi._WIN_MONITOR_TYPES_READY, winapi._WIN_RECT,
         winapi._WIN_PHYSICAL_MONITOR,
         winapi._WIN_MONITOR_ENUM_PROC,
         winapi._WIN_MONITOR_INFO) = self._saved_globals

    def run_fake(self, fake, fn):
        with mock.patch.object(ctypes, "windll", fake.windll, create=True), \
                mock.patch.object(winapi.os, "name", "nt"), \
                mock.patch.object(winapi._time, "sleep",
                                  lambda s: self.sleeps.append(s)):
            return fn()


class TestMonitorEnumTypes(FakeWin32Case):
    def test_ensure_binds_once_same_objects(self):
        fake = FakeWin32()
        with mock.patch.object(ctypes, "windll", fake.windll, create=True):
            winapi._ensure_monitor_win32()
            rect1, proc1 = winapi._WIN_RECT, winapi._WIN_MONITOR_ENUM_PROC
            winapi._ensure_monitor_win32()
            self.assertIs(winapi._WIN_RECT, rect1)
            self.assertIs(winapi._WIN_MONITOR_ENUM_PROC, proc1)
            self.assertEqual(
                fake.windll.user32.EnumDisplayMonitors.argtypes[2], proc1)

    def test_rects_and_count_survive_ddc_call(self):
        # Regression: v0.9.22 DDC call poisoned EnumDisplayMonitors
        # argtypes with local types -> list_monitor_rects() == [].
        fake = FakeWin32(rects=((0, 0, 2560, 1440), (2560, 0, 1920, 1080)))

        def go():
            done, detail, _ = winapi.set_monitors_power_ddc_detail(
                False, ddc_mode="luminance")
            rects = winapi.list_monitor_rects()
            api = object.__new__(winapi.WinApi)
            api._is_windows = True
            return done, detail, rects, api.count_monitors()

        done, detail, rects, count = self.run_fake(fake, go)
        self.assertEqual(done, 2)
        self.assertIn("luminance:ok", detail)
        self.assertEqual(rects, [(0, 0, 2560, 1440), (2560, 0, 1920, 1080)])
        self.assertEqual(count, 2)

    def test_list_monitor_infos_work_and_primary(self):
        # v0.9.31: rcWork (taskbar excluded) + primary flag via
        # GetMonitorInfoW, module-level MONITORINFO type.
        fake = FakeWin32(rects=((0, 0, 2560, 1440), (-1920, 0, 1920, 1080)))
        infos = self.run_fake(fake, winapi.list_monitor_infos)
        self.assertEqual(infos, [
            {"monitor": (0, 0, 2560, 1440), "work": (0, 0, 2560, 1400),
             "primary": True},
            {"monitor": (-1920, 0, 1920, 1080),
             "work": (-1920, 0, 1920, 1040), "primary": False},
        ])
        self.assertEqual(
            winapi.monitor_layout_signature(infos),
            winapi.monitor_layout_signature(list(reversed(infos))))


class TestDdcModes(FakeWin32Case):
    def test_luminance_off_reads_then_zero_never_power(self):
        fake = FakeWin32(vcp_values={0x10: 80})
        done, detail, saved = self.run_fake(
            fake, lambda: winapi.set_monitors_power_ddc_detail(
                False, ddc_mode="luminance"))
        self.assertEqual(done, 1)
        self.assertEqual(detail, "Dell S2725DC (USB-C):luminance:ok")
        self.assertEqual(fake.get_calls, [0x10])
        self.assertEqual(fake.set_calls, [(0x10, 0)])
        self.assertNotIn(0xD6, [c for c, _ in fake.set_calls])
        self.assertEqual(list(saved.values()), [80])
        self.assertEqual(self.sleeps, [0.08])  # read->write gap

    def test_luminance_is_default_and_wrapper_default(self):
        fake = FakeWin32()
        done, detail, _ = self.run_fake(
            fake, lambda: winapi.set_monitors_power_ddc_detail(False))
        self.assertEqual((done, fake.set_calls), (1, [(0x10, 0)]))
        fake2 = FakeWin32()
        n = self.run_fake(fake2, lambda: winapi.set_monitors_power_ddc(True))
        self.assertEqual((n, fake2.set_calls), (1, [(0x10, 70)]))

    def test_luminance_restore_saved_and_zero_fallback(self):
        fake = FakeWin32()
        key = "0:0:Dell S2725DC (USB-C)"
        self.run_fake(fake, lambda: winapi.set_monitors_power_ddc_detail(
            True, ddc_mode="luminance", saved_luminance={key: 80}))
        self.assertEqual(fake.set_calls, [(0x10, 80)])
        fake2 = FakeWin32()
        self.run_fake(fake2, lambda: winapi.set_monitors_power_ddc_detail(
            True, ddc_mode="luminance", saved_luminance={key: 0}))
        self.assertEqual(fake2.set_calls, [(0x10, 70)])  # never restore 0

    def test_read_zero_or_failure_not_saved(self):
        for fake in (FakeWin32(vcp_values={0x10: 0}),
                     FakeWin32(get_ok=False)):
            _done, _detail, saved = self.run_fake(
                fake, lambda: winapi.set_monitors_power_ddc_detail(
                    False, ddc_mode="luminance"))
            self.assertEqual(saved, {})
            self.assertEqual(fake.set_calls, [(0x10, 0)])

    def test_luminance_contrast_codes_and_gaps(self):
        fake = FakeWin32(vcp_values={0x10: 80, 0x12: 60})
        done, detail, saved = self.run_fake(
            fake, lambda: winapi.set_monitors_power_ddc_detail(
                False, ddc_mode="luminance_contrast"))
        self.assertEqual(done, 1)
        self.assertIn("luminance_contrast:ok", detail)
        self.assertEqual(fake.get_calls, [0x10, 0x12])
        self.assertEqual(fake.set_calls, [(0x10, 0), (0x12, 0)])
        self.assertGreaterEqual(len(self.sleeps), 2)
        self.assertTrue(all(s == 0.08 for s in self.sleeps))
        self.assertEqual(sorted(saved.values()), [60, 80])
        # restore uses both saved values
        fake2 = FakeWin32()
        self.run_fake(fake2, lambda: winapi.set_monitors_power_ddc_detail(
            True, ddc_mode="luminance_contrast", saved_luminance=saved))
        self.assertEqual(fake2.set_calls, [(0x10, 80), (0x12, 60)])

    def test_none_mode_zero_dxva_calls(self):
        fake = FakeWin32()
        done, detail, saved = self.run_fake(
            fake, lambda: winapi.set_monitors_power_ddc_detail(
                False, ddc_mode="none", saved_luminance={"k": 1}))
        self.assertEqual((done, detail, saved), (0, "mode:none", {"k": 1}))
        self.assertEqual(fake.dxva_calls, 0)
        self.assertEqual(fake.enum_calls, 0)

    def test_power_only_when_explicit_and_unknown_falls_back(self):
        fake = FakeWin32()
        self.run_fake(fake, lambda: winapi.set_monitors_power_ddc_detail(
            False, ddc_mode="power"))
        self.assertEqual(fake.set_calls, [(0xD6, 4)])
        fake2 = FakeWin32()
        self.run_fake(fake2, lambda: winapi.set_monitors_power_ddc_detail(
            False, ddc_mode="typo-mode"))
        self.assertEqual(fake2.set_calls, [(0x10, 0)])  # never 0xD6 on typo
        fake3 = FakeWin32()
        self.run_fake(fake3, lambda: winapi.set_monitors_power_ddc_detail(
            False, use_luminance=False))  # legacy compat derivation
        self.assertEqual(fake3.set_calls, [(0xD6, 4)])

    def test_set_failure_reports_err31(self):
        fake = FakeWin32(set_ok=False)
        done, detail, saved = self.run_fake(
            fake, lambda: winapi.set_monitors_power_ddc_detail(
                False, ddc_mode="luminance"))
        self.assertEqual(done, 0)
        self.assertIn("err=31", detail)
        self.assertEqual(list(saved.values()), [80])  # saved kept for heal


def make_watcher(ddc_mode="luminance"):
    w = object.__new__(overlay.DisplayPowerWatcher)
    w._saved_brightness = 80
    w._saved_ddc_luminance = {"0:0:Dell": 80}
    w._ddc_off_succeeded = True
    w._power_gen = 0
    w._power_lock = threading.Lock()
    w.DDC_MODE = ddc_mode
    return w


def run_power_save(w, save, ddc_impl, bri_impl=None):
    w._panel_brightness_detail = bri_impl or (
        lambda v=None: (80, "") if v is None else (0, ""))
    with mock.patch.object(overlay, "set_monitors_power_ddc_detail", ddc_impl), \
            mock.patch.object(overlay, "_write_ov_diag"), \
            mock.patch.object(overlay, "_save_power_restore") as save_mock, \
            mock.patch.object(overlay, "_clear_power_restore") as clear_mock, \
            mock.patch.object(overlay, "list_monitor_rects", return_value=[]), \
            mock.patch.object(overlay.time, "sleep", lambda s: None), \
            mock.patch.object(
                overlay.threading, "Thread",
                lambda target, **kw: mock.MagicMock(start=target)):
        w._power_save(save)
    return save_mock, clear_mock


class TestPowerRestoreCleanup(unittest.TestCase):
    def test_ddc_restore_fail_keeps_restore_file(self):
        w = make_watcher()
        calls = []

        def ddc(on, **kw):
            calls.append(kw)
            return 0, "err=31", {}

        _save, clear = run_power_save(w, False, ddc)
        clear.assert_not_called()  # bri ok but DDC failed: do not delete
        self.assertEqual(len(calls), 3)  # 0 / 0.5 / 1.5 retries
        self.assertTrue(all(c.get("ddc_mode") == "luminance" for c in calls))

    def test_ddc_restore_ok_clears_restore_file(self):
        w = make_watcher()
        _save, clear = run_power_save(
            w, False, lambda on, **kw: (1, "ok", {}))
        clear.assert_called_once()
        self.assertFalse(w._ddc_off_succeeded)

    def test_none_mode_skips_ddc_and_clears(self):
        w = make_watcher(ddc_mode="none")
        calls = []
        _save, clear = run_power_save(
            w, False, lambda on, **kw: calls.append(kw) or (0, "x", {}))
        self.assertEqual(calls, [])
        clear.assert_called_once()

    def test_save_persists_mode_and_ddc_off(self):
        w = make_watcher()
        w._saved_ddc_luminance = {}
        save_mock, _clear = run_power_save(
            w, True, lambda on, **kw: (1, "luminance:ok", {"k": 80}))
        self.assertTrue(w._ddc_off_succeeded)
        last = save_mock.call_args_list[-1]
        self.assertEqual(last.args[1], True)  # ddc_off persisted
        self.assertEqual(last.kwargs.get("ddc_mode"), "luminance")

    def test_expired_restore_file_cleaned(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(overlay, "_program_data_dir",
                                   return_value=d):
                overlay._save_power_restore(80, True, {"k": 80},
                                            ddc_mode="luminance_contrast")
                data = overlay._load_power_restore()
                self.assertEqual(data["ddc_mode"], "luminance_contrast")
                path = overlay._power_restore_path()
                stale = dict(data, ts=time.time() - 86401)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(stale, f)
                self.assertIsNone(overlay._load_power_restore())
                self.assertFalse(os.path.exists(path))

    def test_heal_uses_saved_mode_and_none_skips(self):
        for mode, expect_ddc in (("luminance_contrast", True),
                                 ("none", False)):
            w = make_watcher()
            w._panel_brightness_detail = lambda v=None: (0, "")
            calls = []
            data = {"brightness": 80, "ddc_off": True,
                    "ddc_luminance": {"k": 80}, "ddc_mode": mode,
                    "ts": time.time()}
            with mock.patch.object(overlay, "_load_power_restore",
                                   return_value=data), \
                    mock.patch.object(
                        overlay, "set_monitors_power_ddc_detail",
                        lambda on, **kw: calls.append(kw) or (1, "ok", {})), \
                    mock.patch.object(overlay, "_write_ov_diag"), \
                    mock.patch.object(overlay, "_clear_power_restore") as clr, \
                    mock.patch.object(
                        overlay.threading, "Thread",
                        lambda target, **kw: mock.MagicMock(start=target)):
                w.restore_persisted_power_state()
            self.assertEqual(bool(calls), expect_ddc)
            if calls:
                self.assertEqual(calls[0].get("ddc_mode"), mode)
            clr.assert_called_once()


class TestDefaultsAndVersion(unittest.TestCase):
    def test_ddc_mode_default_luminance_env_override_wired(self):
        expected = (os.environ.get("AT_DDC_MODE", "luminance")
                    .strip().lower() or "luminance")
        self.assertEqual(overlay.DisplayPowerWatcher.DDC_MODE, expected)
        self.assertEqual(
            overlay.DisplayPowerWatcher.DDC_USE_LUMINANCE,
            expected in ("luminance", "luminance_contrast"))
        with open(os.path.join(os.path.dirname(__file__), "..", "overlay.py"),
                  encoding="utf-8") as f:
            self.assertIn('os.environ.get("AT_DDC_MODE", "luminance")', f.read())

    def test_overlay_host_single_run(self):
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "overlay_host.py"), encoding="utf-8") as f:
            self.assertEqual(f.read().count("    overlay.run()\n"), 1)

    def test_version_0923(self):
        self.assertEqual(APP_VERSION, "0.9.32")


if __name__ == "__main__":
    unittest.main()
