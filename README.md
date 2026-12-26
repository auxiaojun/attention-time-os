# Attention Time OS — Windows Phase 1

**Status: code + docs only. NOT deployed, NOT installed on any real machine.**
Source of truth: `~/workspace/proactivity/attention-time-os-requirements-v01.md`
(2026-12-06) and the Attention Time OS section of `~/MEMORY.md`.
Build date: 2026-12-06. Target user: Charlie, 13. First device: Windows laptop.

## 1. What Phase 1 does (and does not do)

### Does
- Shared daily pool, Mon–Fri **90 min**, Sat–Sun **180 min**, admin-adjustable,
  reset at midnight **America/New_York**, shared across devices (Windows now,
  Xiaomi / iPad later — their agents do not exist yet).
- Meters only visual Attention Time: screen ON counts, screen OFF counts **0**,
  even if whitelisted audio is playing.
- Screen OFF = the OS reports **ALL** displays off/sleep
  (`GUID_CONSOLE_DISPLAY_STATE`). **Brightness 0 is NOT screen off.**
  External monitor still on = counts. How it is actually observed
  (2026-12-06 fix — the old in-memory flag was never updated by anything,
  so the service always thought the screen was on): the user-session
  overlay registers `WM_POWERBROADCAST` /
  `RegisterPowerSettingNotification` for that GUID and writes every change
  to `%ProgramData%\AttentionTimeOS\display_state.json`; the SYSTEM service
  polls that file once a tick. Stale (>10 s), missing or corrupt reports
  count as display ON (fail closed). Killing the overlay therefore cannot
  grant free time — within 10 s the service reverts to counting. The
  熄屏听 button powers ALL displays off through the OS (`SC_MONITORPOWER`),
  which is what makes the notification fire for both the laptop screen
  and the external monitor. Known limit: the file is user-writable by
  design, so a user who finds it could forge "off" — see §7.
- Windows audio whitelist: **LX Music** (screen-off only; screen-on listening
  still counts). Edited per-device in the parent panel / D1.
- Only Charlie's Windows session is metered. Parent admin sessions are exempt:
  they do not consume the pool and do not refill it. The service runs as
  **SYSTEM** and tracks the active foreground user by session/username.
- Usernames are configurable, not fixed: the super-admin username(s) and
  Charlie's username are editable in the parent panel ("账号设置", see §4).
  The installer only supplies INITIAL values. A panel change takes effect
  on the laptop within ~60 s (next heartbeat), with no reinstall and no
  pool reset; offline, the agent keeps the last-known mapping.
- At 0: force **Win+L lock** + a full-screen lock overlay requiring the
  **parent PIN**. If Charlie unlocks with his own PIN while balance is 0,
  the service re-locks within 1–2 s. Parent using **Switch User** to their
  own account is the cleanest path; a parent-PIN unlock of Charlie's session
  is a temporary parent mode that auto re-locks on lock / switch-user /
  2–3 min idle (banner shown). Parent can also add time remotely from the
  parent panel and the lock clears automatically. Next day auto-restores.
- Warnings at **15 / 5 / 1 min** remaining + persistent bottom-right
  countdown overlay, with an explicit **熄屏听** button that powers all
  displays off (audio keeps playing, metering pauses).
- Pause from the parent panel (see §6): **暂停计时** stops metering but
  does **not** lock the computer — Charlie keeps using it, nothing is
  deducted, no warnings fire, and the overlay shows 已暂停 with the frozen
  remaining time. Per-day only: a new day always starts unpaused, so a
  pause can never leak into tomorrow and silently eat a day. Takes effect
  within ~60 s (next heartbeat); offline, the laptop keeps the last-known
  pause state from `state.bin`. Add-time / lock still work while paused;
  pausing does **not** unlock a machine that is already locked at 0.
- Offline: keeps counting with the **monotonic clock only**
  (`GetTickCount64`, never the system clock). Offline lease: when online the
  server issues only **30 min** of local credit per device, renewed every
  minute while online; fully offline, the device locks when its lease is
  exhausted and reconciles actual usage on reconnect.
- **Changing the system date/time gives no extra time (2026-12-06 fix).**
  The pool day is anchored to (server NY date, server unix time, monotonic
  ms) from the last heartbeat (`DayState.anchor_*` in `state.bin`); the day
  advances only when monotonic elapsed time carries the anchor past NY
  midnight, or when a heartbeat returns a newer server date. Moving the
  system date offline is logged as a tamper warning and ignored. After a
  reboot (monotonic clock resets) the anchor date is held until the next
  heartbeat re-anchors from the server — fail closed, never a free day.
  Changing the system time still needs admin (UAC) as a separate layer,
  but it is no longer load-bearing.
- **Safe Mode does not run unmetered (2026-12-06).** The installer
  registers the `AttentionTimeOS` service under the SafeBoot Minimal +
  Network keys, so the service also starts in Safe Mode (with and
  without networking). The agent detects Safe Mode
  (`GetSystemMetrics(SM_CLEANBOOT)`) and removes the first-heartbeat
  lease grace there — a Safe Mode boot with no lease credit locks
  instead of getting a free window. Safe Mode itself is NOT disabled
  (recovery still works). In Safe Mode there is no overlay UI, so the
  parent PIN cannot be typed on a lock screen there — unlock by logging
  in as the parent (Switch User) or by adding time in the panel.
- **Parent PIN brute-force lockout (2026-12-06).** 5 consecutive wrong
  PINs lock PIN entry for 5 minutes, doubling per block (5 → 10 → 20 →
  30 min, capped at 30 min). While locked out the lock screen shows a
  countdown and the submit button is disabled; even the correct PIN is
  rejected until the lockout ends. A correct PIN resets everything
  immediately. The lockout persists in `state.bin` — restarting the
  overlay or the agent does not clear it. The panel PIN-change path
  (panel-password auth) is unaffected. Failed attempts never log the PIN.
- **Version is visible everywhere (2026-12-06).** `version.py`
  (`APP_VERSION`, this build: **0.9.15**) is the single source of truth —
  whoever changes code bumps it in the SAME batch. It is shown in the
  installer window title, on the countdown overlay (small text under the
  countdown) and on the lock screen, sent on every heartbeat, stored per
  device in D1, and shown in the parent panel's device table
  ("笔记本版本 vX.Y.Z"; a device that never reported one shows
  "未知（旧版）"). The previous released exe was effectively 0.1.0.
- No earn-time mechanism.
- Free stack only: Cloudflare Workers (sync API) + D1 + Pages. No paid service.

### Does NOT do (explicitly out of scope for Phase 1)
- **Browser-tab video detection (Phase 1.1).** Phase 1 counts *all* screen-on
  time in Charlie's session, including a browser tab playing YouTube in the
  background. It does not inspect browser tabs or foreground windows.
- **Courseware exemption on Windows (iPad-focused).** ClassIn /
  charlie-mentor-v2 / ixl.com exemption is designed for iPad. On Windows
  Phase 1 there is no exemption: all screen-on time counts, except
  screen-off audio. Do not assume a Windows lesson is free — if a Windows
  lesson must be exempt, that is a Phase 1.1 decision (foreground-window
  allow-list + tab monitoring, see §8).
- **Xiaomi / iPad agents.** Not in this folder.
- **Multi-monitor power-off detection by hardware button.** See §7.

## 2. Architecture (text diagram)

```
Charlie's Windows laptop (SYSTEM service)
┌─────────────────────────────────────────────────────────┐
│ agent.py (1 s tick, 60 s sync)                          │
│  core.py      pool math / lease / warnings / PIN hash    │
│  winapi.py    GetTickCount64, display state,            │
│               active user, LockWorkStation, SC_MONITORPOWER
│               Safe Mode detect + SafeBoot registry      │
│  display_state.py  display power report file (overlay → │
│               service), GUID parse, fail-closed reads   │
│  service_status.py  status.json + lock.json + lock-UI   │
│               heartbeat (service → overlay), fail-closed │
│  pin_pipe.py  named-pipe PIN verify (overlay → service) │
│  version.py   APP_VERSION — single source of truth      │
│  state.py     DayState, DPAPI-encrypted state.bin       │
│  overlay.py   Tkinter countdown (bottom-right) +        │
│               full-screen LockScreen (parent PIN)       │
│  overlay_host.py  UI process in the user session        │
│       │  HTTPS, X-Device-Token, every 60 s              │
└───────┼─────────────────────────────────────────────────┘
        ▼
Cloudflare Worker (src/index.ts) + D1
  daily_pool / pool_adjustments / usage_events / leases
  /devices /families /parent_actions /whitelist /pause_state
  GET /pool · POST /heartbeat · POST /parent/add-time
  POST /parent/lock · POST /parent/pause · GET /parent/status
  GET /parent/settings · POST /parent/settings  (usernames, panel-editable)
        ▲
        │  HTTPS, X-Parent-Token (sessionStorage only)
Parent panel (parent-panel/index.html, Cloudflare Pages)
  remaining pool · per-device usage · add/subtract time
  lock now / unlock · pause / resume · daily-limit editor · whitelist view
```

Anti-double-spend, in one line: the server only ever hands a device a
30-min lease; the pool balance is `base + adjustments − SUM(usage_events)`,
computed server-side from its own clock.

## 3. Install (parent, on the Windows laptop — run as Administrator)

Prerequisites (needed from the user, see §9):
1. Charlie's exact Windows username, parent admin username. Charlie must be
   a **standard user** — install.ps1 refuses if he is in Administrators.
2. A Cloudflare account (free). Deploy the Worker first:
   `cd cloudflare && wrangler d1 create attention-time-os`
   then fill `database_id` in `wrangler.toml`, apply `schema.sql`,
   create the parent + device tokens (hashes only in D1, see
   `cloudflare/README.md`), `wrangler deploy`. Note the Worker URL.
3. Python 3.11+ on the laptop PATH (agent uses stdlib only — no pip packages).
4. NSSM (`winget install NSSM.NSSM`) for a real service; without it the
   installer falls back to a Scheduled Task as SYSTEM (weaker: easier to
   spot, but still not stoppable by a standard user).

Install:
```powershell
# PowerShell as Administrator, in windows-agent\ :
.\install.ps1
# It prompts for: Charlie username (INITIAL value only), parent username
# (INITIAL value only), Worker URL, device token, and a parent PIN
# (4-8 digits, secure prompt).
# The PIN is stored only as salt + PBKDF2-HMAC-SHA256 hash.
# Usernames can be changed later in the parent panel — see §4.
```

Deploy the parent panel (Cloudflare Pages, free):
```bash
# Pages > Create > Upload assets, upload parent-panel/ (index.html only),
# or: npx wrangler pages deploy parent-panel --project-name attention-time-os-panel
```

Verify with the checklist in `TESTING.md` before calling it live.
Uninstall: `.\uninstall.ps1` (as Administrator; add `-DeleteData` to also
remove local config/state — server history in D1 is untouched).

## 4. Usernames are editable in the parent panel (not fixed at install)

- The installer / setup GUI asks for Charlie's username and the parent
  admin username, but those are **INITIAL values only** — they seed
  `config.json` and the `family_settings` row in D1.
- To change either one later, open the parent panel → **账号设置** card:
  fill in 查理用户名 (one name) and 超级管理员用户名 (up to 4 names,
  comma-separated, e.g. `xiaojun, hui`), click 保存账号设置.
- Effect: the Worker stores the new mapping in `family_settings` and
  returns it on every `GET /pool` / `POST /heartbeat`. The Windows agent
  applies it on its next heartbeat — **within ~60 s, no restart, no
  reinstall**. From the next tick, the old Charlie username is no longer
  metered and the new one is. The shared pool is family-level
  (`usage_events` are keyed by `device_id`, not username), so a rename
  **does not reset** today's remaining balance.
- Offline: if the laptop cannot reach the Worker, the agent keeps using
  the last-known mapping saved in its encrypted local `state.bin` until
  it reconnects. A panel change made while the laptop is offline takes
  effect on its first heartbeat after reconnect.
- Validation: usernames are 1–64 chars, no `/ \ : * ? " < > |` or control
  characters; 1–4 super-admin usernames. Invalid values are rejected by
  both the Worker and the panel with a plain-Chinese message.

## 5. How the parent PIN is set / used (changeable in the panel)

- Set once at install via a secure prompt. Never written to disk, never
  logged. Stored as `pin_salt_hex` + `pin_hash_hex` in `config.json`
  (ACL: SYSTEM + Administrators only).
- Used in exactly two places: the full-screen LockScreen on the laptop, and
  (indirectly) nowhere else — the parent panel uses the separate parent
  *token*, not the PIN.
- **To change the PIN later, use the parent panel → 修改家长 PIN card:**
  enter the new PIN twice (4–8 digits) and save. The Worker hashes it
  (PBKDF2-HMAC-SHA256, 200_000 iterations — the same parameters as the
  agent's `core.hash_pin`) and stores only salt+hash in the new
  `pin_settings` table in D1. The Windows agent picks the new salt+hash up
  on its next heartbeat — **within ~60 s, no restart, no reinstall** —
  writes it into `config.json` (in place, so the file's ACLs survive),
  and the old PIN stops working immediately. The shared pool and lease
  are untouched. No reinstall is needed to change the PIN.
- The PIN itself is never stored, logged, or returned by the server: the
  panel never receives the hash (`GET /parent/status` returns usernames
  only); only the device gets salt+hash in its heartbeat settings.
- There is no "forgot PIN" recovery on the laptop by design. If the PIN
  is lost, log into the panel (the panel password is separate from the
  PIN) and set a new PIN in the 修改家长 PIN card — no reinstall needed.
  Reinstalling also sets a new install-time PIN, but it is no longer the
  only way.
- **Brute-force lockout:** 5 consecutive wrong PINs lock PIN entry for
  5 minutes, doubling per block (5 → 10 → 20 → 30 min cap). While locked
  out the lock screen shows "输错太多次，请 X 分钟后再试。" with a
  countdown and the submit button disabled; even the correct PIN is
  rejected until it ends. A correct PIN resets it. The lockout survives
  overlay/agent restarts (persisted in `state.bin`) and day rollovers.
  Changing the PIN in the panel while locked out still works (different
  auth), but the new PIN also cannot be used until the lockout ends.

## 6. Pause (parent panel) — stops the clock, does not lock

- In the parent panel, the status card has a **暂停计时 / 恢复计时**
  button (toggle) plus a status line (计时中 / 已暂停). The note under it
  reads: "暂停只停计时，不锁电脑".
- **What pause does:** the Windows agent stops deducting time
  (`should_count` returns False while paused), fires no warnings, and
  does not lock for time expiry. Charlie keeps using the computer
  normally; the overlay shows **已暂停 · 剩余 HH:MM:SS** with the frozen
  balance. Remote add-time and parent lock still work while paused.
- **What pause does not do:** it does not lock the screen (that is the
  separate 立即锁定 button / `POST /parent/lock`), and it does not unlock
  a machine that is already locked at 0 — pausing only freezes the
  remaining balance; an exhausted day still needs add-time or tomorrow.
- **Scope:** per-day only. The flag is stored in D1 (`pause_state`, one
  row per NY date; `POST /parent/pause {paused: bool}`, parent-token
  auth). A new date has no row and therefore starts **unpaused** — a
  pause can never leak into tomorrow and silently eat a day. The agent
  adopts the flag on its next heartbeat (**within ~60 s, no reinstall**);
  offline it keeps the last-known flag from its encrypted local
  `state.bin` until it reconnects. Charlie has no pause control on the
  laptop; pause can only be set and cleared from the panel.
- **No duration:** it is a manual toggle until the parent resumes it (or
  midnight resets it). There is no "pause for N minutes" setting.

## 7. Known limits (read before installing)

1. **External monitor powered off by its own button.** Windows may still
   report the display as attached even after its power button is pressed.
   Phase 1 treats the OS display-power state as authoritative. Mitigation:
   use the overlay's 熄屏听 button, which sends `SC_MONITORPOWER` to power
   all displays off through the OS — that state *is* detectable.
2. **No browser-tab or foreground-window inspection.** See §1: background
   YouTube in a tab counts (correctly, as screen-on time), but the agent
   cannot tell *which* tab is playing. A lesson in a browser tab is not
   exempt on Windows in Phase 1.
3. **Overlay ↔ service IPC (v0.2.2, production).** The service writes
   `%ProgramData%\AttentionTimeOS\status.json` every tick (remaining,
   paused, locked, date, agent_version — no sensitive data) and
   `lock.json` as the lock signal; the user-session overlay polls both
   once a second. A stale (>10 s) status shows "剩余 --:--", never a
   stale countdown. The parent PIN is verified over the named pipe
   `\\.\pipe\AttentionTimeOS` by the service's `try_parent_pin`
   (PBKDF2 + brute-force lockout); the overlay never sees the PIN
   hash and the plaintext PIN is never written to a file. Pipe
   unreachable → the lock screen shows "服务未响应，请用家长账号登录
   或面板加时". While the lock screen is up, the overlay writes a
   `lock_ui.json` heartbeat once a second and the service's re-lock
   loop pauses, so the parent has time to type the PIN after Charlie
   unlocks the workstation; killing the overlay stops the heartbeat
   and the re-lock resumes within ~4 s. The lock itself is still
   enforced by Win+L + re-lock — the files and the pipe are UI
   signals only, never the enforcement.
4. **Display-state file is user-writable by design.** The overlay (user
   session) must be able to write
   `%ProgramData%\AttentionTimeOS\display_state.json`, so a user who
   finds the file could forge `{"on": false}` and pause metering. That
   takes knowing the undocumented location + format, and it is NOT a
   lock bypass (a locked machine stays locked). The proper hardening is
   a service-side WinSta0 power watcher (Phase 1.1, see §8) that needs
   no shared file.
5. **Service fallback.** Without NSSM the agent runs as a Scheduled Task as
   SYSTEM. It still cannot be stopped by a standard user, but it is more
   visible in Task Scheduler than a service — and a task does NOT run in
   Safe Mode, so the Safe Mode protection only applies to the service
   path (the exe installer always bundles NSSM, so this is the fallback
   only).
6. **iPad / Xiaomi do not share the pool yet.** Until their agents exist,
   time spent on those devices is not deducted from this pool. Do not treat
   the panel total as the whole household total until Phase 2.
7. **Token-only auth.** Anyone with the parent token can change the pool.
   Keep tokens in the parent's password manager; rotate by updating the
   hash rows in D1 if one leaks.

## 8. Phase 1.1 candidates (not built)

- Service-side WinSta0 power watcher: a hidden window on the interactive
  window station owned by the SYSTEM service, receiving
  GUID_CONSOLE_DISPLAY_STATE directly — removes the shared display-state
  file and its forgery caveat (§7.4).
- Named-pipe IPC between service and overlay; overlay warnings that cannot
  be dismissed by Charlie; showing the LockScreen (with PIN entry +
  lockout countdown) in production service mode, not just interactive runs.
- Foreground-window + browser-tab monitoring (extension reporting the active
  tab URL) and a Windows courseware allow-list, with the strict rule from
  requirements §6 (sole visible window, no split-screen / PiP / background
  video).

## 9. What is needed from the user before install

- Charlie's exact Windows username; parent admin username — as INITIAL
  values only (see §4: both are editable later in the parent panel).
- Confirmation that Charlie is a standard user (and that he does not know
  any admin password).
- A Cloudflare account (free) — or confirmation that one already exists.
- The parent PIN (chosen at install time, not sent in chat).

## 10. Files

```
windows-phase1/
  README.md                  this file
  TESTING.md                 what was verified on Linux vs must-verify on Windows
  cloudflare/
    wrangler.toml  schema.sql  src/index.ts  README.md
    tests/worker-pause-test.mjs  worker-pin-test.mjs  worker-version-test.mjs
  windows-agent/
    agent.py  core.py  winapi.py  state.py  overlay.py  overlay_host.py
    display_state.py  service_status.py  pin_pipe.py  version.py
    setup_gui.py
    config.json.example  install.ps1  uninstall.ps1
    tests/test_core.py  tests/test_display.py  tests/test_ipc.py
  parent-panel/index.html
```

Version rule: **whoever changes code bumps `windows-agent/version.py`
`APP_VERSION` in the SAME batch** — the installer, overlay, lock screen
and panel all read from that one value, so the user can always see which
build is running. The current build is **v0.9.15** (includes PIN change,
date anchor, Pause, Safe Mode, PIN lockout, display monitoring, the
production countdown/lock IPC: status.json + named-pipe PIN unlock, the
baked-in Worker URL + device token in the installer, and the panel
add-time unlock fix: the agent now adopts the server's
`remaining_seconds` on every heartbeat).

v0.9.15
