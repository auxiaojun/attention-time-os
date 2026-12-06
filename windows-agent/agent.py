"""Attention Time OS — Windows agent (Phase 1).

Runs as a Windows Service under SYSTEM (via NSSM, see install.ps1).
Metering loop (1 s tick, sync every 60 s):

  every tick:
    user = active_username(); is_charlie = (user == CHARLIE_USERNAME)
    display_on = winapi.display_on()   # ALL displays off/sleep => False
    if should_count(display_on, is_charlie, parent_mode, locked):
        consumed += 1; lease_remaining -= 1
    if should_lock(...): lock_workstation() + show LockScreen (in user session)
    warnings: fire once per threshold (15/5/1 min)

  every 60 s (or immediately on lock/unlock):
    POST /heartbeat {device_id, used_seconds since last sync, display_on,
                     monotonic_ms, lease_id}
    <- {remaining_seconds, lease_id, lease_remaining_seconds, locked}
    Local remaining is authoritative only until the next heartbeat; the
    server is the source of truth for the shared pool. While offline, the
    device spends only its lease and locks when the lease hits 0.

Usernames: config.json holds INITIAL values only. The server mapping
(family_settings, edited in the parent panel) is authoritative and is
applied on every heartbeat; offline the agent keeps the last-known
mapping from state.bin. A username change never resets the pool.
Parent PIN: config.json holds the INSTALL-time PIN (salt+hash) only as
the initial value. The panel can change it (POST /parent/change-pin);
the Worker hashes the new PIN and pushes salt+hash in the heartbeat
settings, and the agent applies it to config.json on the next heartbeat
(~60 s, no reinstall). The PIN itself is never stored, logged, or sent
to the server in any form except as a fresh salt+hash from the Worker.
Parent mode: entering the correct parent PIN (PBKDF2 hash in config)
starts a temporary parent session on Charlie's desktop: metering pauses,
a banner is shown, and it auto-ends on lock / switch-user / 2-3 min idle,
after which Charlie is re-locked if his balance is still 0.
The cleanest parent use is Switch User to the parent's own account —
that session is never metered at all.

Security notes:
- Charlie must be a STANDARD user. If he is an administrator he can stop
  the service; install.ps1 checks this and refuses to continue if wrong.
- The device token is in config.json, ACL'd to SYSTEM + Administrators.
- The parent PIN is stored only as salt + PBKDF2 hash. The PIN itself is
  entered at install time via a secure prompt and never written to disk.
- No wall-clock billing anywhere: metering uses tick counts + monotonic_ms.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import (DayState, PARENT_MODE_IDLE_TIMEOUT_SECONDS,
                  RELOCK_POLL_SECONDS, base_limit_seconds, normalize_username,
                  parse_pin_mapping, parse_username_mapping, should_count,
                  should_lock, today_ny, verify_pin, warnings_to_fire)
from state import StateStore
from winapi import WinApi

def _base_dir() -> str:
    """Directory holding config/state. Frozen (PyInstaller onefile): next to
    the .exe — __file__ points into the temp extraction dir there, so it
    must NOT be used. Dev: next to this source file."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = _base_dir()
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.bin")
TICK_SECONDS = 1
SYNC_SECONDS = 60


def load_config(path: str = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("worker_url", "device_id", "device_token", "charlie_username",
                "pin_salt_hex", "pin_hash_hex"):
        if not cfg.get(key):
            raise ValueError(f"config.json is missing {key} — run install.ps1 first")
    return cfg


class SyncClient:
    def __init__(self, worker_url: str, device_id: str, device_token: str):
        self.worker_url = worker_url.rstrip("/")
        self.device_id = device_id
        self.device_token = device_token

    def _post(self, path: str, body: dict) -> dict:
        # workers.dev runs Cloudflare Browser Integrity Check: the default
        # urllib User-Agent ("Python-urllib/...") is rejected with 403/1010.
        # A descriptive app User-Agent passes BIC (per Cloudflare docs).
        req = urllib.request.Request(
            self.worker_url + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "AttentionTimeOS/1.0 (Windows)",
                     "X-Device-Token": self.device_token},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())

    def heartbeat(self, used_seconds: int, display_on: bool,
                  monotonic_ms: int, lease_id: int | None) -> dict:
        return self._post("/heartbeat", {
            "device_id": self.device_id, "used_seconds": used_seconds,
            "display_on": display_on, "monotonic_ms": monotonic_ms,
            "lease_id": lease_id})


class Agent:
    def __init__(self, config: dict, api: WinApi, client: SyncClient,
                 store: StateStore, config_path: str = CONFIG_PATH):
        self.cfg = config
        # Path of config.json (injectable for tests). Written IN PLACE on
        # PIN change so the file's NTFS ACLs (SYSTEM + Administrators
        # only, set by the installer) survive the rewrite.
        self.config_path = config_path
        self.api = api
        self.client = client
        self.store = store
        # Installer values are INITIAL only. The server mapping (panel) is
        # authoritative; the last-known server mapping in state.bin wins
        # over config when present (offline fallback after a panel change).
        self.charlie = (normalize_username(config.get("charlie_username")) or "charlie")
        self.parent_usernames: tuple[str, ...] = ()
        _p = normalize_username(config.get("parent_admin_username"))
        if _p:
            self.parent_usernames = (_p,)
        self.state = self._load_or_new_day()
        # Restore last-known server mapping from state (may be newer than
        # config if the panel changed it while we were online before).
        if self.state.charlie_username:
            self.charlie = self.state.charlie_username.lower()
        if self.state.parent_usernames:
            self.parent_usernames = tuple(p.lower() for p in self.state.parent_usernames)
        self.parent_mode = False
        self.parent_mode_since = 0.0
        self.locked = False
        self._used_since_sync = 0
        self._last_sync = time.monotonic()
        self._stop = threading.Event()
        self.overlay = None  # set by the UI thread on Windows

    def _load_or_new_day(self) -> DayState:
        today = today_ny()
        saved = self.store.load()
        if saved and saved.date == today:
            return saved
        # New day: pool resets, but the username mapping carries over —
        # a name change must never reset (or lose) the mapping.
        return DayState(date=today, base_seconds=base_limit_seconds(),
                        lease_remaining_seconds=0,
                        charlie_username=self.charlie,
                        parent_usernames=self.parent_usernames)

    def apply_settings(self, payload: object) -> bool:
        """Apply the server username mapping. Returns True if it changed.
        Pool balance is untouched (family-level). Called on every
        successful heartbeat; offline, the last-known mapping stays."""
        parsed = parse_username_mapping(payload)
        if parsed is None:
            return False
        charlie, parents = parsed
        changed = (charlie != self.charlie or parents != self.parent_usernames)
        if changed:
            self.charlie = charlie
            self.parent_usernames = parents
            self.state.charlie_username = charlie
            self.state.parent_usernames = parents
            self.store.save(self.state)
        return changed

    def _save_config(self) -> None:
        """Rewrite config.json IN PLACE (same file, so its NTFS ACLs set
        by the installer — SYSTEM + Administrators only — are preserved).
        Never write the PIN itself; only salt+hash live in this file."""
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=2)

    def apply_pin(self, payload: object) -> bool:
        """Apply a server PIN mapping ({pin_salt_hex, pin_hash_hex}).
        Returns True if the PIN changed. The new PIN takes effect
        immediately in memory and is persisted to config.json; the pool
        and lease are untouched. If the server sent no PIN (old Worker
        or PIN never changed in the panel) the local PIN is unchanged.
        The file is written BEFORE memory is updated, so a failed write
        leaves the old PIN active and the next heartbeat retries."""
        parsed = parse_pin_mapping(payload)
        if parsed is None:
            return False
        salt_hex, hash_hex = parsed
        if (salt_hex == self.cfg.get("pin_salt_hex")
                and hash_hex == self.cfg.get("pin_hash_hex")):
            return False
        new_cfg = dict(self.cfg)
        new_cfg["pin_salt_hex"] = salt_hex
        new_cfg["pin_hash_hex"] = hash_hex
        old_cfg = self.cfg
        try:
            self.cfg = new_cfg
            self._save_config()
        except OSError as exc:
            self.cfg = old_cfg
            print(f"warning: could not persist new parent PIN ({exc}); "
                  "keeping the old PIN, will retry on the next heartbeat",
                  file=sys.stderr)
            return False
        return True

    def is_parent(self) -> bool:
        return self.api.active_username().lower() in self.parent_usernames

    def is_charlie(self) -> bool:
        return self.api.active_username().lower() == self.charlie

    def tick(self) -> None:
        """One 1-second metering tick. Pure logic except for winapi reads."""
        # Day rollover at midnight NY time. Pool resets; mapping carries over.
        today = today_ny()
        if today != self.state.date:
            self.state = DayState(date=today, base_seconds=base_limit_seconds(),
                                  charlie_username=self.charlie,
                                  parent_usernames=self.parent_usernames)
            self._used_since_sync = 0
            self.locked = False
        # Parent mode expiry: lock / switch / idle.
        if self.parent_mode:
            idle = self.api.last_input_idle_ms() / 1000.0
            if self.api.is_workstation_locked() or idle >= PARENT_MODE_IDLE_TIMEOUT_SECONDS:
                self.end_parent_mode()
        display_on = self.api.display_on()
        charlie = self.is_charlie()
        prev_remaining = self.state.remaining  # before this tick's spend
        if should_count(display_on, charlie, self.parent_mode, self.locked):
            self.state.consumed_seconds += 1
            self.state.lease_remaining_seconds = max(0, self.state.lease_remaining_seconds - 1)
            self._used_since_sync += 1
        for t in warnings_to_fire(prev_remaining, self.state.remaining):
            self._warn(t)
        if should_lock(self.state.remaining, self.state.lease_remaining_seconds,
                       self.state.parent_locked, charlie, display_on,
                       lease_issued=self.state.lease_id is not None):
            self.do_lock()
        elif self.locked and self.state.remaining > 0 and not self.state.parent_locked:
            # Remote add-time cleared the lock: the overlay is dismissed by
            # the UI thread when it next polls; here we just clear the flag.
            self.locked = False

    def do_lock(self) -> None:
        if self.locked:
            return
        self.locked = True
        self.api.lock_workstation()
        # The full-screen LockScreen runs in the user session (overlay.py);
        # if it is somehow dismissed, the re-lock loop below re-locks.
        if self.overlay is not None:
            self.overlay.show_lock(self.try_parent_pin)

    def relock_loop(self) -> None:
        """If Charlie unlocks with his own PIN while balance is 0, re-lock
        within ~1-2 s. Runs as a background thread."""
        while not self._stop.is_set():
            time.sleep(RELOCK_POLL_SECONDS)
            if (self.locked and self.is_charlie()
                    and not self.api.is_workstation_locked()
                    and not self.parent_mode):
                self.api.lock_workstation()

    def try_parent_pin(self, pin: str) -> bool:
        if verify_pin(pin, self.cfg["pin_salt_hex"], self.cfg["pin_hash_hex"]):
            self.start_parent_mode()
            return True
        return False

    def start_parent_mode(self) -> None:
        self.parent_mode = True
        self.parent_mode_since = time.monotonic()
        self.locked = False

    def end_parent_mode(self) -> None:
        self.parent_mode = False
        # Back to Charlie's rules immediately: if his balance is still 0,
        # the next tick re-locks. Never refill the pool from parent use.
        if self.is_charlie():
            self.tick()

    def sync(self) -> None:
        """Heartbeat. On failure (offline) keep counting against the lease;
        the lease is the only spendable credit while offline."""
        try:
            resp = self.client.heartbeat(
                self._used_since_sync, self.api.display_on(),
                self.api.monotonic_ms(), self.state.lease_id)
        except (urllib.error.URLError, TimeoutError, OSError):
            return  # offline: lease enforcement continues locally
        self._used_since_sync = 0
        self._last_sync = time.monotonic()
        if resp.get("ok"):
            # Server username mapping wins; takes effect from the next
            # tick (~60 s after the panel save, no restart/reinstall).
            # If the server sent no settings (old Worker), keep last-known.
            if "settings" in resp:
                self.apply_settings(resp.get("settings"))
                # Same heartbeat also carries a changed parent PIN, if the
                # panel set one. Old PIN stops working as soon as this
                # applies; pool and lease are untouched.
                self.apply_pin(resp.get("settings"))
            self.state.lease_id = resp.get("lease_id")
            self.state.lease_remaining_seconds = int(resp.get("lease_remaining_seconds", 0))
            # Server balance wins over the local estimate for the pool total;
            # consumed is authoritative server-side, so re-derive it.
            if "consumed_seconds" in resp:
                self.state.consumed_seconds = int(resp["consumed_seconds"])
            if "locked" in resp:
                self.state.parent_locked = bool(resp["locked"])
            self.store.save(self.state)

    def _warn(self, threshold_seconds: int) -> None:
        if threshold_seconds in self.state.warnings_fired:
            return
        self.state.warnings_fired = tuple(sorted(set(self.state.warnings_fired) | {threshold_seconds}))
        self.store.save(self.state)
        if self.overlay is not None:
            self.overlay.warn(threshold_seconds)

    def run(self) -> None:
        # Get a lease before metering anything: otherwise a fresh start
        # with lease_remaining == 0 would lock immediately (see core).
        self.sync()
        threading.Thread(target=self.relock_loop, daemon=True).start()
        while not self._stop.is_set():
            self.tick()
            if time.monotonic() - self._last_sync >= SYNC_SECONDS:
                self.sync()
                self.store.save(self.state)
            time.sleep(TICK_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        self.store.save(self.state)


def main() -> int:
    config = load_config()
    api = WinApi()
    client = SyncClient(config["worker_url"], config["device_id"], config["device_token"])
    agent = Agent(config, api, client, StateStore(STATE_PATH))
    # Overlay runs in the user session; the SYSTEM service starts it via a
    # scheduled task (see install.ps1) that launches overlay_host.py.
    # When run interactively (testing), start it inline if Tkinter is present.
    if os.name == "nt" and "--no-ui" not in sys.argv:
        try:
            from overlay import CountdownOverlay
            import threading as _t

            def _on_screen_off():
                api.screen_off_mode()

            def _on_parent():
                pass  # PIN entry lives on the LockScreen, not the countdown.

            overlay = CountdownOverlay(_on_screen_off, _on_parent)
            agent.overlay = overlay  # type: ignore[attr-defined]
            _t.Thread(target=overlay.run, daemon=True).start()
        except Exception as exc:  # Tkinter unavailable: service still meters/locks
            print(f"overlay unavailable ({exc}); continuing headless", file=sys.stderr)
    agent.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
