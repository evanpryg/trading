<#
  Starlight AI Core - hapus autostart dari Task Scheduler.
  Tidak menghentikan supervisor yang sedang jalan (pakai scripts\stop.cmd untuk itu).
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\uninstall-autostart.ps1 [-DryRun]
#>
[CmdletBinding()]
param(
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$TaskName = 'Starlight AI Core'

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -eq $task) {
    Write-Host "Task '$TaskName' tidak terdaftar."
    exit 0
}
if ($DryRun) {
    Write-Host "[DryRun] Akan menghapus task '$TaskName'."
    exit 0
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Task '$TaskName' dihapus."
