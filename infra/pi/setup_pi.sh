#!/bin/bash
# Prepare a freshly flashed rover Pi (Raspberry Pi OS 64-bit, Trixie): system packages, SPI/I2C,
# the Python environment and the BrickPi3 library. infra/pi/deploy.sh runs it when the Pi has no
# ~/lms-venv yet; safe to run again. Needs internet. Nothing here moves a motor.
set -euo pipefail
# the BrickPi3 library at a fixed commit, so every Pi gets the version this was written against
BRICKPI3="git+https://github.com/DexterInd/BrickPi3@fb7483493b2b0c8057d50a2a5ea56850bf7bf778#subdirectory=Software/Python"

echo "== system packages"
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q git python3-venv python3-opencv python3-picamera2 \
  python3-serial python3-spidev i2c-tools

echo "== SPI (BrickPi3) and I2C"
sudo raspi-config nonint do_spi 0
sudo raspi-config nonint do_i2c 0

echo "== python environment"
# system-site-packages: OpenCV, picamera2 and spidev come from apt
[ -x ~/lms-venv/bin/python ] || python3 -m venv --system-site-packages ~/lms-venv
~/lms-venv/bin/pip install -q "$BRICKPI3"

echo "== check"
~/lms-venv/bin/python -c "import cv2, picamera2, spidev, brickpi3; print('libraries ok, brickpi3', brickpi3.__version__)"
if [ -e /dev/spidev0.1 ]; then echo "SPI on"; else echo "SPI needs a restart: sudo reboot"; fi
sync # survive a power cut right after installing
