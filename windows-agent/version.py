"""Attention Time OS — Windows agent version, single source of truth.

RULE (2026-12-06, user requirement, same as the PWA rule): every change
must be identifiable by version on the installed app, so the user can
confirm which build is actually running. Whoever changes code in a batch
bumps APP_VERSION in the SAME batch — never in a later one, never in a
separate commit. The version is shown in:
  - the installer window title (setup_gui.py / install.ps1),
  - the countdown overlay and the lock screen (overlay.py),
  - every heartbeat (agent.py sends agent_version; the Worker stores it
    on the devices row and the parent panel shows it per device).

Version scheme: plain MAJOR.MINOR.PATCH (e.g. "0.2.0"). The released exe
before this batch was effectively 0.1.0 (setup_gui said "0.1-windows").
"""
from __future__ import annotations

import re as _re

APP_VERSION = "0.9.52"  # based on v0.9.33; 0.9.34-0.9.51 audit-loop builds were discarded, never installed

_VERSION_RE = _re.compile(r"^\d+\.\d+\.\d+$")


def is_valid_version(value: object) -> bool:
    """True iff value is a MAJOR.MINOR.PATCH string like "0.2.0"."""
    return isinstance(value, str) and _VERSION_RE.match(value) is not None
