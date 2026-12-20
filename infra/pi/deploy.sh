#!/bin/bash
# Copy the current code to the Pi and install its services. Run on the LAPTOP (Git Bash),
# from the repo root:
#   bash infra/pi/deploy.sh                          the rover's address comes from ROVER_URL in .env
#   PI=lmspi@192.168.137.50 bash infra/pi/deploy.sh  a fixed one
# The committed tree (HEAD) is streamed over SSH; the Pi never needs GitHub. Commit first if you want local edits included.
set -euo pipefail
cd "$(dirname "$0")/../.."
PI="${PI:-lmspi@$(sed -nE 's#^ROVER_URL=https?://([^:/]+).*#\1#p' .env | tr -d '\r')}"
echo "== copying $(git rev-parse --short HEAD) to $PI:~/lms-rover"
ssh -o BatchMode=yes "$PI" 'mkdir -p ~/lms-rover'
# LF endings: with autocrlf (Windows) git archive would send CRLF files to the Pi
git -c core.autocrlf=false -c core.eol=lf archive --format=tar HEAD rover common infra/pi ml pi-tools | ssh -o BatchMode=yes "$PI" 'tar -x -C ~/lms-rover'
if ! ssh -o BatchMode=yes "$PI" 'test -x ~/lms-venv/bin/python'; then
  echo "== first time: preparing the Pi (about 10 minutes)"
  ssh "$PI" 'bash ~/lms-rover/infra/pi/prepare_pi.sh'
fi
echo "== python packages"
ssh -o BatchMode=yes "$PI" '~/lms-venv/bin/pip install -q -r ~/lms-rover/rover/requirements.txt python-dotenv'
echo "== Pi .env"
if ssh -o BatchMode=yes "$PI" 'test -f ~/lms-rover/.env'; then
  echo "kept the existing ~/lms-rover/.env on the Pi"
else
  # first deploy: fill the secrets from the laptop .env and the laptop's Wi-Fi IP
  get() { grep -E "^$1=" .env | head -1 | cut -d= -f2-; }
  LAPTOP_IP="${LAPTOP_IP:-$(powershell -NoProfile -Command "(Get-NetIPAddress -InterfaceAlias Wi-Fi -AddressFamily IPv4).IPAddress" 2>/dev/null | tr -d '\r')}"
  sed -e "s|^MQTT_HOST=.*|MQTT_HOST=${LAPTOP_IP}|" \
      -e "s|^MQTT_USER=.*|MQTT_USER=$(get MQTT_USER)|" \
      -e "s|^MQTT_PASSWORD=.*|MQTT_PASSWORD=$(get MQTT_PASSWORD)|" \
      -e "s|^ROVER_TOKEN=.*|ROVER_TOKEN=$(get ROVER_TOKEN)|" infra/pi/pi.env.example \
    | ssh -o BatchMode=yes "$PI" 'cat > ~/lms-rover/.env && chmod 600 ~/lms-rover/.env'
  echo "created ~/lms-rover/.env on the Pi (MQTT_HOST=$LAPTOP_IP, secrets copied from the laptop .env)"
fi
echo "== services"
ssh -o BatchMode=yes "$PI" 'cd ~/lms-rover && sed -i "s/\r$//" infra/pi/*.sh && chmod +x infra/pi/*.sh &&
  infra/pi/lms-pi.sh install && infra/pi/lms-pi.sh status'
echo "== done. Start the rover:  ssh $PI '~/lms-rover/infra/pi/lms-pi.sh start rover'"
