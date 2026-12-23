# Attention Time OS — Windows Phase 1 installer
# Version is read from version.py (single source of truth) at runtime —
# do not hard-code it here; bump version.py in the same batch as any
# code change.
# RUN AS ADMINISTRATOR on the Windows laptop, from this folder.
# What it does:
#  1. Checks Charlie is a STANDARD user (refuses if he is an admin —
#     an admin Charlie could stop the service).
#  2. Asks for the Worker URL, device token, Charlie's username and the
#     parent admin username (no secrets are written to the console log).
#     Usernames here are INITIAL values only — change them later in the
#     parent panel ("账号设置"); the agent picks them up on its next
#     heartbeat (~60 s), no reinstall, pool is not reset.
#  3. Sets the parent PIN via a secure prompt; stores ONLY salt + PBKDF2 hash.
#  4. Writes config.json with NTFS ACLs (SYSTEM + Administrators only).
#  5. Installs the agent as a Windows Service via NSSM (install NSSM first:
#     winget install NSSM.NSSM) — or, if NSSM is absent, creates a
#     Scheduled Task that runs the agent at startup as SYSTEM instead.
#     Registers the service for Safe Mode startup (SafeBoot Minimal +
#     Network keys) so booting into Safe Mode does not run unmetered.
#  6. Creates a Scheduled Task that launches the overlay in each user
#     session (the service itself has no desktop to draw on).
#  7. Creates %ProgramData%\AttentionTimeOS (Users:Modify) for the
#     display-state file the overlay writes and the service polls.
# Nothing is deployed to Cloudflare by this script. Deploy the Worker first
# (see ../cloudflare/README.md) and have the device token ready.

#Requires -RunAsAdministrator
$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$InstallDir = $PSScriptRoot
$Python = "python"   # must be Python 3.11+ on PATH; agent uses stdlib only

# Version: single source of truth is version.py (APP_VERSION). Read it;
# fall back to "?" only if the file is missing (never hard-code here).
$Version = "?"
$VersionFile = Join-Path $PSScriptRoot "version.py"
if (Test-Path $VersionFile) {
    $m = Select-String -Path $VersionFile -Pattern 'APP_VERSION = "([^"]+)"'
    if ($m) { $Version = $m.Matches.Groups[1].Value }
}

Write-Host "== Attention Time OS v$Version — Windows Phase 1 installer ==" -ForegroundColor Cyan

# --- 1. Charlie must be a standard user ---
# Usernames are INITIAL values only; change them later in the parent panel.
Write-Host "Usernames below are initial values only — change them later in the parent panel (账号设置); no reinstall needed." -ForegroundColor Yellow
$CharlieUser = Read-Host "Charlie's Windows username — INITIAL value (e.g. charlie)"
$ParentUser  = Read-Host "Parent admin username — INITIAL value (e.g. xiaojun)"
$IsAdmin = (net localgroup Administrators | Where-Object { $_ -match "^\s*$CharlieUser\s*$" })
if ($IsAdmin) {
    Write-Error "STOP: '$CharlieUser' is in the Administrators group. Remove Charlie from Administrators (Computer Management > Local Users and Groups) and re-run this installer. A standard-user Charlie cannot stop the service; an admin Charlie can."
    exit 1
}
Write-Host "OK: $CharlieUser is not an administrator." -ForegroundColor Green

# --- 2. Worker + device token ---
$WorkerUrl  = Read-Host "Worker URL (e.g. https://attention-time-os.<you>.workers.dev)"
$DeviceToken = Read-Host "Device token (from the Cloudflare setup step)" -AsSecureString
$DeviceTokenPlain = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($DeviceToken))

# --- 3. Parent PIN (secure prompt, stored as salt + hash only) ---
$Pin = Read-Host "Set a parent PIN (4-8 digits, only parents will know it)" -AsSecureString
$PinPlain = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Pin))
if ($PinPlain.Length -lt 4) { Write-Error "PIN must be at least 4 digits."; exit 1 }
$salt = New-Object byte[] 16; (New-Object Security.Cryptography.RNGCryptoServiceProvider).GetBytes($salt)
$saltHex = ($salt | ForEach-Object { $_.ToString("x2") }) -join ""
$pinBytes = [Text.Encoding]::UTF8.GetBytes($PinPlain)
$derive = New-Object Security.Cryptography.Rfc2898DeriveBytes($pinBytes, $salt, 200000, [Security.Cryptography.HashAlgorithmName]::SHA256)
$hashHex = ($derive.GetBytes(32) | ForEach-Object { $_.ToString("x2") }) -join ""
# Clear plaintext from memory as soon as possible.
$PinPlain = $null; $DeviceTokenPlain = $null

# --- 4. config.json, ACL'd to SYSTEM + Administrators ---
$config = @{
    worker_url = $WorkerUrl; device_id = "win-charlie-laptop"
    device_token = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($DeviceToken))
    charlie_username = $CharlieUser; parent_admin_username = $ParentUser
    pin_salt_hex = $saltHex; pin_hash_hex = $hashHex
} | ConvertTo-Json
$config | Out-File -FilePath "$InstallDir\config.json" -Encoding utf8
# Directory ACLs MUST carry (OI)(CI) inheritance flags, or the copied
# program files lose their inherited ACEs and end up with empty DACLs
# (nobody can execute/overwrite them — v0.2.3 first-install failure,
# 2026-12-23). Directory first, then config.json with /inheritance:r
# stripping the inherited Users:(RX) back off (it holds the token).
icacls "$InstallDir" /inheritance:r /grant:r "SYSTEM:(OI)(CI)(F)" "Administrators:(OI)(CI)(F)" "Users:(OI)(CI)(RX)" | Out-Null
icacls "$InstallDir\config.json" /inheritance:r /grant:r "SYSTEM:(F)" "Administrators:(F)" | Out-Null
Write-Host "OK: config.json written (SYSTEM + Administrators only)." -ForegroundColor Green

# --- 5. Service via NSSM, else Scheduled Task as SYSTEM ---
$Nssm = Get-Command nssm -ErrorAction SilentlyContinue
$InstalledAsService = $false
if ($Nssm) {
    nssm install AttentionTimeOS "$Python" "$InstallDir\agent.py"
    nssm set AttentionTimeOS AppDirectory "$InstallDir"
    nssm set AttentionTimeOS Start SERVICE_AUTO_START
    nssm set AttentionTimeOS ObjectName "NT AUTHORITY\SYSTEM"
    nssm start AttentionTimeOS
    $InstalledAsService = $true
    Write-Host "OK: service 'AttentionTimeOS' installed and started (SYSTEM)." -ForegroundColor Green
} else {
    Write-Warning "NSSM not found (winget install NSSM.NSSM). Falling back to a Scheduled Task as SYSTEM."
    $Action = New-ScheduledTaskAction -Execute $Python -Argument "`"$InstallDir\agent.py`" --no-ui"
    $Trigger = New-ScheduledTaskTrigger -AtStartup
    $Principal = New-ScheduledTaskPrincipal -UserId "NT AUTHORITY\SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    # Override task defaults that silently unmeter: no start on
    # battery, stop on battery, 72-hour execution limit (2026-12-23).
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
    Register-ScheduledTask -TaskName "AttentionTimeOS" -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName "AttentionTimeOS"
    Write-Host "OK: scheduled task 'AttentionTimeOS' created (SYSTEM, at startup)." -ForegroundColor Green
}

# --- 5b. Safe Mode: the service must also start in Safe Mode ---
# SafeBoot Minimal + Network keys with the default value "Service" (the
# correct value for a service, not a driver). Without these, booting into
# Safe Mode would skip the service and run unmetered. Safe Mode itself is
# NOT disabled — recovery still works; the service simply also runs there.
# This only applies to the service path: a Scheduled Task does not run in
# Safe Mode, so warn loudly instead of pretending the machine is protected.
if ($InstalledAsService) {
    foreach ($mode in @("Minimal", "Network")) {
        $key = "HKLM:\SYSTEM\CurrentControlSet\Control\SafeBoot\$mode\AttentionTimeOS"
        New-Item -Path $key -Force | Out-Null
        Set-ItemProperty -Path $key -Name "(default)" -Value "Service"
    }
    Write-Host "OK: service registered for Safe Mode startup (Minimal + Network)." -ForegroundColor Green
} else {
    Write-Warning "Installed as a Scheduled Task, not a service — Safe Mode protection needs the service path. A task does not run in Safe Mode, so booting into Safe Mode would run unmetered. Reinstall with nssm.exe present."
}

# --- 5c. Shared display-state dir (overlay writes, service polls) ---
# %ProgramData%\AttentionTimeOS: the user-session overlay writes
# display_state.json here on every display power change; the SYSTEM
# service polls it once a tick (see ../README.md §1). Users:Modify on
# this dir only — the install dir stays read-only for Users.
$DisplayStateDir = Join-Path $env:ProgramData "AttentionTimeOS"
New-Item -ItemType Directory -Force -Path $DisplayStateDir | Out-Null
icacls $DisplayStateDir /inheritance:r /grant:r "SYSTEM:(OI)(CI)(F)" "Administrators:(OI)(CI)(F)" "Users:(OI)(CI)(M)" | Out-Null
Write-Host "OK: shared display-state dir $DisplayStateDir (Users:Modify)." -ForegroundColor Green

# --- 6. Overlay task (runs in each logged-on user session) ---
$OverlayAction = New-ScheduledTaskAction -Execute $Python -Argument "`"$InstallDir\overlay_host.py`""
$OverlayTrigger = New-ScheduledTaskTrigger -AtLogOn
$OverlayPrincipal = New-ScheduledTaskPrincipal -GroupId "Users" -RunLevel Limited
# -MultipleInstances Parallel is load-bearing (2026-12-23): the
# default IgnoreNew gave the overlay only to whichever user logged
# on first; Charlie's session got no countdown after a reboot.
$OverlaySettings = New-ScheduledTaskSettingsSet -MultipleInstances Parallel -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
Register-ScheduledTask -TaskName "AttentionTimeOS-Overlay" -Action $OverlayAction -Trigger $OverlayTrigger -Principal $OverlayPrincipal -Settings $OverlaySettings -Force | Out-Null
Write-Host "OK: overlay task created (runs at logon in the user session)." -ForegroundColor Green

Write-Host ""
Write-Host "Done. Verify with the checklist in ../TESTING.md before calling this live:" -ForegroundColor Cyan
Write-Host "  1. Log in as Charlie, check the countdown appears bottom-right."
Write-Host "  2. Confirm the pool in the parent panel matches the laptop."
Write-Host "  3. Test lock/re-lock, external monitor, and LX Music screen-off (see TESTING.md)."
