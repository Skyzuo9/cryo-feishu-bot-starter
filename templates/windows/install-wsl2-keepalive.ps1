<#
.SYNOPSIS
  Install a Windows Scheduled Task that keeps a WSL2 distro alive 24/7.
.DESCRIPTION
  WSL2 automatically terminates an idle Linux distro ~15-60 seconds after the
  last Windows wsl.exe client disconnects, which stops systemd daemons inside WSL2
  (such as the Feishu WebSocket connector and Cryochamber daemons).
  This script registers an AtStartup + 5-minute watchdog task running
  `wsl.exe -d <Distro> --exec /bin/sleep infinity` in the background.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File templates\windows\install-wsl2-keepalive.ps1 -Distro Ubuntu-22.04
#>
param(
  [string]$Distro = "Ubuntu-22.04",
  [string]$TaskName = "WSL2-Cryo-Bot-KeepAlive"
)

$ErrorActionPreference = "Stop"

$action = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-d $Distro --exec /bin/sleep infinity"
$triggerStartup = New-ScheduledTaskTrigger -AtStartup
$triggerWatchdog = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -MultipleInstances IgnoreNew `
  -StartWhenAvailable `
  -Hidden
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Highest

Register-ScheduledTask `
  -TaskName $TaskName `
  -Action $action `
  -Trigger @($triggerStartup, $triggerWatchdog) `
  -Settings $settings `
  -Principal $principal `
  -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State
