# Attention Time OS — Windows Phase 1 uninstaller (run as Administrator).
# Stops and removes the service / scheduled tasks. Does NOT delete usage
# history on the server (that lives in Cloudflare D1) and does NOT delete
# config.json / state.bin unless -DeleteData is passed — keep them if you
# plan to reinstall, so the parent PIN and device token survive.
#Requires -RunAsAdministrator
param([switch]$DeleteData)
$ErrorActionPreference = "Continue"
$InstallDir = $PSScriptRoot

if (Get-Command nssm -ErrorAction SilentlyContinue) {
    nssm stop AttentionTimeOS 2>$null; nssm remove AttentionTimeOS confirm 2>$null
}
# Remove the SafeBoot entries so an uninstalled service is not started
# in Safe Mode either.
Remove-Item "HKLM:\SYSTEM\CurrentControlSet\Control\SafeBoot\Minimal\AttentionTimeOS" -Force -ErrorAction SilentlyContinue
Remove-Item "HKLM:\SYSTEM\CurrentControlSet\Control\SafeBoot\Network\AttentionTimeOS" -Force -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "AttentionTimeOS" -Confirm:$false -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "AttentionTimeOS-Overlay" -Confirm:$false -ErrorAction SilentlyContinue
Get-Process -Name python -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.CommandLine -match "attention" } |
    Stop-Process -Force -ErrorAction SilentlyContinue
if ($DeleteData) {
    Remove-Item "$InstallDir\config.json", "$InstallDir\state.bin" -Force -ErrorAction SilentlyContinue
    Write-Host "Deleted local config + state. Server-side history in D1 is untouched."
}
Write-Host "Uninstalled. Reboot once to clear any in-memory lock state."
