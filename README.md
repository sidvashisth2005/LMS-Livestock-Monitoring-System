# LMS: Livestock Monitoring System

A **smart belt** measures an animal's heart rate, oxygen, temperature and movement. A **rover** with a camera drives to
the animals, follows them and shows them live. A **laptop** saves everything, raises alerts (also on Telegram) and shows
it all on a web page.

```
  belt  (NodeMCU)       --readings (MQTT)-->  laptop: broker > ingest > database > alerts > dashboard
  rover (Raspberry Pi)  --status, finds----->                                             |
                        <--driving, missions----------------------------------------------+---> browser, Telegram
                        ---video-------------------------------------------------------->
```

## Start

You need Windows 11 and [Python 3.11 or newer](https://www.python.org/downloads/) (tick "Add to PATH").

1. Clone or download this repo.
2. **If your rover and belt already work with another laptop**, copy the file `.env` from that laptop into this folder.
   It holds the passwords, and the belt and the rover only listen to a laptop that has the same ones. It is never on
   GitHub. On a laptop where LMS ran before, this happens by itself.
3. Switch the rover on, with the laptop and the rover on the same Wi-Fi.
4. Double-click **START_LMS.bat**.

The first start installs the Python packages, and the database and message broker in WSL (Linux inside Windows). Windows
asks for permission once or twice and may want a restart; then double-click again. Later starts take a few seconds. The
dashboard opens by itself at http://localhost:8000. The user name and password are `API_ADMIN_USER` and
`API_ADMIN_PASSWORD` in `.env`.

The window shows `Belt` and `Rover`: *searching*, then *ALIVE*. The rover says where it is every second, so LMS finds it
on any network that both know. **STOP_LMS.bat** stops everything on the laptop.

**Without any hardware:** `START_LMS.bat -Simulator -MockRover` gives 50 pretend cows and a pretend rover.

## What you can do

| Page | What it shows |
|---|---|
| Herd | every animal, its latest readings, and what needs attention |
| Animal | heart rate, oxygen, temperature and movement over time |
| Alerts | fever, fast heart, too little or too much movement, heat stress, a silent belt. "Send rover" drives to the animal |
| Rover | live video, driving (W/A/S/D or arrows), follow, map, missions (calibrate, scan, patrol, find belt, guard, home) |
| Disease check | tick the signs you see, get the likely diseases and what to do first. No login needed |

## Set up a new rover

Raspberry Pi 4 with Raspberry Pi OS 64-bit and the Pi Camera, BrickPi3 board, left motor in **MB**, right motor in **MC**,
EV3 ultrasonic sensor in **S1**. Make the Pi's user `lmspi`, switch SSH on and give it your laptop's SSH key (Raspberry Pi
Imager can do all three). Then, in Git Bash in this folder:

```bash
PI=lmspi@<rover address> bash infra/pi/deploy.sh                       # programs, packages, passwords
ssh lmspi@<rover address> "~/lms-rover/infra/pi/lms-pi.sh enable rover"  # start now and at every power-on
.venv/Scripts/python infra/find_pi.py --install                        # lets LMS find the rover by itself
```

To update the rover later, commit your change, run the first line again, then
`ssh lmspi@<rover address> "~/lms-rover/infra/pi/lms-pi.sh restart rover"`.

**First drive:** lift the rover so its tracks are in the air. Try all arrows, hold a hand in front of the ultrasonic
sensor (forward must stop), and only then put it on the floor. Press **Calibrate** once before patrol, find or home.

## Set up a new belt

| Part | NodeMCU pins (all also need 3V3 and GND) |
|---|---|
| MAX30102 (heart rate, oxygen), GY-521 (movement) | SDA D2, SCL D1 (the same two wires) |
| DS18B20 probe (body temperature) | yellow D3, and a 4.7 kΩ resistor between D3 and 3V3 |
| DHT22 (air) | D6 |
| 1.8" display ST7735 | CS D8, A0 D0, SDA D7, SCK D5, RESET to RST, LED to 3V3 |

```powershell
.venv\Scripts\pip install platformio
.venv\Scripts\pio run -d firmware\collar_esp8266 -e nodemcu -t upload
.venv\Scripts\pio device monitor -b 115200
```

In the monitor, type these lines. The belt remembers them:

```
id C001
ssid <Wi-Fi name, 2.4 GHz>
pass <Wi-Fi password>
user lms
mqttpass <MQTT_PASSWORD from .env>
reboot
```

`help` lists all commands. The belt finds the laptop by itself, keeps about an hour of readings while the laptop is away,
and has its own page at the address on its display.

## If something doesn't work

| Problem | Try |
|---|---|
| Rover stays *searching* | Same Wi-Fi? Wait a minute after power-on. `.venv\Scripts\python infra\find_pi.py` looks for it |
| Rover *searching* on a new laptop | Windows Settings > Wi-Fi > this network > **Private network**: on a public one the firewall blocks it |
| "rover rejected ROVER_TOKEN" | this laptop's `.env` isn't the one the rover knows: copy it from the first laptop |
| "The services in WSL do not accept the passwords" | another LMS folder on this laptop was first: copy its `.env` here |
| Belt display: yellow "no PC" | the laptop isn't in the same 2.4 GHz Wi-Fi, or `mqttpass` is wrong |
| Anything else | `logs\*.log` on the laptop; on the rover `journalctl -u lms-rover -f` |

## The folders

| Folder | What is in it |
|---|---|
| `backend/` | API for the dashboard, and the workers: `ingest` (receive), `processor` (save, find alerts), `notifier` (Telegram) |
| `common/` | the messages the belt, the rover and the laptop send each other |
| `rover/` | camera, finding animals and people, following, map, missions, motors, safety stops |
| `firmware/` | the belt's program |
| `ml/` | alert rules, disease checker, and the ready-made YOLO11n model that finds animals and people |
| `web/` | the dashboard; `web/dist` is the built page. After a change: `npm ci`, then `npm run build` |
| `infra/` | setup, start, stop, finding the rover; `infra/pi` runs on the rover's Raspberry Pi |
| `simulator/`, `tests/` | pretend cows; checks: `pip install -r requirements-dev.txt`, then `python -m pytest` |
| `All_Editable_CAD_Models/` | 3D models of the belt |

The belt's sensors are made for people and hobby projects, not for diagnosis. It shows where to look first; it does not
replace a vet.
