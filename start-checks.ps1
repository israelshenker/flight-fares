# Turns the automatic checks on: a Windows scheduled task that runs run-check.ps1 every 15 minutes
# while you're signed in to this PC. Most runs find nothing due and end in seconds; a full check
# happens about once an hour. Turn it off with stop-checks.ps1.
$ErrorActionPreference = "Stop"
$name = "Flight tracker checks"
$script = Join-Path $PSScriptRoot "run-check.ps1"
# conhost --headless: no window pops up every 15 minutes.
$action = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`"" `
    -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 60)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
    -Description "Flight price checks (pc_check.py). Turn off with stop-checks.ps1." -Force | Out-Null
Write-Host "Checks are on. The first start is in about a minute; the log is pc-check.log in this folder."
