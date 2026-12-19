# Start the whole LMS backend on this laptop, each part as a hidden background process.
#   .\infra\run_all.ps1                 services + ingest + processor + notifier + API + Pi watcher
#   .\infra\run_all.ps1 -Simulator      ...plus the 50-cow simulator (48 h backfill + demo events)
#   .\infra\run_all.ps1 -MockRover      ...plus a laptop rover (mock motors, synthetic camera)
#   .\infra\run_all.ps1 -MockDrone      ...plus a laptop "drone" (webcam -> drone vision server on :8081);
#                                       needs DRONE_URL=http://127.0.0.1:8081 in .env
#   .\infra\run_all.ps1 -Tunnel         ...plus a public https link via Cloudflare quick tunnel
#   .\infra\run_all.ps1 -Collar auto    ...plus a collar on this laptop's USB (UNO backup, or an ESP32
#                                       without Wi-Fi); -Collar COM5 for a fixed port
# Stop everything with .\infra\stop_all.ps1. Logs go to logs\*.log.
param([switch]$Simulator, [switch]$MockRover, [switch]$MockDrone, [switch]$Tunnel, [string]$Collar = "")

$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Logs = Join-Path $Root "logs"
New-Item -ItemType Directory -Force $Logs | Out-Null

& (Join-Path $PSScriptRoot "start_services.ps1")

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
if ($MockDrone) {
    Start-Part "dronecam" @("-m", "drone.camera_stream", "--camera", "webcam", "--port", "8090")
    Start-Part "dronevision" @("-m", "drone.vision_server", "--source", "mjpeg:http://127.0.0.1:8090/stream.mjpg",
        "--detector", "yolo:ml/detection/models/coco_yolo11n.onnx", "--port", "8081", "--mqtt", "127.0.0.1")
}
if ($Collar) {
    Start-Part "collar" @("-m", "barn.serial_bridge", "--port", $Collar)
}
if ($Tunnel) {
    & (Join-Path $PSScriptRoot "tunnel.ps1")
}
Write-Host "Dashboard: http://localhost:8000   (API docs: http://localhost:8000/docs)"
