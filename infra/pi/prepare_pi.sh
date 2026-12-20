#!/bin/bash
# Get a new Raspberry Pi (Raspberry Pi OS 64-bit) ready to be the rover. infra/pi/deploy.sh runs this ON the Pi
# when ~/lms-venv is missing. Needs internet and sudo; about 10 minutes; safe to run again.
set -euo pipefail
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q git python3-venv python3-opencv python3-picamera2 python3-spidev iw
sudo raspi-config nonint do_spi 0  # 0 = on: the motor board BrickPi3 talks over SPI
[ -x ~/lms-venv/bin/python ] || python3 -m venv --system-site-packages ~/lms-venv
~/lms-venv/bin/pip install -q "git+https://github.com/DexterInd/BrickPi3@fb7483493b2b0c8057d50a2a5ea56850bf7bf778#subdirectory=Software/Python"
[ -e /dev/spidev0.1 ] || echo "Restart the Pi once after this: sudo reboot"
