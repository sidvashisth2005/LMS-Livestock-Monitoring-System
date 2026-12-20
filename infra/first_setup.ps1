# Gets this laptop ready for LMS. START_LMS.bat runs it every time; what is already done is skipped.
#   1. .env (passwords)   2. Python packages   3. database, Redis and MQTT broker in WSL   4. Windows Firewall
$Root = Split-Path -Parent $PSScriptRoot
$Distro = "Ubuntu-24.04"
$Env_ = Join-Path $Root ".env"
# The belt, the rover and the database know the passwords, so every copy of LMS on this laptop needs the same ones.
$Saved = Join-Path $env:LOCALAPPDATA "LMS\settings.env"
$env:WSL_UTF8 = "1"

function Stop-Setup($text) { Write-Host "`n$text" -ForegroundColor Red; exit 1 }
function New-Secret { -join ((1..2) | ForEach-Object { [guid]::NewGuid().ToString("N") }) }
function Get-LinuxPath($file) { wsl -d $Distro -e wslpath -a ((Join-Path $PSScriptRoot $file) -replace "\\", "/") }

# ---- 1. passwords
if (-not (Test-Path $Env_)) {
    if (Test-Path $Saved) {
        Copy-Item $Saved $Env_
        Write-Host "settings: taken from this laptop's earlier LMS ($Saved)"
    } else {
        Write-Host "There is no .env (settings and passwords) in $Root yet."
        Write-Host "Does your rover or belt already work with another laptop? Then copy the file .env from there"
        Write-Host "into this folder first: they only listen to a laptop that has the same passwords."
        if ((Read-Host "Make a NEW .env with new passwords? (y/n)") -ne "y") { exit 1 }
        $mqtt, $db, $jwt, $rover = (New-Secret), (New-Secret), (New-Secret), (New-Secret)
        $login = (New-Secret).Substring(0, 12)
        $bot = (Read-Host "Telegram bot token for alerts (Enter = no Telegram)").Trim()
        $chat = if ($bot) { (Read-Host "Telegram chat id").Trim() } else { "" }
        $text = [IO.File]::ReadAllText((Join-Path $Root ".env.example"))
        $text = $text -replace "(?m)^MQTT_PASSWORD=[^\r\n]*", "MQTT_PASSWORD=$mqtt" -replace "lms:change-me@", "lms:$db@" `
            -replace "(?m)^API_JWT_SECRET=[^\r\n]*", "API_JWT_SECRET=$jwt" -replace "(?m)^ROVER_TOKEN=[^\r\n]*", "ROVER_TOKEN=$rover" `
            -replace "(?m)^API_ADMIN_PASSWORD=[^\r\n]*", "API_ADMIN_PASSWORD=$login" `
            -replace "(?m)^TELEGRAM_BOT_TOKEN=[^\r\n]*", "TELEGRAM_BOT_TOKEN=$bot" -replace "(?m)^TELEGRAM_CHAT_ID=[^\r\n]*", "TELEGRAM_CHAT_ID=$chat"
        [IO.File]::WriteAllText($Env_, $text)  # no BOM: the first name in the file would be unreadable with one
        Write-Host "dashboard login: admin / $login   (also in .env)" -ForegroundColor Green
    }
}

# ---- 2. Python
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Want = Join-Path $Root "requirements.txt"
$Have = Join-Path $Root ".venv\installed.txt"  # copy of requirements.txt, made after it was installed
if (-not (Test-Path $Py)) {
    $found = $null
    foreach ($try in @(@("py", "-3"), @("python"))) {
        if (-not (Get-Command $try[0] -ErrorAction SilentlyContinue)) { continue }
        $rest = @($try | Select-Object -Skip 1)
        if ((& $try[0] @rest -c "import sys; print(sys.version_info >= (3, 11))") -eq "True") { $found = $try; break }
    }
    if (-not $found) { Stop-Setup "Python 3.11 or newer is missing. Install it from https://www.python.org/downloads/ (tick 'Add to PATH'), then start again." }
    Write-Host "Python: making .venv"
    $rest = @($found | Select-Object -Skip 1)
    & $found[0] @rest -m venv (Join-Path $Root ".venv")
    if (-not (Test-Path $Py)) { Stop-Setup "Python could not make the folder .venv." }
}
if (-not (Test-Path $Have) -or (Get-FileHash $Have).Hash -ne (Get-FileHash $Want).Hash) {
    Write-Host "Python: installing packages (needs internet, a few minutes the first time)"
    & $Py -m pip install -q --disable-pip-version-check -r $Want
    if ($LASTEXITCODE) { Stop-Setup "The Python packages could not be installed. Is there internet?" }
    Copy-Item $Want $Have
}

# ---- 3. services in WSL (Linux inside Windows)
wsl -d $Distro -u root -e true 2>$null | Out-Null
if ($LASTEXITCODE) {
    Write-Host "LMS needs Ubuntu in WSL for its database and message broker. Windows asks for permission now."
    Read-Host "Press Enter to install it (other WSL windows will be closed)"
    $conf = Join-Path $env:USERPROFILE ".wslconfig"  # mirrored: the belt and the rover reach the broker through this laptop's address
    $old = if (Test-Path $conf) { [IO.File]::ReadAllText($conf) } else { "" }
    if ($old -notmatch "(?mi)^\s*networkingMode\s*=") {
        $new = if ($old -match "(?mi)^\[wsl2\]") { $old -replace "(?mi)^\[wsl2\]", "[wsl2]`r`nnetworkingMode=mirrored" } else { $old + "`r`n[wsl2]`r`nnetworkingMode=mirrored`r`n" }
        [IO.File]::WriteAllText($conf, $new)
    }
    Start-Process -Wait -Verb RunAs wsl.exe -ArgumentList "--install -d $Distro --no-launch"
    wsl --shutdown
    wsl -d $Distro -u root -e true 2>$null | Out-Null
    if ($LASTEXITCODE) { Stop-Setup "Restart Windows to finish installing WSL, then start START_LMS.bat again." }
}
wsl -d $Distro -u root -e dpkg -s mosquitto redis-server timescaledb-2-postgresql-16 2>$null | Out-Null
if ($LASTEXITCODE) {
    Write-Host "Installing the database, Redis and the MQTT broker in WSL (about 5 minutes)"
    wsl -d $Distro -u root -e bash (Get-LinuxPath "wsl_install.sh")
    if ($LASTEXITCODE) { Stop-Setup "That did not work; the reason is above. Is there internet?" }
}
& (Join-Path $PSScriptRoot "start_services.ps1")
$Check = Join-Path $PSScriptRoot "check_services.py"
$answer = $null
foreach ($i in 1..4) {  # the database needs a moment after it starts
    $answer = & $Py $Check
    if ($LASTEXITCODE -eq 0) { break }
    wsl -d $Distro -u root -e test -f /etc/mosquitto/lms_passwd
    if ($LASTEXITCODE) {
        wsl -d $Distro -u root -e bash (Get-LinuxPath "setup.sh")  # nothing set up yet: make the user, tables and broker login
    } else {
        Start-Sleep -Seconds 3
    }
    $answer = & $Py $Check
    if ($LASTEXITCODE -eq 0) { break }
}
if ($LASTEXITCODE) {
    $answer | Write-Host
    Stop-Setup ("The services in WSL do not accept the passwords in $Env_.`n" +
        "Another LMS folder on this laptop was probably set up first: copy its .env here and start again.`n" +
        "(Nothing was changed, so that the other LMS, the belt and the rover keep working.)")
}
if (-not (Test-Path $Saved)) {  # only passwords that work are kept for the next copy
    New-Item -ItemType Directory -Force (Split-Path $Saved) | Out-Null
    Copy-Item $Env_ $Saved
}

# ---- 4. firewall: the belt and the rover have to reach this laptop
if (-not (Get-NetFirewallRule -DisplayName "LMS MQTT 1883" -ErrorAction SilentlyContinue)) {
    Write-Host "Windows asks for permission: let the belt and the rover reach this laptop"
    try {
        Start-Process -Wait -Verb RunAs powershell -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $PSScriptRoot 'firewall_mqtt.ps1')`""
    } catch { Write-Host "Not allowed: the belt and the rover will not be able to send anything." -ForegroundColor Yellow }
}
exit 0
