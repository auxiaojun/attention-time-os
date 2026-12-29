import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from version import APP_VERSION
import winapi

class TestV0933(unittest.TestCase):
    def test_version(self): self.assertEqual(APP_VERSION, "0.9.33")
    def test_fg_off_windows(self):
        if os.name != "nt": self.assertEqual(winapi.foreground_window_info(), ("", ""))
    def test_wiring(self):
        base = os.path.join(os.path.dirname(__file__), "..")
        host = open(os.path.join(base, "overlay_host.py"), encoding="utf-8").read()
        agent = open(os.path.join(base, "agent.py"), encoding="utf-8").read()
        self.assertIn("ov_fg_app=_fg_app", host)
        self.assertIn('"ov_fg_app"', agent); self.assertIn('"ov_fg_title"', agent)
    def test_panel(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "parent-panel", "index.html")
        s = open(p, encoding="utf-8").read()
        for k in ("fgBody", "classifyFg", "当前前台应用", "游戏", "视频", "浏览器"):
            self.assertIn(k, s)
        # cast must not match podcast (audit v0.9.33)
        self.assertNotIn("mirroring|cast/", s)
        self.assertIn("screen[ _-]?cast", s)
if __name__ == "__main__": unittest.main()
