# Stop everything started by run_all.ps1, then the WSL services.
# supervisors first (so they do not restart the children), then the children
$patterns = "backend\.supervise|backend\.workers\.|backend\.api\.main|simulator\.run|rover\.server|drone\.camera_stream|drone\.vision_server|barn\.serial_bridge|pi_watch\.py|broker_beacon\.py|service_watch\.py"
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match $patterns } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host "stopped $($_.ProcessId)" }
Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force
& (Join-Path $PSScriptRoot "stop_services.ps1")
