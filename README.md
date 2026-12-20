# LMS: Livestock Monitoring System

Watches over cattle. A **smart belt** measures each animal's heart rate, oxygen, temperature and movement. A
**barn station** measures the air. A **rover** with a camera drives to the animals. A **laptop** saves everything, raises
alerts and shows it all on a web page.

```
  belt  (NodeMCU) ----readings---->  laptop  <----- phone or laptop browser
  barn  (Raspberry Pi) --readings->  server.py      (the dashboard)
  rover (Raspberry Pi) <-commands--  lms.db
                       ---video---->
```

Everything talks over Wi-Fi with normal web requests, the same thing a browser does. How each part works is in
[GUIDE.md](GUIDE.md).

## Try it without any hardware

You need Python 3.11 or newer. In PowerShell, in this folder:

```powershell
python -m venv .venv                          # once
.venv\Scripts\pip install -r requirements.txt # once
copy .env.example .env                        # once, then open .env and change the two "change-me"
.venv\Scripts\python laptop\server.py
```

Open http://localhost:8000. The browser asks for a name (type anything) and the password from `.env`. Then start these,
each in its own window:

```powershell
.venv\Scripts\python laptop\simulator.py                             # ten pretend cows, three of them not well
.venv\Scripts\python rover\rover.py --fake-motors --camera drawn     # a pretend rover
```

For the pretend rover, put `ROVER_URL=http://localhost:8080` in `.env` and restart the server.

Check that all code works: `.venv\Scripts\python -m pytest tests.py`

## The files

| File | What it does |
|---|---|
| **laptop/** | |
| `server.py` | receives readings, answers the dashboard, passes commands on to the rover. **Start here** |
| `database.py` | saves and finds readings in one file, `lms.db` |
| `alerts.py` | the rules: fever, fast heart, little or much movement, heat, bad weather, offline |
| `disease.py`, `disease_data.json` | the disease checker and its 60 diseases |
| `simulator.py` | pretend cows and a pretend barn |
| `index.html`, `style.css`, `dashboard.js` | the web page: content, looks, behaviour |
| **rover/** | |
| `rover.py` | the main program: one loop looks, one loop moves |
| `vision.py`, `yolo11n.onnx` | camera, and the neural network that finds animals and people |
| `driving.py` | follow an animal, obey commands, and the safety rules |
| `motors.py` | motors and distance sensor |
| **barn/** `barn.py` | reads the Sense HAT and sends it |
| **belt/** | |
| `src/main.cpp` | the main program: read, show, send |
| `src/pulse.h` | heart rate and oxygen |
| `src/motion.h` | movement and steps |
| `src/screen.h`, `src/web_page.h` | the belt's display and its own small web page |
| `platformio.ini` | which board and libraries |
| **other** | |
| `.env.example` | all settings; your copy is called `.env` and is secret |
| `setup_pi.sh` | gets a Raspberry Pi ready |
| `tests.py` | checks all the parts |

## Use the real hardware

**1. Laptop.** All devices must be in the same Wi-Fi. The easiest is the laptop's own hotspot (Windows Settings > Mobile
hotspot, band 2.4 GHz): then the laptop's address is always `192.168.137.1`. Allow the devices in, once, in PowerShell **as
administrator**:

```powershell
New-NetFirewallRule -DisplayName LMS -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
```

**2. Belt.** Plug it in with USB:

```powershell
.venv\Scripts\pip install platformio           # once
.venv\Scripts\pio run -d belt -t upload
.venv\Scripts\pio device monitor -b 115200
```

In the monitor type these lines. They stay saved in the belt:

```
id C001
ssid <Wi-Fi name>
pass <Wi-Fi password>
server http://192.168.137.1:8000
key <DEVICE_KEY from .env>
reboot
```

`show` tells which sensors are found. The bottom line of the display is the belt's address: green = the laptop saves its
readings, yellow with "no PC" = it doesn't.

**3. Raspberry Pis.** Send the files from the laptop, then run the setup on the Pi:

```powershell
ssh lmspi@<rover address> mkdir -p livestock
scp -r rover setup_pi.sh .env lmspi@<rover address>:livestock/
ssh -t lmspi@<rover address> bash livestock/setup_pi.sh rover
```

The same for the barn station: send `barn` instead of `rover` and end with `setup_pi.sh barn`. From then on the program
starts by itself whenever the Pi gets power. Put the rover's address into `ROVER_URL` in the laptop's `.env`.

**The first drive:** lift the rover so its tracks are in the air. Try all four arrows, hold a hand in front of the distance
sensor (forward must stop), and only then put it on the floor.

## If something doesn't work

| Problem | Look at |
|---|---|
| Server says the address is already in use | another program uses port 8000. Stop that first |
| Belt: `laptop did not save (-1 not reached)` | same Wi-Fi? `server` address right? firewall rule made? |
| Belt: `laptop did not save (401 wrong key)` | `key` isn't the same as DEVICE_KEY in `.env` |
| Belt: "Wi-Fi joining" stays | the belt only knows 2.4 GHz Wi-Fi with WPA2 |
| Belt: wrong colours or rubbish at the display's edge | `display red` or `display green`, then `reboot` |
| Dashboard: the rover does not answer | `ROVER_URL` right? On the Pi: `journalctl -u lms-rover -f` |
| Rover turns the wrong way, or drives backwards | swap `LEFT` and `RIGHT`, or change `FORWARD`, in `rover/motors.py` |
