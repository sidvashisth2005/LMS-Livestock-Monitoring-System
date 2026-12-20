# Start the whole LMS backend on this laptop, each part as a hidden background process.
#   .\infra\run_all.ps1                 services + ingest + processor + notifier + API + Pi watcher
#   .\infra\run_all.ps1 -Simulator      ...plus the 50-cow simulator (48 h backfill + demo events)
#   .\infra\run_all.ps1 -MockRover      ...plus a laptop rover (mock motors, synthetic camera)
# Stop everything with .\infra\stop_all.ps1. Logs go to logs\*.log.
param([switch]$Simulator, [switch]$MockRover)

$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Logs = Join-Path $Root "logs"
New-Item -ItemType Directory -Force $Logs | Out-Null

# Another copy of LMS on this laptop uses the same port, database and broker: only one can run.
$patterns = "backend\.supervise|backend\.workers\.|backend\.api\.main|simulator\.run|rover\.server|barn\.serial_bridge|pi_watch\.py|broker_beacon\.py|service_watch\.py"
foreach ($pass in 1, 2) {  # supervisors first, or they would restart the others
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match $patterns -and $_.CommandLine.IndexOf("$Root\.venv", [StringComparison]::OrdinalIgnoreCase) -lt 0 -and
            ($pass -eq 2 -or $_.CommandLine -match "backend\.supervise") } |
        ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            if ($pass -eq 1) { Write-Host "stopped another copy of LMS: $($_.CommandLine)" }
        }
}

& (Join-Path $PSScriptRoot "start_services.ps1")

if ($MockRover) {  # what the pretend rover would have in its own .env
    Get-Content (Join-Path $Root ".env") | Where-Object { $_ -match "^(MQTT_USER|MQTT_PASSWORD|ROVER_TOKEN)=(.*)$" } |
        ForEach-Object { Set-Item "env:$($Matches[1])" $Matches[2] }
    $env:ROVER_URL = "http://127.0.0.1:8080"
}

# Each part runs under backend.supervise, which restarts it whenever it exits (crash, lost
# connection) and appends its output to logs\<name>.log.
function Start-Part($name, [string[]]$arguments) {
    $running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match "backend\.supervise $name " }
    if ($running) { Write-Host "$name already running"; return }
    $all = @("-m", "backend.supervise", $name, "--") + $arguments
    Start-Process -WindowStyle Hidden -WorkingDirectory $Root -FilePath $Py -ArgumentList $all
    Write-Host "$name started (auto-restart on)"
}

Start-Part "ingest" @("-m", "backend.workers.ingest")
Start-Part "processor" @("-m", "backend.workers.processor")
Start-Part "notifier" @("-m", "backend.workers.notifier")
Start-Part "api" @("-m", "uvicorn", "backend.api.main:app", "--host", "0.0.0.0", "--port", "8000")
# hears the Pis' IP beacons and keeps .env / their MQTT_HOST pointed at the right addresses
Start-Part "piwatch" @("infra\pi_watch.py", "--update")
# tells the Wi-Fi collars this laptop's address, so they reconnect when the hotspot changes it
Start-Part "brokerbeacon" @("infra\broker_beacon.py")
# starts the WSL services again if one stops
Start-Part "servicewatch" @("infra\service_watch.py")
# Telegram message with the dashboard link whenever this laptop's Wi-Fi address changes
Start-Part "dashlink" @("-m", "backend.workers.dashlink")
if ($Simulator) {
    Start-Part "simulator" @("-m", "simulator.run", "live", "--backfill-hours", "48", "--backfill-interval", "120",
        "--backfill-pause", "0", "--demo", "--interval", "15",
        "--skip", "C001")  # C001 is the real belt: no virtual readings mixed into its record
}
if ($MockRover) {
    Start-Part "rover" @("-m", "rover.server", "--mock", "--camera", "synthetic", "--port", "8080", "--mqtt", "127.0.0.1")
}
Write-Host "Dashboard: http://localhost:8000   (API docs: http://localhost:8000/docs)"
