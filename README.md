# Attention Time OS — Windows Phase 1 

Parental attention-time control for Charlie (13). Windows laptop first;
Xiaomi / iPad later. Free stack only: Cloudflare Workers + D1 + Pages.

**User-facing installer: download `AttentionTimeSetup.exe` from the
[latest release](https://github.com/auxiaojun/attention-time-os/releases/tag/v0.1-windows),
right-click → Run as Administrator, answer the prompts. No Python, no
PowerShell, no manual NSSM step. See `windows-agent/INSTALL_EXE.md`
in the workspace (or the release notes) for the exact steps.**

## What it does

- Shared daily pool: Mon–Fri 90 min, Sat–Sun 180 min (admin-adjustable),
  reset at midnight America/New_York.
- Meters only visual Attention Time: screen ON counts, screen OFF counts 0
  even if whitelisted audio (LX Music) is playing. Screen OFF = the OS
  reports ALL displays off/sleep — brightness 0 is NOT screen off.
- Only Charlie's Windows session is metered; parent admin sessions are exempt.
- At 0: Win+L lock + full-screen lock overlay (parent PIN). Charlie unlocking
  with his own PIN while balance is 0 re-locks within 1–2 s.
- Warnings at 15 / 5 / 1 min + bottom-right countdown overlay.
- Offline: monotonic clock only (`GetTickCount64`); 30-min lease per device,
  renewed while online; locks when the lease is exhausted offline.
- No earn-time mechanism.

## Layout

```
windows-agent/
  agent.py  core.py  winapi.py  state.py  overlay.py  overlay_host.py
  setup_gui.py        # Tkinter GUI installer -> AttentionTimeSetup.exe
  config.json.example install.ps1  uninstall.ps1
  tests/test_core.py
.github/workflows/build-windows.yml   # PyInstaller build on windows-latest
```

## Build

Push to `main` builds the three exes (artifact `windows-exes`). Push a
commit whose message contains `[release]` to also publish Release
`v0.1-windows` with the exes attached.

## Known limits

- Unsigned exe: Windows SmartScreen will warn — click More info → Run anyway.
- Phase 1 counts all screen-on time in Charlie's session (no browser-tab
  inspection, no Windows courseware exemption) — see workspace README.
- Final verification must be done on the real laptop (see TESTING.md in the
  workspace): service as SYSTEM, lock/re-lock, LX Music screen-off,
  external monitor, offline lease.
