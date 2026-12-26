"""Attention Time OS — Windows GUI installer (Phase 1).

Built as AttentionTimeSetup.exe (PyInstaller, --windowed) so a parent with
no Python knowledge can double-click it, answer the prompts, and end up
with the SYSTEM service installed. No manual PowerShell, no pip, no NSSM
install step: the agent + overlay + NSSM binaries are bundled inside this
exe by the build workflow (see .github/workflows/build-windows.yml) and
extracted to the install dir at install time.

Prompts (entered at install time — the backend connection is baked in):
  1. Charlie's Windows username — INITIAL value only; change it later in
     the parent panel ("账号设置"), no reinstall, takes effect in ~60 s.
  2. Parent admin username — INITIAL value only (same: editable in the
     panel, supports up to 4 super-admin usernames, comma-separated).
  3. Parent PIN, 4-8 digits (masked; stored only as salt + PBKDF2 hash)
  Device ID defaults to win-charlie-laptop (editable in the installer).
  Worker URL + device token are NOT asked: they are baked into this
  installer (DEFAULT_WORKER_URL / DEFAULT_DEVICE_TOKEN below) so the
  parent never has to find, copy, or paste them. They are the same for
  every install of this family's laptop.

What install does:
  1. Refuses if not run as Administrator (offers to relaunch elevated).
  2. Refuses if Charlie is in the Administrators group.
  3. Copies AttentionTimeAgent.exe + AttentionTimeOverlay.exe + nssm.exe
     to C:\\Program Files\\AttentionTimeOS (default, changeable).
  4. Writes config.json, ACL'd to SYSTEM + Administrators only.
  5. Installs service 'AttentionTimeOS' via bundled NSSM (SYSTEM), or —
     if NSSM is unavailable — a Scheduled Task as SYSTEM (fallback).
     Registers the service for Safe Mode startup (SafeBoot Minimal +
     Network keys) so booting into Safe Mode does not run unmetered.
  6. Creates logon task 'AttentionTimeOS-Overlay' (runs in each user session).
  7. Creates %ProgramData%\\AttentionTimeOS (Users:Modify) for the
     display-state file the overlay writes and the service polls.
  8. Starts the service and verifies it is RUNNING.

Version: APP_VERSION in version.py is the single source of truth
(this build: 0.9.16). The installer window title shows it, and the
same version is shown on the laptop overlay / lock screen and in the
parent panel (from the heartbeat). Whoever changes code bumps
version.py in the SAME batch.
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import hash_pin  # noqa: E402  (bundled by PyInstaller)
from display_state import display_state_dir  # noqa: E402
from version import APP_VERSION  # noqa: E402  (single source of truth)
from winapi import register_safe_boot, unregister_safe_boot  # noqa: E402

# Baked-in backend connection (v0.2.2, 2026-12-07, parent request; still current in 0.9.16):
# the Worker URL and device token never change between installs of this
# family's laptop, so the installer no longer asks for them — it writes
# these straight into config.json. Only the two usernames, the device ID
# and the parent PIN are entered at install time.
#
# Exposure note, read before rotating or forking: the device token is a
# device-identity credential. Anyone holding it can report usage as
# win-charlie-laptop (heartbeat), but it cannot add time, change
# settings, unlock the laptop, or read the parent token. It is baked
# into this installer AND into the public Release exe, so treat the
# Release download the way you would treat the token itself. If it ever
# needs rotating, re-seed D1 with a new device token (deploy script),
# update DEFAULT_DEVICE_TOKEN here, and rebuild.
DEFAULT_WORKER_URL = "https://attention-time-os.auxiaojun-su.workers.dev"
DEFAULT_DEVICE_TOKEN = "OA_2Sb9NtyJJ621o1OH5hVoktY9qCCtcmp8nRpTbxwY"
DEFAULT_DEVICE_ID = "win-charlie-laptop"

VERSION = APP_VERSION
# Pre-filled for this family's laptop (parent request 2026-12-23:
# everything except the PIN). All fields stay editable; the PIN is
# never pre-filled or stored in the installer.
DEFAULT_CHARLIE_USERNAME = "charl"
DEFAULT_PARENT_USERNAME = "xiaoj"
DEFAULT_INSTALL_DIR = r"d:\Program Files\AttentionTimeOS"
SERVICE_NAME = "AttentionTimeOS"
OVERLAY_TASK = "AttentionTimeOS-Overlay"
NSSM_URL_FALLBACK = "https://nssm.cc/release/nssm-2.24.zip"

# Directory ACLs MUST carry (OI)(CI) inheritance flags. Without them the
# ACEs apply to the directory object only, the copied .exe files lose
# their inherited ACEs and end up with an EMPTY DACL — nobody can read,
# execute or overwrite them, so the installer cannot even launch its
# own nssm.exe (v0.2.3 first real install, 2026-12-23: "Installing the
# service ... [WinError 5]", and the retry could not overwrite
# AttentionTimeAgent.exe either). config.json is the one file that must
# NOT inherit Users:(RX) — it is ACL'd separately, after the directory,
# with /inheritance:r stripping the inherited ACEs back off.
INSTALL_DIR_ACLS = ("SYSTEM:(OI)(CI)(F)", "Administrators:(OI)(CI)(F)",
                    "Users:(OI)(CI)(RX)")
STATE_DIR_ACLS = ("SYSTEM:(OI)(CI)(F)", "Administrators:(OI)(CI)(F)",
                  "Users:(OI)(CI)(M)")
CONFIG_ACLS = ("SYSTEM:(F)", "Administrators:(F)")


def base_dir() -> str:
    """Directory holding this exe/script (frozen: next to the .exe)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir() -> str:
    """Directory holding files bundled inside the PyInstaller exe."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS")
    return os.path.dirname(os.path.abspath(__file__))


def bundled(name: str) -> str | None:
    """Path to a file bundled with this exe, or next to the script in dev."""
    for d in (bundle_dir(), base_dir()):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return None


def is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> None:
    """Re-run this program elevated (UAC prompt) and exit this copy."""
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = " ".join(f'"{a}"' for a in sys.argv[1:])
    else:
        exe = sys.executable
        params = '"%s" %s' % (os.path.abspath(__file__),
                              " ".join(f'"{a}"' for a in sys.argv[1:]))
    ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)


def run(cmd, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="ignore", timeout=120, **kw)


def run_ps(script: str) -> subprocess.CompletedProcess:
    return run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-Command", script])


def user_is_admin(username: str) -> bool:
    """True if username is a member of the local Administrators group."""
    r = run(["net", "localgroup", "Administrators"])
    if r.returncode != 0:
        raise RuntimeError("could not read the Administrators group "
                           f"(net localgroup failed: {r.stderr.strip()})")
    want = username.strip().lower()
    for line in (r.stdout or "").splitlines():
        if line.strip().lower() == want:
            return True
    return False


def user_exists(username: str) -> bool:
    """True if a local user account with this exact name exists.

    The metering matches the foreground session's username against the
    name entered here, so a typo silently means "Charlie is never
    metered" — refuse to install instead of failing silently."""
    if not username.strip():
        return False
    r = run(["net", "user", username.strip()])
    return r.returncode == 0


def service_exists() -> bool:
    r = run(["sc", "query", SERVICE_NAME])
    return r.returncode == 0


def service_running() -> bool:
    r = run(["sc", "query", SERVICE_NAME])
    return "RUNNING" in (r.stdout or "")


class Installer:
    def __init__(self, install_dir: str, log):
        self.dir = install_dir
        self.log = log

    # -- helpers ------------------------------------------------------
    def _icacls(self, path: str, spec: str) -> None:
        r = run(["icacls", path, "/inheritance:r", "/grant:r", spec])
        if r.returncode != 0:
            raise RuntimeError(f"icacls failed on {path}: {r.stderr.strip()}")

    def _prepare_existing_install(self) -> None:
        self._teardown_started = True
        """Make a reinstall over a previous (possibly broken) install
        able to overwrite the .exe files and register cleanly.
        Best effort throughout:
        - stop AND REMOVE the existing service and delete both
          scheduled tasks: `nssm install` fails when the service
          already exists, which silently dropped v0.2.5 onto the
          Scheduled-Task fallback and left a stopped auto-start
          service next to a startup task (two agents at next boot);
        - kill the overlay/agent, or the running .exe files are
          locked and the copy fails;
        - reset ACLs recursively: the v0.2.3 installer left the .exe
          files with empty DACLs (directory ACLs without (OI)(CI)), so
          even an elevated installer cannot overwrite them until an
          Administrators grant is put back. The files are owned by the
          installing admin, who implicitly holds WRITE_DAC, so icacls
          can repair them."""
        if os.path.isdir(self.dir):
            run(["icacls", self.dir, "/grant:r",
                 "Administrators:F", "/C", "/Q"])
            for _n in ("AttentionTimeAgent.exe",
                       "AttentionTimeOverlay.exe", "config.json",
                       "nssm.exe", "state.bin"):
                _p = os.path.join(self.dir, _n)
                if os.path.isfile(_p):
                    run(["icacls", _p, "/grant:r",
                         "Administrators:F", "/C", "/Q"])
        if service_exists():
            run(["sc", "stop", SERVICE_NAME])
            import time
            for _ in range(20):
                if not service_running():
                    break
                time.sleep(0.5)
            run(["sc", "delete", SERVICE_NAME])
            for _ in range(20):
                if not service_exists():
                    break
                time.sleep(0.5)
        run(["schtasks", "/delete", "/tn", SERVICE_NAME, "/f"])
        run(["schtasks", "/delete", "/tn", OVERLAY_TASK, "/f"])
        self._kill_and_wait()
        # Leftovers from a previous rename-aside copy (see
        # _copy_with_retry); deletable once their processes are gone.
        if os.path.isdir(self.dir):
            for name in os.listdir(self.dir):
                if name.endswith(".old"):
                    try:
                        os.remove(os.path.join(self.dir, name))
                    except OSError:
                        pass

    def _process_running(self, image_name: str) -> bool:
        """True if a process with this image name exists. Searches the
        tasklist output for the image name itself — locale-proof,
        unlike parsing its (localized) status column."""
        r = run(["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"])
        return image_name.lower() in (r.stdout or "").lower()

    def _kill_and_wait(self) -> None:
        """Kill agent + overlay and WAIT until they are really gone.
        taskkill returns before the image file is unlocked; copying
        immediately races the dying process and fails with
        [Errno 13] Permission denied (v0.2.6 first attempt)."""
        import time
        for image in ("AttentionTimeOverlay.exe",
                      "AttentionTimeAgent.exe"):
            run(["taskkill", "/F", "/IM", image])
        deadline = time.time() + 15
        while time.time() < deadline:
            if not (self._process_running("AttentionTimeAgent.exe")
                    or self._process_running("AttentionTimeOverlay.exe")):
                return
            time.sleep(0.5)
        self.log("WARNING: old agent/overlay process still running "
                 "after 15 s; copy will rename the locked files aside.")

    def _copy_with_retry(self, src: str, dst: str) -> None:
        """Copy over a possibly-running .exe. Windows locks a running
        image against overwrite/delete but allows RENAMING it, so on
        PermissionError rename the old file to <name>.old and copy
        into the freed name. Retries for ~15 s, re-killing the old
        processes between attempts, before giving up."""
        import time
        last_exc: Exception | None = None
        for _ in range(15):
            try:
                shutil.copy2(src, dst)
                return
            except PermissionError as exc:
                last_exc = exc
                try:
                    if os.path.exists(dst):
                        os.replace(dst, dst + ".old")
                    shutil.copy2(src, dst)
                    return
                except (PermissionError, OSError):
                    pass
                run(["taskkill", "/F", "/IM", "AttentionTimeAgent.exe"])
                run(["taskkill", "/F", "/IM", "AttentionTimeOverlay.exe"])
                time.sleep(1)
        raise RuntimeError(
            f"could not overwrite {dst} after 15 s of retries "
            f"({last_exc}). Reboot the PC and run the installer again "
            "before logging in as Charlie.")

    # -- install ------------------------------------------------------
    def install(self, *args, **kwargs):
        # Rollback: back up current binaries/config; on failure
        # restore them and restart old service.
        backed = []
        if os.path.isdir(self.dir):
            run(["icacls", self.dir, "/grant:r",
                 "Administrators:F", "/C", "/Q"])
        for _n in ("AttentionTimeAgent.exe",
                   "AttentionTimeOverlay.exe", "config.json",
                   "nssm.exe"):
            _p = os.path.join(self.dir, _n)
            if os.path.isfile(_p):
                run(["icacls", _p, "/grant:r",
                     "Administrators:F", "/C", "/Q"])
        for name in ("AttentionTimeAgent.exe",
                     "AttentionTimeOverlay.exe", "config.json",
                     "nssm.exe"):
            src = os.path.join(self.dir, name)
            if os.path.isfile(src):
                try:
                    if name == "config.json":
                        open(src + ".bak", "wb").close()
                        for spec in CONFIG_ACLS:
                            self._icacls(src + ".bak", spec)
                    shutil.copy2(src, src + ".bak")
                    backed.append(name)
                except Exception:
                    try:
                        os.remove(src + ".bak")
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"backup of {name} failed; install aborted, "
                        "previous version untouched")
        self._teardown_started = False
        try:
            result = self._install_inner(*args, **kwargs)
            for name in backed:
                try:
                    os.remove(os.path.join(self.dir, name + ".bak"))
                except Exception:
                    pass
            return result
        except Exception:
            if not backed:
                self.log("WARNING: install failed with no previous "
                         "version to roll back; check metering.")
                raise
            if not getattr(self, "_teardown_started", False):
                for name in backed:
                    try:
                        os.remove(os.path.join(self.dir, name + ".bak"))
                    except Exception:
                        pass
                raise
            self.log("Install failed; rolling back previous version...")
            try:
                self._prepare_existing_install()
                self._kill_and_wait()
                for name in backed:
                    self._copy_with_retry(
                        os.path.join(self.dir, name + ".bak"),
                        os.path.join(self.dir, name))
                    if name == "config.json":
                        for spec in CONFIG_ACLS:
                            self._icacls(os.path.join(self.dir, name), spec)
                nssm = os.path.join(self.dir, "nssm.exe")
                agent = os.path.join(self.dir, "AttentionTimeAgent.exe")
                if os.path.isfile(nssm) and backed:
                    steps = [
                        run([nssm, "install", SERVICE_NAME, agent,
                             "--no-ui"]),
                        run([nssm, "set", SERVICE_NAME,
                             "AppDirectory", self.dir]),
                        run([nssm, "set", SERVICE_NAME, "Start",
                             "SERVICE_AUTO_START"]),
                        run([nssm, "set", SERVICE_NAME, "ObjectName",
                             r"NT AUTHORITY\SYSTEM"]),
                        run([nssm, "start", SERVICE_NAME]),
                    ]
                    if any(r.returncode != 0 for r in steps):
                        raise RuntimeError(
                            "rollback service reinstall failed")
                    if not register_safe_boot(SERVICE_NAME):
                        self.log("WARNING: Safe Mode registration "
                                 "failed in rollback.")
                    overlay = os.path.join(
                        self.dir, "AttentionTimeOverlay.exe")
                    ps = (
                        "$A = New-ScheduledTaskAction -Execute "
                        f"'{overlay}'; "
                        "$T = New-ScheduledTaskTrigger -AtLogOn; "
                        "$P = New-ScheduledTaskPrincipal -GroupId "
                        "'Users' -RunLevel Limited; "
                        "$S = New-ScheduledTaskSettingsSet "
                        "-MultipleInstances Parallel "
                        "-AllowStartIfOnBatteries "
                        "-DontStopIfGoingOnBatteries "
                        "-ExecutionTimeLimit (New-TimeSpan -Seconds 0); "
                        f"Register-ScheduledTask -TaskName "
                        f"'{OVERLAY_TASK}' -Action $A -Trigger $T "
                        "-Principal $P -Settings $S -Force | Out-Null")
                    r = run_ps(ps)
                    if r.returncode != 0:
                        self.log("WARNING: overlay task rebuild "
                                 "failed in rollback.")
                    self.log("Rollback done: previous version restored.")
                else:
                    self.log("WARNING: rollback could not restore "
                             "service (nssm missing); NO metering "
                             "until reinstall.")
            except Exception as rb:
                self.log(f"Rollback failed ({rb}); reinstall manually.")
            raise

    def _install_inner(self, charlie: str, parent: str, worker_url: str,
                device_token: str, pin: str, device_id: str) -> None:
        if "'" in self.dir or '"' in self.dir:
            raise RuntimeError("Install dir must not contain quotes.")
        self.log("Checking: is Charlie an administrator? ...")
        if user_is_admin(charlie):
            raise RuntimeError(
                f"STOP: '{charlie}' is in the Administrators group. Remove "
                "Charlie from Administrators (Computer Management > Local "
                "Users and Groups) and re-run this installer. A standard-user "
                "Charlie cannot stop the service; an admin Charlie can.")
        self.log(f"OK: {charlie} is not an administrator.")
        # A misspelled username passes the admin check above (it only
        # reads the Administrators group) but then never matches
        # Charlie's session, so he would never be metered. Refuse.
        for who, name in (("Charlie", charlie), ("parent admin", parent)):
            if not user_exists(name):
                raise RuntimeError(
                    f"STOP: no local Windows user named '{name.strip()}' "
                    f"({who}). Log in as that user, run `echo %USERNAME%` "
                    "in cmd, and enter exactly what it prints.")
        self.log("OK: both usernames exist on this PC.")

        agent_src = bundled("AttentionTimeAgent.exe")
        overlay_src = bundled("AttentionTimeOverlay.exe")
        nssm_src = bundled("nssm.exe")
        missing = [n for n, p in (("AttentionTimeAgent.exe", agent_src),
                                  ("AttentionTimeOverlay.exe", overlay_src))
                   if p is None]
        if missing:
            raise RuntimeError(
                "Bundled files missing from this installer: "
                + ", ".join(missing) + ". Re-download AttentionTimeSetup.exe.")
        if nssm_src is None:
            self.log("Note: bundled nssm.exe not found; will fall back to a "
                     "Scheduled Task as SYSTEM if needed.")

        self.log(f"Copying files to {self.dir} ...")
        os.makedirs(self.dir, exist_ok=True)
        self._prepare_existing_install()
        agent_exe = os.path.join(self.dir, "AttentionTimeAgent.exe")
        overlay_exe = os.path.join(self.dir, "AttentionTimeOverlay.exe")
        self._copy_with_retry(agent_src, agent_exe)
        self._copy_with_retry(overlay_src, overlay_exe)
        nssm_exe = None
        if nssm_src:
            nssm_exe = os.path.join(self.dir, "nssm.exe")
            self._copy_with_retry(nssm_src, nssm_exe)

        # Install dir ACLs FIRST, with (OI)(CI) so the .exe files
        # inherit them (SYSTEM + Admins full, Users read+execute for
        # the overlay). config.json is ACL'd after, with
        # /inheritance:r stripping the inherited Users:(RX) back off —
        # it holds the device token and PIN hash.
        for spec in INSTALL_DIR_ACLS:
            self._icacls(self.dir, spec)

        self.log("Writing config.json (SYSTEM + Administrators only) ...")
        salt = secrets.token_bytes(16)
        config = {
            "worker_url": worker_url.strip(),
            "device_id": device_id.strip() or "win-charlie-laptop",
            "device_token": device_token,
            "charlie_username": charlie.strip(),
            "parent_admin_username": parent.strip(),
            "pin_salt_hex": salt.hex(),
            "pin_hash_hex": hash_pin(pin, salt),
        }
        cfg_path = os.path.join(self.dir, "config.json")
        open(cfg_path, "wb").close()
        for spec in CONFIG_ACLS:
            self._icacls(cfg_path, spec)
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        for spec in CONFIG_ACLS:
            self._icacls(cfg_path, spec)

        # Shared display-state dir: the user-session overlay must be able
        # to WRITE display_state.json here (the service polls it — see
        # display_state.py). Users:Modify on this dir only; the install
        # dir above stays read-only for Users.
        self.log("Creating shared display-state dir ...")
        state_dir = display_state_dir()
        os.makedirs(state_dir, exist_ok=True)
        for spec in STATE_DIR_ACLS:
            self._icacls(state_dir, spec)

        self.log("Installing the service ...")
        installed_as_service = False
        if nssm_exe:
            r = run([nssm_exe, "install", SERVICE_NAME, agent_exe, "--no-ui"])
            if r.returncode != 0:
                # Never fall back silently: the parent (and the log
                # they photograph) must show why the service path
                # failed. v0.2.5 hid exactly this.
                detail = (r.stderr or r.stdout or "").strip()
                self.log(f"WARNING: nssm install failed ({detail}); "
                         "falling back to a Scheduled Task.")
            if r.returncode == 0:
                run([nssm_exe, "set", SERVICE_NAME, "AppDirectory", self.dir])
                run([nssm_exe, "set", SERVICE_NAME, "Start", "SERVICE_AUTO_START"])
                run([nssm_exe, "set", SERVICE_NAME, "ObjectName", r"NT AUTHORITY\SYSTEM"])
                r = run([nssm_exe, "start", SERVICE_NAME])
                installed_as_service = r.returncode == 0
                if not installed_as_service:
                    self.log(f"WARNING: nssm start failed ({r.stderr.strip()}); "
                             "falling back to a Scheduled Task.")
        if not installed_as_service:
            # Settings matter (2026-12-23): task defaults refuse to
            # start on battery, stop when switching to battery, and
            # kill the task after 72 hours -- each silently unmeters
            # the machine. Override all three.
            ps = (
                "$A = New-ScheduledTaskAction -Execute "
                f"'{agent_exe}' -Argument '--no-ui'; "
                "$T = New-ScheduledTaskTrigger -AtStartup; "
                "$P = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\\SYSTEM' "
                "-LogonType ServiceAccount -RunLevel Highest; "
                "$S = New-ScheduledTaskSettingsSet "
                "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                "-ExecutionTimeLimit (New-TimeSpan -Seconds 0); "
                f"Register-ScheduledTask -TaskName '{SERVICE_NAME}' -Action $A "
                "-Trigger $T -Principal $P -Settings $S -Force | Out-Null; "
                f"Start-ScheduledTask -TaskName '{SERVICE_NAME}'"
            )
            r = run_ps(ps)
            if r.returncode != 0:
                raise RuntimeError("could not install service or scheduled "
                                   f"task: {r.stderr.strip()}")
            self.log("OK: Scheduled Task 'AttentionTimeOS' created (SYSTEM, at startup).")

        # Safe Mode: the service must also start in Safe Mode (SafeBoot
        # Minimal + Network keys), or booting into Safe Mode would run
        # unmetered. This only applies to the service path — a Scheduled
        # Task does not run in Safe Mode, so warn loudly instead of
        # pretending the machine is protected.
        if installed_as_service:
            self.log("Registering the service for Safe Mode startup ...")
            if register_safe_boot(SERVICE_NAME):
                self.log("OK: service will also start in Safe Mode (Minimal + Network).")
            else:
                raise RuntimeError(
                    "Could not register the service for Safe Mode startup "
                    "(SafeBoot registry keys). Safe Mode would run "
                    "unmetered; check the registry permissions and reinstall.")
        else:
            self.log("WARNING: installed as a Scheduled Task, not a service — "
                     "Safe Mode protection needs the service path. A task "
                     "does not run in Safe Mode, so booting into Safe Mode "
                     "would run unmetered. Reinstall with nssm.exe present.")

        self.log("Creating the overlay logon task ...")
        # -MultipleInstances Parallel is load-bearing (2026-12-23):
        # the default (IgnoreNew) meant whichever user logged on
        # first got the only overlay — after a reboot the parent
        # logged on first, so Charlie's session never got a
        # countdown at all. Battery/72-hour defaults overridden too.
        ps = (
            "$A = New-ScheduledTaskAction -Execute "
            f"'{overlay_exe}'; "
            "$T = New-ScheduledTaskTrigger -AtLogOn; "
            "$P = New-ScheduledTaskPrincipal -GroupId 'Users' -RunLevel Limited; "
            "$S = New-ScheduledTaskSettingsSet -MultipleInstances Parallel "
            "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit (New-TimeSpan -Seconds 0); "
            f"Register-ScheduledTask -TaskName '{OVERLAY_TASK}' -Action $A "
            "-Trigger $T -Principal $P -Settings $S -Force | Out-Null"
        )
        r = run_ps(ps)
        if r.returncode != 0:
            self.log(f"WARNING: overlay task creation failed ({r.stderr.strip()}); "
                     "the countdown will not appear at logon until this is fixed.")
        else:
            self.log("OK: overlay task created (runs at logon in the user session).")
            # Start the overlay in THIS session right away: the task
            # only fires at logon, and prepare() killed the running
            # overlay, so without this the countdown stays gone until
            # the next logoff/logon (observed 2026-12-23: display
            # report stale 86 s after a v0.9.16 overwrite install).
            # Other already-logged-on sessions still need one
            # logoff/logon to pick up their overlay.
            try:
                subprocess.Popen([overlay_exe], close_fds=True)
                self.log("OK: overlay started in this session.")
            except Exception as exc:
                self.log(f"WARNING: could not start overlay now ({exc}); "
                         "it will appear at next logon.")

        # Verify the NEW agent is actually running by its status file
        # (written every tick, carries agent_version). Do NOT parse
        # schtasks/sc text output for "Running": on a Chinese Windows
        # it says 正在运行, which made v0.2.5 report failure while
        # the agent was in fact running.
        import time
        from display_state import monotonic_ms as _mono_ms
        from service_status import default_status_path, load_service_status
        deadline = time.time() + 20
        while True:
            st = load_service_status(default_status_path())
            if (st is not None and st["agent_version"] == VERSION
                    and 0 <= _mono_ms() - st["monotonic_ms"] <= 5_000):
                break
            if time.time() >= deadline:
                raise RuntimeError(
                    "The agent does not appear to be running (no fresh "
                    f"status.json from v{VERSION} within 20 s). Check "
                    "the log above; the service/task may have failed "
                    "to start (e.g. bad Worker URL or missing config).")
            time.sleep(1)
        self.log("OK: agent is running as SYSTEM.")

    # -- uninstall ----------------------------------------------------
    def uninstall(self, delete_data: bool) -> None:
        # A v0.2.3 partial install left the .exe files with empty
        # DACLs; put an Administrators grant back first or nssm.exe
        # cannot even launch and the files cannot be deleted.
        for _n in ("AttentionTimeAgent.exe",
                   "AttentionTimeOverlay.exe", "config.json",
                   "nssm.exe"):
            _p = os.path.join(self.dir, _n)
            if os.path.isfile(_p):
                run(["icacls", _p, "/grant:r",
                     "Administrators:F", "/C", "/Q"])
        self.log("Stopping the service ...")
        nssm_exe = os.path.join(self.dir, "nssm.exe")
        if os.path.isfile(nssm_exe):
            run([nssm_exe, "stop", SERVICE_NAME])
            run([nssm_exe, "remove", SERVICE_NAME, "confirm"])
        else:
            run(["sc", "stop", SERVICE_NAME])
            run(["sc", "delete", SERVICE_NAME])
        run(["schtasks", "/delete", "/tn", SERVICE_NAME, "/f"])
        run(["schtasks", "/delete", "/tn", OVERLAY_TASK, "/f"])
        run(["taskkill", "/F", "/IM", "AttentionTimeAgent.exe"])
        run(["taskkill", "/F", "/IM", "AttentionTimeOverlay.exe"])
        # Remove the SafeBoot entries so an uninstalled service is not
        # started in Safe Mode either. Best effort: never fail uninstall.
        if unregister_safe_boot(SERVICE_NAME):
            self.log("Removed Safe Mode startup entries.")
        else:
            self.log("Note: Safe Mode startup entries may still exist; "
                     "remove HKLM\\SYSTEM\\CurrentControlSet\\Control\\"
                     "SafeBoot\\Minimal\\AttentionTimeOS and \\Network\\"
                     "AttentionTimeOS manually if so.")
        if delete_data:
            for name in ("config.json", "state.bin", "config.json.bak",
                         "AttentionTimeAgent.exe.bak",
                         "AttentionTimeOverlay.exe.bak", "nssm.exe.bak"):
                p = os.path.join(self.dir, name)
                if os.path.exists(p):
                    os.remove(p)
            self.log("Deleted local config + state. Server history in D1 is untouched.")
        self.log("Uninstalled. Reboot once to clear any in-memory lock state.")


# ---------------------------------------------------------------- GUI
class SetupApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(f"Attention Time OS v{VERSION} — Windows 安装程序")
        root.geometry("620x640")
        self.q: queue.Queue[str] = queue.Queue()
        self.worker: threading.Thread | None = None

        frm = ttk.Frame(root, padding=12)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="Attention Time OS — Windows 安装",
                  font=("Segoe UI", 14, "bold")).pack(anchor="w", pady=(0, 4))
        ttk.Label(frm, text="请用管理员身份运行。安装后查理的电脑按每天额度计时，"
                            "到点自动锁屏；只有家长 PIN 才能解开。",
                  wraplength=580, justify="left").pack(anchor="w", pady=(0, 4))
        ttk.Label(frm, text="用户名只是初始值：以后改名不用重装，在家长面板“账号设置”里改，"
                            "约 60 秒内生效（下次同步时），当天的剩余额度不会清零。",
                  wraplength=580, justify="left",
                  foreground="grey").pack(anchor="w", pady=(0, 4))
        ttk.Label(frm, text="已内置，不用填：Worker 网址 " + DEFAULT_WORKER_URL +
                            "，设备已绑定 win-charlie-laptop（设备 Token 已内置，不显示）。",
                  wraplength=580, justify="left",
                  foreground="grey").pack(anchor="w", pady=(0, 10))

        self.entries: dict[str, ttk.Entry] = {}
        fields = [
            ("charlie", "查理的 Windows 用户名（初始值，可在面板里改）",
             DEFAULT_CHARLIE_USERNAME),
            ("parent", "家长管理员用户名（初始值，可在面板里改）",
             DEFAULT_PARENT_USERNAME),
            ("device_id", "设备 ID", DEFAULT_DEVICE_ID),
            ("pin", "家长 PIN（4–8 位数字，只有家长知道）", ""),
        ]
        for key, label, default in fields:
            ttk.Label(frm, text=label).pack(anchor="w")
            e = ttk.Entry(frm, width=70,
                          show="•" if key == "pin" else "")
            e.insert(0, default)
            e.pack(anchor="w", pady=(0, 8))
            self.entries[key] = e

        ttk.Label(frm, text="安装位置").pack(anchor="w")
        row = ttk.Frame(frm)
        row.pack(fill="x", pady=(0, 8))
        self.dir_entry = ttk.Entry(row, width=56)
        self.dir_entry.insert(0, DEFAULT_INSTALL_DIR)
        self.dir_entry.pack(side="left")
        ttk.Button(row, text="浏览…", command=self._browse).pack(side="left", padx=6)

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=6)
        self.install_btn = ttk.Button(btns, text="安装", command=self._on_install)
        self.install_btn.pack(side="left", padx=(0, 8))
        self.uninstall_btn = ttk.Button(btns, text="卸载", command=self._on_uninstall)
        self.uninstall_btn.pack(side="left", padx=(0, 8))
        self.delete_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(btns, text="卸载时同时删除本地配置",
                        variable=self.delete_var).pack(side="left")

        self.log_box = scrolledtext.ScrolledText(frm, height=14, state="disabled",
                                                 font=("Consolas", 9))
        self.log_box.pack(fill="both", expand=True, pady=(6, 0))
        self._log(f"Attention Time OS installer {VERSION}.")
        if not is_admin():
            self._log("注意：当前不是管理员身份。点“安装”时会先请求提权。")
        self._pump()

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.dir_entry.get())
        if d:
            self.dir_entry.delete(0, "end")
            self.dir_entry.insert(0, d)

    def _log(self, msg: str) -> None:
        self.q.put(msg)

    def _pump(self):
        try:
            while True:
                msg = self.q.get_nowait()
                self.log_box.config(state="normal")
                self.log_box.insert("end", msg + "\n")
                self.log_box.see("end")
                self.log_box.config(state="disabled")
        except queue.Empty:
            pass
        self.root.after(150, self._pump)

    def _set_busy(self, busy: bool):
        state = "disabled" if busy else "normal"
        self.install_btn.config(state=state)
        self.uninstall_btn.config(state=state)

    def _on_install(self):
        if not is_admin():
            if messagebox.askyesno("需要管理员权限",
                                   "安装需要管理员权限。现在提权重新打开吗？"):
                relaunch_as_admin()
                self.root.destroy()
            return
        vals = {k: e.get().strip() for k, e in self.entries.items()}
        errors = []
        if not vals["charlie"]:
            errors.append("请填写查理的 Windows 用户名。")
        if not vals["parent"]:
            errors.append("请填写家长管理员用户名。")
        pin = vals["pin"]
        if not (pin.isascii() and pin.isdigit() and 4 <= len(pin) <= 8):
            errors.append("家长 PIN 必须是 4–8 位数字。")
        if errors:
            messagebox.showerror("请先补齐", "\n".join(errors))
            return
        self._set_busy(True)
        self._log("开始安装…（中途不要关闭窗口）")
        inst = Installer(self.dir_entry.get().strip() or DEFAULT_INSTALL_DIR,
                         self._log)

        def work():
            try:
                # Worker URL + device token are baked in (DEFAULT_* above),
                # not asked from the parent.
                inst.install(vals["charlie"], vals["parent"],
                             DEFAULT_WORKER_URL, DEFAULT_DEVICE_TOKEN,
                             pin, vals["device_id"])
                self._log("")
                self._log("安装完成！请按 TESTING.md 的清单验证：")
                self._log("  1. 用查理账号登录，右下角应出现倒计时。")
                self.log_box.after(0, lambda: messagebox.showinfo(
                    "安装完成",
                    "安装完成。\n\n下一步：用查理账号登录，确认右下角出现倒计时，"
                    "再按 TESTING.md 的清单验证锁屏 / 熄屏听书 / 外接显示器。"))
            except Exception as exc:  # noqa: BLE001 — show in plain language
                self._log(f"安装失败：{exc}")
                self.log_box.after(0, lambda e=exc: messagebox.showerror(
                    "安装失败", f"安装失败：\n\n{e}\n\n请把上面日志里的红字发给家长看。"))
            finally:
                self.log_box.after(0, lambda: self._set_busy(False))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _on_uninstall(self):
        if not is_admin():
            messagebox.showerror("需要管理员权限", "卸载也要用管理员身份运行。")
            return
        if not messagebox.askyesno("确认卸载",
                                   "要卸载 Attention Time OS 吗？\n"
                                   "服务和定时任务会被删除。"):
            return
        self._set_busy(True)
        inst = Installer(self.dir_entry.get().strip() or DEFAULT_INSTALL_DIR,
                         self._log)

        def work():
            try:
                inst.uninstall(self.delete_var.get())
                self.log_box.after(0, lambda: messagebox.showinfo("已卸载", "已卸载。"))
            except Exception as exc:  # noqa: BLE001
                self.log_box.after(0, lambda e=exc: messagebox.showerror(
                    "卸载失败", str(e)))
            finally:
                self.log_box.after(0, lambda: self._set_busy(False))

        threading.Thread(target=work, daemon=True).start()


def self_test() -> int:
    """Headless smoke test used by the build workflow: no window is opened."""
    import secrets as _secrets
    from core import base_limit_seconds, hash_pin, verify_pin
    from version import is_valid_version as _is_valid_version
    assert _is_valid_version(VERSION), f"VERSION malformed: {VERSION!r}"
    # Baked-in backend connection (v0.2.2, still current in 0.9.16): the installer must carry the
    # real Worker URL + device token, or a fresh install cannot sync.
    assert DEFAULT_WORKER_URL.startswith("https://") and \
        DEFAULT_WORKER_URL.endswith(".workers.dev"), "bad baked Worker URL"
    assert DEFAULT_DEVICE_TOKEN.startswith("OA_") and \
        len(DEFAULT_DEVICE_TOKEN) >= 20, "bad baked device token"
    assert DEFAULT_DEVICE_ID == "win-charlie-laptop"
    assert base_limit_seconds() in (90 * 60, 180 * 60), "pool math broken"
    salt = _secrets.token_bytes(16)
    assert verify_pin("123456", salt.hex(), hash_pin("123456", salt))
    for name in ("AttentionTimeAgent.exe", "AttentionTimeOverlay.exe", "nssm.exe"):
        p = bundled(name)
        assert p is not None and os.path.getsize(p) > 100_000, f"bundled {name} missing"
    print("self-test OK: core + bundled exes present")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    if os.name != "nt":
        print("AttentionTimeSetup.exe runs on Windows only.", file=sys.stderr)
        return 1
    root = tk.Tk()
    SetupApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
