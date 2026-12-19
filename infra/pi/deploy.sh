#!/bin/bash
# Copy the current code to the Pi and install its services. Run on the LAPTOP (Git Bash),
# from the repo root:
#   bash infra/pi/deploy.sh                 the rover: lmspi@<host of ROVER_URL in .env>
#   PI=lmspi@192.168.1.50 bash infra/pi/deploy.sh
#   ENV_FILE=/d/Project/LMS/.env bash infra/pi/deploy.sh     when this copy of the repo has no .env
# A new Pi is prepared first (infra/pi/setup_pi.sh, ~10 min).
# The repo is private, so the Pi never needs GitHub access: the committed tree (HEAD) is
# streamed over SSH. Commit first if you want local edits included.
set -euo pipefail
ENV_FILE="${ENV_FILE:-.env}"
cd "$(dirname "$0")/../.."
if [ -z "${PI:-}" ]; then
  HOST="$(sed -nE 's#^ROVER_URL=https?://([^:/[:space:]]+).*#\1#p' "$ENV_FILE" 2>/dev/null | head -1)"
  [ -n "$HOST" ] || { echo "no ROVER_URL in $ENV_FILE: set PI=user@address" >&2; exit 1; }
  PI="lmspi@$HOST"
fi
echo "== copying $(git rev-parse --short HEAD) to $PI:~/lms-rover"
ssh -o BatchMode=yes "$PI" 'mkdir -p ~/lms-rover'
# LF endings: with autocrlf (Windows) git archive would send CRLF files to the Pi
git -c core.autocrlf=false -c core.eol=lf archive --format=tar HEAD | ssh -o BatchMode=yes "$PI" 'tar -x -C ~/lms-rover'
if ! ssh -o BatchMode=yes "$PI" 'test -x ~/lms-venv/bin/python'; then
  echo "== new Pi: installing system packages and the BrickPi3 library"
  ssh -o BatchMode=yes "$PI" 'sed -i "s/\r$//" ~/lms-rover/infra/pi/setup_pi.sh && bash ~/lms-rover/infra/pi/setup_pi.sh'
fi
echo "== python packages"
ssh -o BatchMode=yes "$PI" '~/lms-venv/bin/pip install -q -r ~/lms-rover/rover/requirements.txt python-dotenv'
echo "== Pi .env"
if ssh -o BatchMode=yes "$PI" 'test -f ~/lms-rover/.env'; then
  echo "kept the existing ~/lms-rover/.env on the Pi"
else
  # first deploy: fill the secrets from the laptop .env and the laptop's Wi-Fi IP
  [ -f "$ENV_FILE" ] || { echo "no $ENV_FILE here: set ENV_FILE to the laptop's .env" >&2; exit 1; }
  get() { grep -E "^$1=" "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '\r'; }
  LAPTOP_IP="${LAPTOP_IP:-$(powershell -NoProfile -Command "(Get-NetIPAddress -InterfaceAlias Wi-Fi -AddressFamily IPv4).IPAddress" 2>/dev/null | tr -d '\r')}"
  sed -e "s|^MQTT_HOST=.*|MQTT_HOST=${LAPTOP_IP}|" \
      -e "s|^MQTT_USER=.*|MQTT_USER=$(get MQTT_USER)|" \
      -e "s|^MQTT_PASSWORD=.*|MQTT_PASSWORD=$(get MQTT_PASSWORD)|" \
      -e "s|^ROVER_TOKEN=.*|ROVER_TOKEN=$(get ROVER_TOKEN)|" \
      -e "s|^DRONE_TOKEN=.*|DRONE_TOKEN=$(get DRONE_TOKEN)|" infra/pi/pi.env.example \
    | ssh -o BatchMode=yes "$PI" 'cat > ~/lms-rover/.env && chmod 600 ~/lms-rover/.env'
  echo "created ~/lms-rover/.env on the Pi (MQTT_HOST=$LAPTOP_IP, secrets copied from the laptop .env)"
fi
echo "== services"
ssh -o BatchMode=yes "$PI" 'cd ~/lms-rover && sed -i "s/\r$//" infra/pi/*.sh && chmod +x infra/pi/*.sh &&
  infra/pi/lms-pi.sh install && infra/pi/lms-pi.sh status'
echo "== done. Start the rover:  ssh $PI '~/lms-rover/infra/pi/lms-pi.sh start rover'"
