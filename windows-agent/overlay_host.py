"""Overlay host: runs in the logged-on user session (Scheduled Task at logon).

The SYSTEM service cannot draw windows on the user's desktop, so this
small process owns the Tkinter UI and talks to the service only via the
local state file / a loopback heartbeat. Phase 1 keeps it simple: it
reads state.bin (via state.py) once a second and updates the countdown;
lock / PIN handling is done by the service, which launches the LockScreen
through this host when it writes a `lock_requested` marker file.
Full IPC is a Phase 1.1 item; see README "Known limits".
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def _base_dir() -> str:
    """Frozen (PyInstaller onefile): next to the .exe. Dev: next to source."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


STATE_PATH = os.path.join(_base_dir(), "state.bin")


def main() -> int:
    if os.name != "nt":
        print("overlay_host.py runs on Windows only.", file=sys.stderr)
        return 1
    from overlay import CountdownOverlay
    from state import StateStore
    from winapi import WinApi

    api = WinApi()
    store = StateStore(STATE_PATH)

    def on_screen_off():
        api.screen_off_mode()

    def on_parent():
        pass  # PIN entry lives on the LockScreen, not the countdown.

    overlay = CountdownOverlay(on_screen_off, on_parent)

    def poll():
        try:
            st = store.load()
            if st is not None:
                overlay.set_remaining(st.remaining)
        except Exception:
            pass
        overlay.root.after(1000, poll)

    overlay.root.after(1000, poll)
    overlay.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
