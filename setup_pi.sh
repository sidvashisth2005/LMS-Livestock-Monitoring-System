#!/bin/bash
# Gets a Raspberry Pi ready and starts its program at every power-on. Run it ON the Pi:
#   bash setup_pi.sh rover        or        bash setup_pi.sh barn
# Needs internet and the .env file next to this script. Safe to run again. Takes about 10 minutes.
set -euo pipefail
cd "$(dirname "$0")"
PART="${1:-}"
[ "$PART" = rover ] || [ "$PART" = barn ] || { echo "say which Pi this is: bash setup_pi.sh rover|barn"; exit 1; }
[ -f .env ] || { echo "no .env here: copy the laptop's .env to $PWD first"; exit 1; }

echo "== programs from Raspberry Pi OS"
sudo apt-get update -q
if [ "$PART" = rover ]; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q git python3-venv python3-opencv python3-picamera2 python3-spidev
  sudo raspi-config nonint do_spi 0 # 0 means on. The motor board BrickPi3 talks over SPI
else
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-venv sense-hat
  sudo raspi-config nonint do_i2c 0 # the Sense HAT talks over I2C
fi

echo "== Python packages, in their own folder ~/lms-venv"
[ -x ~/lms-venv/bin/python ] || python3 -m venv --system-site-packages ~/lms-venv
~/lms-venv/bin/pip install -q fastapi uvicorn python-dotenv requests
if [ "$PART" = rover ]; then
  ~/lms-venv/bin/pip install -q "git+https://github.com/DexterInd/BrickPi3@fb7483493b2b0c8057d50a2a5ea56850bf7bf778#subdirectory=Software/Python"
fi

echo "== switch off other LMS programs on this Pi, if there are any"
for OTHER in lms-sensehat lms-beacon; do
  systemctl --user disable --now $OTHER 2>/dev/null || true
  sudo systemctl disable --now $OTHER 2>/dev/null || true
done

echo "== start at every power-on"
sudo tee /etc/systemd/system/lms-$PART.service >/dev/null <<UNIT
[Unit]
Description=LMS $PART

[Service]
User=$(id -un)
WorkingDirectory=$PWD
ExecStart=$HOME/lms-venv/bin/python -u $PART/$PART.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable lms-$PART
sudo systemctl restart lms-$PART
sync

echo "Done. This Pi's address: $(hostname -I)"
echo "See what it prints:  journalctl -u lms-$PART -f        Stop it:  sudo systemctl stop lms-$PART"
if [ "$PART" = rover ] && [ ! -e /dev/spidev0.1 ]; then echo "Restart the Pi once now:  sudo reboot"; fi
