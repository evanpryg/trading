<#
  Starlight AI Core - daftarkan autostart saat logon (Task Scheduler, user saat ini).
  Pemakaian:
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-autostart.ps1 -DryRun   (hanya tampilkan)
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-autostart.ps1           (daftarkan)
  Catatan: wscript langsung selesai setelah menyalakan supervisor; restart worker diurus supervisor.
#>
[CmdletBinding()]
param(
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'

$TaskName = 'Starlight AI Core'
$Root = Split-Path -Parent $PSScriptRoot
$Vbs = Join-Path $PSScriptRoot 'start-hidden.vbs'
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$UserId = "$env:USERDOMAIN\$env:USERNAME"

if (-not (Test-Path $Vbs)) { throw "Tidak ditemukan: $Vbs" }
if (-not (Test-Path $Python)) { Write-Warning "Python venv belum ada: $Python" }

$WscriptExe = Join-Path $env:SystemRoot 'System32\wscript.exe'
$ActionArgs = '"' + $Vbs + '"'

if ($DryRun) {
    Write-Host "[DryRun] Tidak ada yang didaftarkan."
    Write-Host "  TaskName          : $TaskName"
    Write-Host "  Trigger           : AtLogOn user $UserId"
    Write-Host "  Action            : $WscriptExe $ActionArgs"
    Write-Host "  WorkingDirectory  : $Root"
    Write-Host "  Settings          : MultipleInstances=IgnoreNew, RestartCount=3, RestartInterval=1 menit,"
    Write-Host "                      AllowStartIfOnBatteries, DontStopIfGoingOnBatteries,"
    Write-Host "                      ExecutionTimeLimit=0 (tanpa batas), StartWhenAvailable"
    Write-Host "  Principal         : $UserId (Interactive, RunLevel Limited)"
    exit 0
}

$Action = New-ScheduledTaskAction -Execute $WscriptExe -Argument $ActionArgs -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
$Settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -StartWhenAvailable
$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description 'Starlight AI Core supervisor (autostart saat logon)' -Force | Out-Null
Write-Host "Terdaftar: '$TaskName' (jalan otomatis saat $UserId logon)."
