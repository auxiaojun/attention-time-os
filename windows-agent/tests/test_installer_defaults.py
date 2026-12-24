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
from unittest import mock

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


@unittest.skipIf(setup_gui is None, "tkinter unavailable")
class TestDirectoryAcls(unittest.TestCase):
    """Regression guard for the v0.2.3 first-install failure
    (2026-12-23): directory ACLs without (OI)(CI) inheritance flags
    left the copied .exe files with empty DACLs — the installer could
    not launch its own nssm.exe ([WinError 5]) and a retry could not
    overwrite AttentionTimeAgent.exe ([Errno 13])."""

    def test_install_dir_acls_inherit_to_files(self):
        for spec in setup_gui.INSTALL_DIR_ACLS:
            self.assertIn("(OI)(CI)", spec, spec)
        # Overlay must run in Charlie's session; config must not be
        # readable by Users (checked separately below).
        self.assertIn("Users:(OI)(CI)(RX)", setup_gui.INSTALL_DIR_ACLS)
        self.assertIn("SYSTEM:(OI)(CI)(F)", setup_gui.INSTALL_DIR_ACLS)
        self.assertIn("Administrators:(OI)(CI)(F)",
                      setup_gui.INSTALL_DIR_ACLS)

    def test_state_dir_acls_inherit_to_files(self):
        for spec in setup_gui.STATE_DIR_ACLS:
            self.assertIn("(OI)(CI)", spec, spec)
        self.assertIn("Users:(OI)(CI)(M)", setup_gui.STATE_DIR_ACLS)

    def test_config_acls_never_include_users(self):
        # config.json holds the device token + PIN hash.
        for spec in setup_gui.CONFIG_ACLS:
            self.assertNotIn("Users", spec, spec)
        self.assertEqual(set(setup_gui.CONFIG_ACLS),
                         {"SYSTEM:(F)", "Administrators:(F)"})

    def test_dir_acls_applied_before_config_acls(self):
        # Order matters: dir ACLs first (files inherit), then
        # config.json ACL'd with /inheritance:r stripping the
        # inherited Users:(RX) back off. Reversed, config.json would
        # end up readable by Charlie.
        import inspect
        src = inspect.getsource(setup_gui.Installer._install_inner)
        self.assertLess(src.index("INSTALL_DIR_ACLS"),
                        src.index("CONFIG_ACLS"))

    def test_reinstall_prepares_existing_install(self):
        # Reinstall over a broken/partial install must stop the
        # service, kill the overlay and repair ACLs before copying,
        # or locked/empty-DACL .exe files cannot be overwritten.
        import inspect
        src = inspect.getsource(setup_gui.Installer._install_inner)
        self.assertLess(src.index("_prepare_existing_install"),
                        src.index("_copy_with_retry(agent_src"))
        prep = inspect.getsource(
            setup_gui.Installer._prepare_existing_install)
        self.assertIn('"sc", "stop"', prep)
        # The existing service must be REMOVED, not just stopped:
        # `nssm install` fails when it already exists (v0.2.5 fell
        # back to a Scheduled Task and left both behind).
        self.assertIn('"sc", "delete"', prep)
        self.assertIn('"/delete", "/tn", SERVICE_NAME', prep)
        self.assertIn("_kill_and_wait", prep)
        self.assertIn("Administrators:F", prep)

    def test_running_check_is_locale_proof(self):
        # v0.2.5 verified the agent by searching schtasks output for
        # "Running" — on a Chinese Windows it says 正在运行, so a
        # running agent was reported as failed. Verification must use
        # the agent's own status file (fresh + matching version).
        import inspect
        src = inspect.getsource(setup_gui.Installer._install_inner)
        self.assertIn("load_service_status", src)
        self.assertIn('st["agent_version"] == VERSION', src)
        self.assertNotIn('"Running" not in', src)
        # nssm install failure must be logged, never silent.
        self.assertIn("nssm install failed", src)


@unittest.skipIf(setup_gui is None, "tkinter unavailable")
class TestUsernameExistence(unittest.TestCase):
    """A misspelled Charlie username passes the not-an-admin check but
    never matches his session — he would silently never be metered."""

    def test_user_exists_uses_net_user(self):
        from unittest import mock
        ok = mock.Mock(returncode=0)
        bad = mock.Mock(returncode=2)
        with mock.patch.object(setup_gui, "run", return_value=ok) as r:
            self.assertTrue(setup_gui.user_exists("charl"))
            r.assert_called_once_with(["net", "user", "charl"])
        with mock.patch.object(setup_gui, "run", return_value=bad):
            self.assertFalse(setup_gui.user_exists("charlie-typo"))
        self.assertFalse(setup_gui.user_exists("  "))

    def test_install_refuses_unknown_username(self):
        import inspect
        src = inspect.getsource(setup_gui.Installer._install_inner)
        self.assertIn("user_exists", src)
        # The check must run before any file is copied.
        self.assertLess(src.index("user_exists"),
                        src.index("_copy_with_retry(agent_src"))


@unittest.skipIf(setup_gui is None, "tkinter unavailable")
class TestPrefilledDefaults(unittest.TestCase):
    """Parent request 2026-12-23: pre-fill everything except the PIN."""

    def test_defaults_match_this_laptop(self):
        self.assertEqual(setup_gui.DEFAULT_CHARLIE_USERNAME, "charl")
        self.assertEqual(setup_gui.DEFAULT_PARENT_USERNAME, "xiaoj")
        self.assertEqual(setup_gui.DEFAULT_INSTALL_DIR,
                         r"d:\Program Files\AttentionTimeOS")

    def test_pin_is_never_prefilled(self):
        with open(os.path.join(os.path.dirname(__file__), "..",
                               "setup_gui.py"), encoding="utf-8") as f:
            src = f.read()
        m = re.search(r'fields = \[(.*?)\]\n', src, re.S)
        self.assertIsNotNone(m)
        block = m.group(1)
        self.assertIn("DEFAULT_CHARLIE_USERNAME", block)
        self.assertIn("DEFAULT_PARENT_USERNAME", block)
        # PIN entry default is the empty string, nothing else.
        self.assertRegex(block, r'\("pin",[^)]*""\)')


@unittest.skipIf(setup_gui is None, "tkinter unavailable")
class TestCopyOverRunningExe(unittest.TestCase):
    """v0.2.6 first attempt: overwriting the still-running agent exe
    failed [Errno 13] — taskkill returns before the image unlocks."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.src = os.path.join(self.dir, "new.exe")
        self.dst = os.path.join(self.dir, "AttentionTimeAgent.exe")
        with open(self.src, "wb") as f:
            f.write(b"new")
        with open(self.dst, "wb") as f:
            f.write(b"old")
        self.inst = setup_gui.Installer(self.dir, lambda msg: None)

    def test_plain_copy(self):
        self.inst._copy_with_retry(self.src, self.dst)
        with open(self.dst, "rb") as f:
            self.assertEqual(f.read(), b"new")

    def test_locked_dst_renamed_aside(self):
        # First copy2 raises PermissionError (running image); the
        # rename-aside path must then succeed and keep the old file.
        import shutil as _shutil
        real_copy2 = _shutil.copy2
        calls = []

        def flaky(s, d, **kw):
            calls.append(d)
            if len(calls) == 1:
                raise PermissionError(13, "Permission denied", d)
            return real_copy2(s, d, **kw)

        with mock.patch.object(setup_gui.shutil, "copy2", flaky):
            self.inst._copy_with_retry(self.src, self.dst)
        with open(self.dst, "rb") as f:
            self.assertEqual(f.read(), b"new")
        with open(self.dst + ".old", "rb") as f:
            self.assertEqual(f.read(), b"old")

    def test_prepare_waits_for_processes(self):
        import inspect
        prep = inspect.getsource(
            setup_gui.Installer._prepare_existing_install)
        self.assertIn("_kill_and_wait", prep)
        kill = inspect.getsource(setup_gui.Installer._kill_and_wait)
        self.assertIn("_process_running", kill)


if __name__ == "__main__":
    unittest.main()
