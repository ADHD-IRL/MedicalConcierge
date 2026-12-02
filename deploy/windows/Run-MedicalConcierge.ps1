<#
  Runs Medical Concierge in the background, with no window, and keeps it
  running. Started at sign-in by the "Medical Concierge" scheduled task that
  Install-AutoStart.ps1 creates; safe to run by hand too.

  - Makes sure the Tailscale app is running (the phone link needs it).
  - Starts the server on 127.0.0.1:8000 and restarts it if it stops.
  - Logs to %LOCALAPPDATA%\MedicalConcierge\ (outside OneDrive): app.log for
    starts and stops, server.log for the server's own output.
#>
$ErrorActionPreference = 'Continue'
$repo    = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$backend = Join-Path $repo 'backend'
$python  = Join-Path $repo '.venv\Scripts\python.exe'
$logDir  = Join-Path $env:LOCALAPPDATA 'MedicalConcierge'
$log     = Join-Path $logDir 'app.log'
$port    = 8000

New-Item -ItemType Directory -Force -Path $logDir | Out-Null
if ((Test-Path $log) -and ((Get-Item $log).Length -gt 5MB)) {
    Move-Item -Force $log "$log.1"
}
function Write-Log($msg) { Add-Content -Path $log -Value ("{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $msg) }

if (-not (Test-Path $python)) {
    Write-Log "No Python environment at $python. Run Start-MedicalConcierge.bat once first."
    exit 1
}

# Tailscale: the tray app must be running or the tailnet link can stall.
$tray = 'C:\Program Files\Tailscale\tailscale-ipn.exe'
if ((Test-Path $tray) -and -not (Get-Process -Name 'tailscale-ipn' -ErrorAction SilentlyContinue)) {
    Start-Process -FilePath $tray
    Write-Log 'Started the Tailscale app.'
}

function Test-PortBusy {
    $null -ne (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

$failures = 0
while ($true) {
    if (Test-PortBusy) {
        # Already running (e.g. started by hand). Check again later.
        Start-Sleep -Seconds 60
        continue
    }
    Write-Log "Starting the app on http://127.0.0.1:$port"
    $started = Get-Date
    # The server's own output goes to server.log (the previous run is kept as
    # server.prev.log); this script's notes go to app.log.
    $serverLog = Join-Path $logDir 'server.log'
    if (Test-Path $serverLog) { Move-Item -Force $serverLog (Join-Path $logDir 'server.prev.log') }
    $proc = Start-Process -FilePath $python -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', $port `
        -WorkingDirectory $backend -WindowStyle Hidden -PassThru -Wait `
        -RedirectStandardError $serverLog -RedirectStandardOutput (Join-Path $logDir 'server.out.log')
    $code = $proc.ExitCode
    Write-Log "The app stopped (exit code $code)."

    # Back off if it keeps failing straight away, so a broken setup doesn't spin.
    if (((Get-Date) - $started).TotalSeconds -lt 30) { $failures++ } else { $failures = 0 }
    Start-Sleep -Seconds ([Math]::Min(300, 5 * [Math]::Pow(2, [Math]::Min($failures, 6))))
}
