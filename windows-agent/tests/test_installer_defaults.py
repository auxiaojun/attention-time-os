"""Unit tests for the v0.2.2 baked-in backend connection: the installer
no longer asks the parent for the Worker URL or the device token — both
are constants in setup_gui.py and are written straight into config.json.

Run on Linux:  python3 -m unittest discover -s tests -v
Importing setup_gui needs tkinter (present on windows-latest and on this
box); no window is ever created here — only module constants and the
fields list are inspected. If tkinter is missing the module is skipped
rather than failing the whole suite.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import setup_gui
except ImportError:  # tkinter unavailable on this machine
    setup_gui = None

EXPECTED_WORKER_URL = "https://attention-time-os.auxiaojun-su.workers.dev"
EXPECTED_DEVICE_TOKEN = "OA_2Sb9NtyJJ621o1OH5hVoktY9qCCtcmp8nRpTbxwY"
EXPECTED_DEVICE_ID = "win-charlie-laptop"


@unittest.skipIf(setup_gui is None, "tkinter unavailable")
class TestBakedInConnection(unittest.TestCase):
    def test_worker_url_is_the_live_backend(self):
        # Must be exactly the deployed Worker from DEPLOYED_CREDENTIALS.md;
        # a typo here means a fresh install can never sync.
        self.assertEqual(setup_gui.DEFAULT_WORKER_URL, EXPECTED_WORKER_URL)

    def test_device_token_is_the_deployed_one(self):
        self.assertEqual(setup_gui.DEFAULT_DEVICE_TOKEN,
                         EXPECTED_DEVICE_TOKEN)
        self.assertTrue(setup_gui.DEFAULT_DEVICE_TOKEN.startswith("OA_"))

    def test_device_id_default(self):
        self.assertEqual(setup_gui.DEFAULT_DEVICE_ID, EXPECTED_DEVICE_ID)

    def test_installer_never_asks_for_worker_url_or_token(self):
        # Regression guard for the 2026-12-07 parent complaint ("要我找要我
        # 填不就多此一举"): the GUI field list must not contain a Worker
        # URL or device-token prompt. Read the fields list out of the
        # source — instantiating SetupApp needs a display.
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "setup_gui.py"), encoding="utf-8") as f:
            src = f.read()
        m = re.search(r"fields = \[(.*?)\]\n", src, re.S)
        self.assertIsNotNone(m, "fields list not found in setup_gui.py")
        block = m.group(1)
        self.assertNotIn("worker_url", block)
        self.assertNotIn("device_token", block)
        self.assertIn('"charlie"', block)
        self.assertIn('"parent"', block)
        self.assertIn('"pin"', block)
        # And the baked-in values are shown as info, not as inputs.
        self.assertIn("DEFAULT_WORKER_URL", src)
        self.assertIn("DEFAULT_DEVICE_TOKEN", src)

    def test_self_test_checks_baked_values(self):
        # setup_gui.self_test() (run by the build workflow as
        # AttentionTimeSetup.exe --self-test) must reject a bad bake.
        import inspect
        src = inspect.getsource(setup_gui.self_test)
        self.assertIn("DEFAULT_WORKER_URL", src)
        self.assertIn("DEFAULT_DEVICE_TOKEN", src)


if __name__ == "__main__":
    unittest.main()
