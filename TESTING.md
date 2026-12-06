# TESTING.md — Windows Phase 1

## What was actually verified on Linux (2026-12-06, this build)

Run in `windows-agent/`:

```bash
python3 -m py_compile agent.py core.py winapi.py state.py overlay.py overlay_host.py
python3 -m unittest discover -s tests -v
```

Results recorded at build time (re-run to confirm on your machine):

- `py_compile`: all six Python files compile. `overlay.py` imports `tkinter`
  only — it is not imported on Linux by the tests (tests import `core` and
  `winapi` only); `agent.py` guards its Tkinter import behind `os.name == "nt"`.
- `test_core.py`: 19 tests, all passing. Coverage:
  - Pool math: weekday 90 min / weekend 180 min; NY-date rollover
    (01:30 UTC = 20:30 EST previous day); remaining never negative;
    adjustments (+/−) applied; lease capped at min(30 min, remaining).
  - Lock/count rules: parent never locked/counted; Charlie locks at 0;
    Charlie locks when the offline lease is exhausted; a fresh start with
    no lease yet does **not** lock (first heartbeat issues the lease);
    parent-forced lock locks Charlie only; screen-off does not count;
    parent mode does not count.
  - Warnings: 15/5/1 min thresholds fire on crossing, each once.
  - Parent PIN: PBKDF2 hash/verify round-trip; wrong PIN rejected.
  - `FakeWinApi`: monotonic clock advances without the wall clock;
    lock call marks the workstation locked; screen-off mode flips display state.
- `state.py` fallback (Linux): JSON + HMAC integrity round-trip exercised
  indirectly via `DayState` save/load in the test run — tampering is detected.
  (DPAPI path is Windows-only and was **not** executed here.)
- `cloudflare/src/index.ts`: loaded successfully with Node 24's built-in
  type-stripping (`node -e "import('./src/index.ts')"`, exports `default`).
  Full `tsc --noEmit` type-check was **not** run (no TypeScript installed
  offline) — run `npx tsc --noEmit` in `cloudflare/` before deploying.
  SQL in `schema.sql` was checked by reading, not executed against D1.
- `parent-panel/index.html`: static file, no build step; JS read-through only,
  not executed in a browser here.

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

### C. Lock / re-lock / parent mode
- [ ] At 0 (use a test day: set today's limit to 1 min via the panel, or
      add −89 min), the laptop locks (Win+L) and the full-screen lock
      overlay appears; Charlie's own PIN does not dismiss it.
- [ ] Charlie unlocks with his own PIN while balance is 0 → re-locked
      within 1–2 s.
- [ ] Parent enters the parent PIN on the lock screen → temporary parent
      mode with banner; locking the screen or 2–3 min idle returns Charlie
      to locked (balance still 0).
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

### E. Offline lease
- [ ] Disconnect Wi-Fi / enable flight mode with ~20 min left: laptop keeps
      counting; after the 30-min lease (or the remaining pool, whichever is
      smaller) is exhausted it locks, even though the pool is not yet 0
      server-side.
- [ ] Reconnect: heartbeat reconciles — panel consumed total increases by
      the offline usage, no double-counting.
- [ ] Change the Windows system date/time by a day: metering and the pool
      day do not change (monotonic clock only).

### F. Warnings + countdown
- [ ] Countdown overlay is visible bottom-right in Charlie's session,
      always on top, and updates every second.
- [ ] Popups appear at 15, 5 and 1 min remaining (test on a short test day).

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
- Tkinter overlay rendering on the real laptop (fonts, DPI scaling,
  multi-monitor placement of the bottom-right countdown).
- `GUID_CONSOLE_DISPLAY_STATE` notification delivery timing on the real
  laptop (the agent falls back to workstation-locked ⇒ screen off).
- NSSM service install path (only the Scheduled-Task fallback path was
  reviewed by reading; NSSM itself was not run here).
