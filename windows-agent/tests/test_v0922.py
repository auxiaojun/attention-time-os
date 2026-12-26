import os, sys, json, threading, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

class TestPinPipeDiag(unittest.TestCase):
    def test_parse_none_and_image_path(self):
        import pin_pipe
        srv = pin_pipe.PinPipeServer()
        self.assertIsNone(pin_pipe.parse_pin_request(b"not json\n"))
        self.assertFalse(pin_pipe._is_overlay_image_path(""))
        self.assertFalse(pin_pipe._is_overlay_image_path(r"C:\evil\AttentionTimeOverlay.exe"))
        snap = srv.diag_snapshot()
        for k in ("pipe_read_fail_count","pipe_parse_none_count","pipe_exc_count","pipe_last_read_err","pipe_last_action","pipe_last_disp_ret"):
            self.assertIn(k, snap)
    def test_roundtrip_ex_non_nt(self):
        import pin_pipe
        raw, stage, err = pin_pipe._pipe_roundtrip_ex(b"{}\n", pin_pipe.PIPE_NAME, 0.5)
        if os.name != "nt":
            self.assertEqual((raw, stage), (None, "non_nt"))

class FakeUser32:
    def __init__(self, pressed=()): self.pressed=set(pressed)
    def GetAsyncKeyState(self, k): return 0x8000 if k in self.pressed else 0

class TestWake(unittest.TestCase):
    def _ov(self, shown_at=0.0):
        ov = mock.MagicMock(); ov.cover_shown=True; ov._cover_shown_at=shown_at
        ov._wake_armed=False; ov._wake_baseline_input_tick=None; return ov
    def test_grace_and_arm_and_dismiss(self):
        import overlay_host
        ov=self._ov(100.0); w=mock.MagicMock(); w._manual_off=True; w._last_input_tick.return_value=5
        overlay_host.wake_check_once(ov,w,user32=FakeUser32({0x01}),now=100.5)
        ov.dismiss_black_cover.assert_not_called()
        overlay_host.wake_check_once(ov,w,user32=FakeUser32({0x01}),now=102.0)
        self.assertFalse(ov._wake_armed)
        overlay_host.wake_check_once(ov,w,user32=FakeUser32(),now=102.1)
        self.assertTrue(ov._wake_armed)
        w._last_input_tick.return_value=6
        overlay_host.wake_check_once(ov,w,user32=FakeUser32(),now=102.2)
        ov.dismiss_black_cover.assert_called_with(reason="last_input")
    def test_manual_off_cleared(self):
        import overlay_host
        ov=self._ov(); w=mock.MagicMock(); w._manual_off=False
        overlay_host.wake_check_once(ov,w,user32=FakeUser32(),now=10)
        ov.dismiss_black_cover.assert_called_with(reason="manual_off_cleared")
    def test_dismiss_no_cover_idempotent(self):
        import overlay
        ov=object.__new__(overlay.CountdownOverlay); ov._black_covers=[]
        with mock.patch.object(overlay,"_write_ov_diag") as wd:
            ov.dismiss_black_cover(reason="key"); wd.assert_not_called()

class TestPowerSave(unittest.TestCase):
    def _watcher(self):
        import overlay
        w=object.__new__(overlay.DisplayPowerWatcher)
        w._saved_brightness=80; w._saved_ddc_luminance={}; w._power_gen=0; w._ddc_off_succeeded=True
        w._power_lock=threading.Lock(); return overlay,w
    def test_restore_order_and_retry(self):
        overlay,w=self._watcher(); calls=[]
        seq=[(1,"busy"),(1,"busy"),(0,"")]
        w._panel_brightness_detail=lambda v=None: (calls.append(("bri",v)), seq.pop(0))[1]
        def ddc(on,**kw): calls.append(("ddc",on)); return 1,"ok",{}
        with mock.patch.object(overlay,"set_monitors_power_ddc_detail",ddc), \
             mock.patch.object(overlay,"_write_ov_diag"), \
             mock.patch.object(overlay,"_clear_power_restore"), \
             mock.patch.object(overlay.time,"sleep",lambda s:None), \
             mock.patch.object(overlay.threading,"Thread",lambda target,**kw: mock.MagicMock(start=target)):
            w._power_save(False)
        self.assertIn(("bri",80),calls); self.assertIn(("ddc",True),calls)
        self.assertIsNone(w._saved_brightness)
    def test_restore_all_fail_keeps_saved(self):
        overlay,w=self._watcher()
        w._panel_brightness_detail=lambda v=None:(1,"busy")
        with mock.patch.object(overlay,"set_monitors_power_ddc_detail",lambda on,**kw:(1,"ok",{})), \
             mock.patch.object(overlay,"_write_ov_diag"), \
             mock.patch.object(overlay,"_clear_power_restore") as clr, \
             mock.patch.object(overlay.time,"sleep",lambda s:None), \
             mock.patch.object(overlay.threading,"Thread",lambda target,**kw: mock.MagicMock(start=target)):
            w._power_save(False)
        self.assertEqual(w._saved_brightness,80); clr.assert_not_called()

class TestDiagAtomic(unittest.TestCase):
    def test_concurrent_write(self):
        import overlay, tempfile
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(overlay,"_program_data_dir",return_value=d):
                ts=[threading.Thread(target=lambda i=i: overlay._write_ov_diag(**{f"k{i}":i})) for i in range(50)]
                [t.start() for t in ts]; [t.join() for t in ts]
                data=json.load(open(os.path.join(d,"ov_diag.json")))
                self.assertIn("ov_diag_ts",data)
                self.assertFalse([f for f in os.listdir(d) if f.endswith(".tmp")])
if __name__=="__main__": unittest.main()
