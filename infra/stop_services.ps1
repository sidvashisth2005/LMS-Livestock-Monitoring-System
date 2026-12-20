# Stop LMS backend services and release WSL.  Usage:  .\infra\stop_services.ps1
$Distro = "Ubuntu-24.04"
$script = wsl -d $Distro -e wslpath -a ((Join-Path $PSScriptRoot "stop.sh") -replace "\\", "/")
wsl -d $Distro -u root -e bash $script
Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" |
    Where-Object { $_.CommandLine -like "*--exec sleep infinity*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host "WSL keepalive stopped" }
