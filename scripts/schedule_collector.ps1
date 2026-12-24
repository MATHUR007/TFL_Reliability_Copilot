# OPTIONAL. Registers a Windows Scheduled Task so the collector starts when YOU log in and is
# restarted if it stops. Nothing here runs until you run this script yourself.
#   Register:   powershell -ExecutionPolicy Bypass -File scripts\schedule_collector.ps1
#   Remove:     Unregister-ScheduledTask -TaskName TfLCollector -Confirm:$false
#   Stop now:   Stop-ScheduledTask -TaskName TfLCollector
$repo = Split-Path -Parent $PSScriptRoot
$uv = (Get-Command uv -ErrorAction Stop).Source
$action = New-ScheduledTaskAction -Execute $uv -WorkingDirectory $repo `
    -Argument "run python -m tfl_copilot.collector --loop"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 5) `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName "TfLCollector" -Action $action -Trigger $trigger `
    -Settings $settings -Description "TfL reliability collector (polls every 5 min)" | Out-Null
Write-Host "Registered TfLCollector. Start it now with: Start-ScheduledTask -TaskName TfLCollector"
Write-Host "Note: a laptop that sleeps does not collect; gaps are recorded as unobserved time."
