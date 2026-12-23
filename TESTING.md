# TESTING.md — Windows Phase 1

## What was actually verified on Linux (2026-12-06, this build)

Run in `windows-agent/`:

```bash
python3 -m py_compile agent.py core.py winapi.py state.py overlay.py overlay_host.py display_state.py service_status.py pin_pipe.py version.py setup_gui.py
python3 -m unittest discover -s tests -v
```

Results recorded at build time (re-run to confirm on your machine):

- `py_compile`: all eleven Python files compile. `overlay.py` is imported
  by the tests with `tkinter` mocked (the real `tkinter` module is not
  available on this Linux box); `agent.py` guards its Tkinter import
  behind `os.name == "nt"`.
- `test_core.py` + `test_display.py` + `test_ipc.py` +
  `test_installer_defaults.py`: **176 tests, all
  passing** (was 175). New coverage in this build (v0.3.5,
  parent button PIN dialog + parent_mode in status; includes
  v0.3.4 power-saving black cover):
  - 家长 button opens PIN dialog (was a no-op stub); granted
    starts parent mode, countdown shows 家长模式.
  - Previous build (v0.3.4, power-saving black cover):
  - 熄屏听: black cover + external monitor DDC/CI off (VCP 0xD6=4,
    never 5) + internal panel brightness saved/set 0/restored,
    serialized with generation guard against rapid toggle races.
  - Previous build (v0.3.3, black-cover 熄屏听):
  - S0-only laptop sleeps whole machine on display-off (verified
    live; awake-hold did not stop it), so 熄屏听 covers every
    monitor black and reports "off" manually; any input dismisses
    and metering resumes; OS notifications cannot flip the report
    while the cover is up.
  - Previous build (v0.3.2, awake-hold for 熄屏听):
  - Watcher holds ES_SYSTEM_REQUIRED (dedicated thread) before
    displays power off so Modern Standby cannot sleep the machine
    and stop the music; released on display-on, 4h safety cap.
  - Installer starts the overlay in the current session after an
    overwrite install (task alone only fires at logon).
  - Previous build (v0.3.1, overlay task settings):
  - Overlay task: MultipleInstances Parallel (IgnoreNew default
    gave the countdown only to the first logged-on user), battery
    start allowed, no 72h limit — in setup_gui.py and install.ps1.
  - Only the foreground session's watcher writes display_state.
  - Previous build (v0.3.0, multi-monitor overlay):
  - Countdown window on every monitor and lock-screen covers on
    non-primary monitors (per-user display arrangement hid the
    countdown on the dark laptop panel in Charlie's account).
  - Previous build (v0.2.9, WTSINFOEXW offset fix):
  - parse_session_info_ex reads SessionFlags at +16 (Level1 starts
    at +8); the old +12 read SessionState=0/WTSActive as "locked",
    freezing the countdown in Charlie's unlocked session.
  - Previous build (v0.2.8, gate diagnostics):
  - Heartbeat carries diag (console username, raw SessionFlags,
    lock/display gate inputs); Worker stores + returns it
    (`cloudflare/tests/worker-diag-test.mjs`, 11 checks).
  - Previous build (v0.2.7, copy-over-running-exe fix):
  - Copy renames a locked exe aside and retries; prepare waits for
    old processes to actually exit; installer fields pre-filled
    (charl / xiaoj / D: install dir) except the PIN.
  - Previous build (v0.2.6, reinstall fix):
  - Reinstall removes the existing service + tasks before
    registering, nssm install failure is logged with its error, and
    the running check uses status.json freshness + version instead
    of parsing localized schtasks text.
  - Previous build (v0.2.5, session-0 fix):
  - Console user / lock state / lock action go through WTS, idle
    comes from the overlay report, and the display watcher refreshes
    its report periodically (source guards + idle-report logic).
  - Previous build (v0.2.4, installer ACL fix):
  - Directory ACLs carry (OI)(CI) inheritance flags, config.json ACLs
    never include Users, dir ACLs are applied before config ACLs,
    reinstall prepares the existing install (stop service, kill
    overlay, repair ACLs) before copying, and install refuses a
    username that does not exist on the PC.
  - Previous build (v0.2.3, panel add-time unlock):
  - Remaining sync: heartbeat `remaining_seconds` is adopted (derived
    into local adjustments after `consumed_seconds`); a panel add-time
    raises local remaining and unlocks a locked laptop on the next tick,
    a subtract-time lowers it at once, and a heartbeat without the field
    (old Worker) keeps last-known adjustments (regression tests fail
    without the fix: 2 of 3 fail on v0.2.2 code).
  - Installer defaults: `DEFAULT_WORKER_URL` is exactly the live
    backend, `DEFAULT_DEVICE_TOKEN` is exactly the deployed device
    token, the GUI field list contains no Worker URL / device-token
    prompt (regression guard for the 2026-12-07 parent complaint),
    and `setup_gui.self_test()` (run by the workflow as
    `AttentionTimeSetup.exe --self-test`) asserts the baked values.
  - (Previous coverage, unchanged: production IPC — see below.)
  - Service status file: exact non-sensitive key set (no token / PIN /
    username can ever be written); fresh vs stale (>10 s) vs missing /
    corrupt / extra-key / wrong-type reports; atomic write replaces;
    lock marker round-trip, freshness, malformed rejection.
  - Named-pipe PIN protocol: request/reply build+parse round-trips;
    malformed requests (bad JSON, short/long/non-digit PIN, unknown
    action, oversize) rejected without counting an attempt; correct PIN
    → granted, wrong → denied, 5th wrong → locked_out; attempt during
    lockout never calls verify (timer not extended); lockout-status
    action; client returns None off Windows, malformed PIN denied
    locally without a round trip.
  - Agent publishes status.json + lock.json every tick (fresh, correct
    fields, no sensitive keys); do_lock writes the lock marker
    immediately; correct PIN clears both the marker and the status
    locked flag; paused tick writes paused=True.
  - overlay_host poll: fresh status → countdown (paused → 已暂停);
    stale/missing status → "剩余 --:--" placeholder, never a stale
    number; locked marker → lock screen shown; cleared → dismissed;
    stale lock marker → no lock screen; PIN-attempt mapping
    (granted/denied/locked_out/unavailable); LockScreen accepts the
    string results (unavailable shows the service message, granted
    closes, locked_out refreshes the lockout UI) and destroy() is
    idempotent with on_close fired once.
  - Re-lock grace (LockScreen typing window): fresh lock-UI heartbeat
    pauses _should_relock; stale (>3 s) or shown=False resumes it;
    workstation still locked / parent mode / not locked → no re-lock;
    poll writes the heartbeat (shown=True while the lock screen is up,
    False after dismiss).
  - (Previous coverage, unchanged: display power, Safe Mode, PIN
    lockout, version, pool math, lock/count rules, warnings, parent
    PIN, day anchor, Pause — see the bullets below.)
  - Display power (real multi-display monitoring): all-off report → not
    counting; any-one-on → counting; dimmed (state 2) → counting;
    missing / corrupt / malformed / stale (>10 s) report → counting
    (fail closed); workstation locked → not counting; GUID bytes parse
    (mixed-endian fields) and atomic file write/read round-trip;
    `FakeWinApi` display_on reads the report file and applies the same
    rules. The ctypes watcher itself (RegisterClassW /
    CreateWindowExW / RegisterPowerSettingNotification / PeekMessageW
    with explicit restype/argtypes) was verified by reading, NOT
    executed on Linux — there is no Windows message pump here.
  - Safe Mode: SafeBoot registry payload is exactly the two keys
    (`Minimal\AttentionTimeOS`, `Network\AttentionTimeOS`) with default
    value `"Service"`; clean-boot detection (`GetSystemMetrics
    SM_CLEANBOOT != 0`, mocked via `FakeWinApi.safe_mode`); in Safe Mode
    the first-heartbeat lease grace is removed (locks instead of a free
    window); safe-boot keys are written in the installer paths and
    removed on uninstall.
  - PIN brute-force lockout: 5 failures → locked for 5 min; correct PIN
    while locked out → rejected; after expiry → allowed again; correct
    PIN resets the counter immediately; lockout survives a reload from
    `state.bin`; lockout doubles per block (5 → 10 → 20 → 30 min cap);
    no PIN value is ever logged.
  - Version: `APP_VERSION = "0.3.5"` is a valid `X.Y.Z`; the heartbeat
    body includes `agent_version`; the overlay renders `v0.3.5`
    (mocked Tk); the Worker stores and returns the device version
    (`worker-version-test.mjs`, 18/18 PASS — unknown/old versions show
    as `null`, heartbeat never fails on bad telemetry).
  - (Previous coverage, unchanged: pool math; lock/count rules; warnings
    15/5/1; parent PIN hash/verify + panel PIN change; day anchor;
    Pause — see the bullets below.)
  - Pool math: weekday 90 min / weekend 180 min; NY-date rollover
    (01:30 UTC = 20:30 EST previous day); remaining never negative;
    adjustments (+/−) applied; lease capped at min(30 min, remaining).
  - Lock/count rules: parent never locked/counted; Charlie locks at 0;
    Charlie locks when the offline lease is exhausted; a fresh start with
    no lease yet does **not** lock (first heartbeat issues the lease);
    parent-forced lock locks Charlie only; screen-off does not count;
    parent mode does not count.
  - Warnings: 15/5/1 min thresholds fire on crossing, each once.
  - Parent PIN: PBKDF2 hash/verify round-trip; wrong PIN rejected;
    panel PIN change applies on next heartbeat (old PIN stops, new PIN
    works, config.json updated, pool/lease untouched).
  - Day anchor (offline date-change bypass fix): wall-clock jumps forward
    or backward offline grant nothing (day stays, exhausted day stays
    locked); the day rolls only when monotonic time crosses NY midnight;
    a heartbeat with a new server date advances the day and refreshes the
    anchor; a monotonic reset (reboot) holds the day, never rolls back;
    a first-boot / legacy state seeds its anchor once and later wall jumps
    are ignored; the anchor persists in `state.bin`.
  - Pause (parent panel): `should_count` is False while paused;
    `should_lock` suppresses time-expiry locks while paused but a parent
    forced lock still locks; a paused tick consumes nothing, fires no
    warning (even just above the 15-min threshold) and does not lock at 0;
    a monotonic day rollover clears `paused` and metering resumes; the
    heartbeat adopts `paused` true/false and keeps the last-known value
    when the field is absent or not a boolean; `paused` persists in
    `state.bin` (a state file without the flag loads as unpaused).
  - `FakeWinApi`: monotonic clock advances without the wall clock;
    lock call marks the workstation locked; screen-off mode flips display state.
- `state.py` fallback (Linux): JSON + HMAC integrity round-trip exercised
  indirectly via `DayState` save/load in the test run — tampering is detected.
  (DPAPI path is Windows-only and was **not** executed here.)
- `cloudflare/src/index.ts`: loaded successfully with Node 24's built-in
  type-stripping (`node -e "import('./src/index.ts')"`, exports `default`).
  `tests/worker-pause-test.mjs` (mock D1, real Worker code): 15/15 PASS —
  pause without token → 401, non-boolean/missing `paused` → 400, pause
  → `paused: true` in `/parent/status`, `/pool` and `/heartbeat`, resume
  → false everywhere, `pause`/`resume` logged in `parent_actions`.
  `tests/worker-pin-test.mjs` still passes (14/14).
  `tests/worker-version-test.mjs` (new): 18/18 PASS — heartbeat stores
  `agent_version` on the device row (self-healing ALTER if the column
  is missing), invalid/absent versions are ignored, `/parent/status`
  returns `agent_version` per device (null for devices that never
  reported one). Full `tsc --noEmit` type-check was **not** run (no
  TypeScript installed offline) — run `npx tsc --noEmit` in
  `cloudflare/` before deploying.
  SQL in `schema.sql` was checked by reading, not executed against D1.
- `parent-panel/index.html`: static file, no build step; JS read-through
  only, not executed in a browser here. The device table's 版本 column
  ("笔记本版本 vX.Y.Z" / "未知（旧版）") was verified by reading.

## What MUST be verified on the real Windows laptop before calling it done

Do these in order, as the parent (Administrator), with Charlie logged in
for the metering checks. Check each box only after seeing it happen.

### A. Service
- [ ] `install.ps1` refuses if Charlie is in Administrators (test by
      temporarily checking the group membership logic, or confirm by
      inspection: `net localgroup Administrators` does not list Charlie).
- [ ] Service `AttentionTimeOS` (or Scheduled Task fallback) is running as
      SYSTEM after a reboot; `agent.py` stays up; `state.bin` is created.
- [ ] Charlie, as a standard user, cannot stop the service / task and cannot
      open `config.json` (access denied).

### B. Pool + sync
- [ ] Parent panel `/parent/status` shows the same remaining time as the
      laptop countdown (within ~60 s, the heartbeat interval).
- [ ] One minute of Charlie screen-on use reduces the panel remaining by
      ~60 s. Parent use (Switch User to parent account) reduces it by 0.
- [ ] `POST /parent/add-time` +10 min appears in the panel and on the
      laptop within one heartbeat.
- [ ] Locked laptop unlocks after a panel add-time (v0.2.3 fix): let the
      laptop lock at 0, add +10 min in the panel, and confirm within one
      heartbeat (~60 s) the countdown shows ~10 min and the lock screen
      dismisses without a PIN. Before v0.2.3 the laptop stayed locked.
- [ ] Installer completes on a fresh machine AND over the broken
      v0.2.3 partial install (v0.2.4 fix): no [WinError 5] at
      "Installing the service", no [Errno 13] overwriting the .exe
      files, no manual cleanup of the install folder needed first.
      A misspelled Charlie username is refused with a clear message.
- [ ] Countdown actually moves in Charlie's session (v0.2.5 fix):
      log in as Charlie with a screen on, remaining decreases once a
      second; switching to the parent account freezes it; switching
      back resumes. Server settings must hold the REAL usernames
      (charl / xiaoj) — placeholders override the installer values on
      every heartbeat and silently disable metering.

### C. Lock / re-lock / parent mode
- [ ] At 0 (use a test day: set today's limit to 1 min via the panel, or
      add −89 min), the laptop locks (Win+L) and the full-screen lock
      overlay appears; Charlie's own PIN does not dismiss it.
      In production (v0.2.2) the lock screen is driven by `lock.json`
      and the PIN goes over the named pipe to the service — it is no
      longer a Phase 1.1 item. Do not mark this item "verified" if only
      the Win+L lock was seen.
- [ ] Charlie unlocks with his own PIN while balance is 0 → re-locked
      within 1–2 s — UNLESS the lock screen is up, in which case the
      re-lock pauses (lock-UI heartbeat) so the parent has time to type
      the PIN. Kill the overlay process while the lock screen is up →
      re-lock resumes within ~4 s.
- [ ] Parent enters the parent PIN on the lock screen → temporary parent
      mode with banner; locking the screen or 2–3 min idle returns Charlie
      to locked (balance still 0). The lock screen must dismiss within
      ~1 s of the correct PIN.
- [ ] Parent enters the WRONG parent PIN on the production lock screen:
      "家长 PIN 不正确" (not a crash, not a dismiss). After 5 wrong
      attempts the lockout message + disabled button appear (see §F5).
- [ ] Stop the AttentionTimeOS service (from the parent account, test
      only) → the lock screen shows "服务未响应，请用家长账号登录或面板
      加时" on a PIN attempt, and the countdown shows "剩余 --:--";
      Win+L still holds. Restart the service → countdown and lock
      screen come back within ~2 s.
- [ ] Parent uses Switch User to their own account, works, locks, switches
      back to Charlie → Charlie is still locked (balance still 0).
- [ ] Parent adds time remotely from the panel → lock clears automatically
      without touching the laptop.

### D. Screen-off audio (LX Music)
- [ ] Charlie starts LX Music, taps 熄屏听 (or presses the power button to
      sleep the displays): countdown stops decreasing; music keeps playing.
- [ ] Waking the screen resumes counting within ~1 s.
- [ ] Brightness set to 0 (minimum) with the screen still on: still counts.
      (This is the documented rule — brightness 0 ≠ screen off.)
- [ ] With an external monitor attached: laptop screen off + external
      monitor still on → still counts. Both off → stops.
- [ ] Kill the overlay process (`overlay_host.py`) while the screens are
      off: within ~10 s the service treats the stale report as display ON
      and counting resumes (fail closed) — no free time from killing it.

### F3. Safe Mode boot
- [ ] Boot the laptop into Safe Mode as Charlie (Shift+Restart →
      Troubleshoot → Advanced → Startup Settings → Safe Mode, or
      `msconfig` → Boot → Safe boot): the AttentionTimeOS service is
      running (check in the parent panel or `services.msc` from the
      parent account), OR the machine locks with no lease credit. Do NOT
      mark this verified until the boot itself was observed — it cannot
      be tested in CI.
- [ ] In Safe Mode with the pool exhausted, the machine locks
      immediately (no first-heartbeat grace window).
- [ ] Reboot back to normal mode: service and pool state are unchanged
      (no reset, no extra time).

### F4. Both-screens-off (Lenovo + Dell)
- [ ] Laptop screen black + Dell external monitor on (showing content):
      panel remaining decreases — the external monitor counts.
- [ ] Both screens off via 熄屏听: remaining freezes; audio keeps playing
      (LX Music). Waking either screen resumes counting.
- [ ] External monitor powered off at its own button while still attached:
      note what the panel does (Windows may still report it as attached —
      see README §7.1). If it still counts, use the 熄屏听 button instead
      of the monitor's power button.

### F5. Parent PIN lockout
- [ ] On the lock screen, enter the wrong parent PIN 5 times: the 6th
      attempt shows "输错太多次，请 5 分钟后再试。" with a countdown and
      the submit button disabled; entering the CORRECT PIN during those
      5 minutes is rejected.
- [ ] After 5 minutes, the correct PIN works again and the counter is
      reset. Restarting the laptop/overlay during the lockout does NOT
      clear it.
- [ ] (Optional, interactive run only — see §C note) the same behaviour
      on the full-screen LockScreen.

### F6. Version visibility
- [ ] F6a. Production countdown: log in as Charlie and watch the
      countdown for 60 s — it must tick down once a second (it reads
      `status.json`, written by the service every tick; the old
      `state.bin` read path is gone). Delete / rename `status.json`
      while watching → the countdown shows "剩余 --:--", never a frozen
      old number; the service rewrites it within 1 s.
- [ ] The installer window title shows "Attention Time OS v0.3.5".
- [ ] The countdown overlay shows "v0.3.5" in small grey text under the
      countdown; the lock screen shows "Attention Time OS v0.3.5".
- [ ] The parent panel's device table shows "笔记本版本 v0.3.5" for the
      laptop after its first heartbeat. A device still on the old exe
      (if any) shows "未知（旧版）".

### E. Offline lease
- [ ] Disconnect Wi-Fi / enable flight mode with ~20 min left: laptop keeps
      counting; after the 30-min lease (or the remaining pool, whichever is
      smaller) is exhausted it locks, even though the pool is not yet 0
      server-side.
- [ ] Reconnect: heartbeat reconciles — panel consumed total increases by
      the offline usage, no double-counting.
- [ ] Change the Windows system date by a day (as Administrator, since
      changing it needs admin/UAC): the pool day does NOT change and no
      extra time is granted — an exhausted day stays locked, and the
      countdown keeps counting the same day. (Day rollover is anchored to
      monotonic time + the server date, not the wall clock. Reconnect and
      the server balance agrees.)

### F. Warnings + countdown
- [ ] Countdown overlay is visible bottom-right in Charlie's session,
      always on top, and updates every second.
- [ ] Popups appear at 15, 5 and 1 min remaining (test on a short test day).

### F2. Pause (parent panel)
- [ ] In the panel, press 暂停计时: within ~60 s the laptop overlay shows
      已暂停 and the remaining time stops decreasing; the computer is NOT
      locked and Charlie can keep using it.
- [ ] While paused, no warning popup appears even as the (frozen) remaining
      time sits just above a threshold.
- [ ] Press 恢复计时: within ~60 s the overlay goes back to the countdown
      and time starts decreasing again.
- [ ] Pause while the laptop is offline (after it was paused online): it
      stays paused offline; resume the same way. Pause cannot be changed
      from the laptop itself.
- [ ] After NY midnight, a paused day starts unpaused automatically
      (new day, full base allowance, countdown running).

### G. Cloudflare (once, after `wrangler deploy`)
- [ ] `wrangler d1 execute attention-time-os --file=./schema.sql` succeeds.
- [ ] `curl` examples in `cloudflare/README.md` return the expected pool /
      lease / add-time behaviour against the deployed Worker (not just
      `wrangler dev --local`).
- [ ] Wrong parent/device token → 401 on every endpoint.
- [ ] Parent panel (Pages) logs in with the parent token and shows live data.

## Known untested areas (do not claim as verified)

- TypeScript type-check of `src/index.ts` (`tsc --noEmit`) — run
  `npx tsc --noEmit` in `cloudflare/` before deploying (load check passed,
  full type-check did not run here).
- DPAPI encryption of `state.bin` on Windows.
- **overlay_host DPAPI issue (flagged, needs triage):** `overlay_host.py`
  runs as the user and reads `state.bin`, but `state.bin` is
  DPAPI-encrypted with the SYSTEM key, so the user session likely
  cannot decrypt it — the production countdown overlay may never update
  (it would show "--:--" / the last value it could read). Verify on the
  real laptop (checklist F) and triage before calling the countdown
  verified; do not claim the production countdown works until then.
- Tkinter overlay rendering on the real laptop (fonts, DPI scaling,
  multi-monitor placement of the bottom-right countdown).
- `GUID_CONSOLE_DISPLAY_STATE` notification delivery timing and the
  ctypes watcher (RegisterClassW / CreateWindowExW /
  RegisterPowerSettingNotification / PeekMessageW) on the real laptop —
  the watcher code was verified by reading and by mocked tests only,
  never executed against a real Windows message pump. Checklist F4 is
  the real verification.
- Safe Mode boot (checklist F3) — cannot be tested in CI.
- NSSM service install path (only the Scheduled-Task fallback path was
  reviewed by reading; NSSM itself was not run here).
- The `install.ps1` version read (`Select-String` on `version.py`) was
  verified by reading only; confirm the installer title shows v0.3.5
  on the real laptop (checklist F6).
