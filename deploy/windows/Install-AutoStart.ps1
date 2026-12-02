<#
  Makes Medical Concierge start by itself whenever you sign in to Windows,
  with no window to keep open. Creates a scheduled task for your own account
  (no administrator rights needed).

    powershell -ExecutionPolicy Bypass -File deploy\windows\Install-AutoStart.ps1
    powershell -ExecutionPolicy Bypass -File deploy\windows\Install-AutoStart.ps1 -Remove
#>
param([switch]$Remove)

$taskName = 'Medical Concierge'
$runner   = Join-Path $PSScriptRoot 'Run-MedicalConcierge.ps1'

if ($Remove) {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Removed the '$taskName' start-up task. (The app keeps running until you sign out or restart.)"
    return
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Runs the Medical Concierge app in the background (127.0.0.1:8000).' -Force | Out-Null

Write-Output "Installed. Medical Concierge will start automatically when you sign in to Windows."
Write-Output "Log: $env:LOCALAPPDATA\MedicalConcierge\app.log"
