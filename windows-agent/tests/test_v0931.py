"""v0.9.31: SetWindowPos placement + DPI readback + diag passthrough."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import winapi
from version import APP_VERSION

SRC = os.path.join(os.path.dirname(__file__), "..")
def _src(n):
    with open(os.path.join(SRC, n), encoding="utf-8") as f: return f.read()

class TestV0931(unittest.TestCase):
    def test_version(self): self.assertEqual(APP_VERSION, "0.9.32")
    def test_place_off_windows(self):
        ok, info = winapi.place_tk_window_right_middle(object(), (0,0,1920,1040))
        if os.name != "nt":
            self.assertFalse(ok); self.assertEqual(info["err"], "non_nt")
    def test_dpi_actual_off_windows(self):
        if os.name != "nt":
            self.assertEqual(winapi.get_process_dpi_awareness_actual(), -1)
    def test_agent_passthrough(self):
        s=_src("agent.py")
        for k in ("ov_dpi_mode","ov_dpi_hr","ov_dpi_actual","ov_monitor_infos",
                  "ov_countdown_geoms","ov_rebuild_count",
                  "ov_last_rebuild_reason","ov_placement_err"):
            self.assertIn(f'"{k}"', s)
        self.assertIn('encoding="utf-8"', s)
    def test_host_dpi_hr(self):
        s=_src("overlay_host.py")
        self.assertIn("ov_dpi_hr", s); self.assertIn("ov_dpi_actual", s)
        self.assertIn("0x{_hr & 0xFFFFFFFF:08x}", s)
    def test_overlay_setwindowpos(self):
        s=_src("overlay.py")
        self.assertIn("place_tk_window_right_middle(win, work)", s)
        self.assertIn("ensure_countdown_positions", s)
        self.assertIn("(1000, 3000)", s)
        self.assertIn('"-alpha", 0.0', s)
    def test_winapi_swp(self):
        s=_src("winapi.py")
        self.assertIn("SetWindowPos", s); self.assertIn("GetWindowRect", s)
        self.assertIn("GetProcessDpiAwareness", s)
if __name__ == "__main__": unittest.main()
