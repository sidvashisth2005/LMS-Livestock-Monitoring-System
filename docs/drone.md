# Drone camera

The drone carries a Raspberry Pi with a camera that only **sends the picture over Wi-Fi**.
The second Pi on the rover runs the **cow detector** on it, and the laptop dashboard's
**Live view** page shows the rover and the drone side by side.

```
 Drone Pi + camera                 Rover Pi #2                          Laptop
 drone.camera_stream  :8090  ──►   drone.vision_server  :8081   ──►    API /api/drone/*  ──►  dashboard "Live view"
 raw MJPEG, ~15 fps                YOLO11n, boxes, MJPEG out            (rover: /api/rover/* as before)
                                   detections ─► MQTT lms/drone/drone1/detections ─► same detections table
```

Everything must be on **one Wi-Fi network** (a router or a phone hotspot). The drone Pi only
talks to rover Pi #2. Rover Pi #2 talks to the laptop. The browser only talks to the laptop.

## What runs where

| Machine | Service | Command (by hand) |
|---|---|---|
| Drone Pi | `lms-drone-cam` | `python -m drone.camera_stream --camera picamera2` |
| Rover Pi #2 | `lms-drone-vision` | `python -m drone.vision_server --source mjpeg:http://DRONE_PI_IP:8090/stream.mjpg --detector yolo:ml/detection/models/aerial.onnx@416 --mqtt LAPTOP_IP` |
| Rover Pi #1 | `lms-rover` (unchanged) | `python -m rover.server ...` |
| Laptop | API + workers | `.\infra\run_all.ps1` |

## Setup

1. **One shared secret.** Pick a random string and put it in all three `.env` files as
   `DRONE_TOKEN=...`: the laptop `.env`, and `~/lms-rover/.env` on both Pis. Without it,
   anyone on the Wi-Fi could watch the camera.
2. **Copy the code to both Pis.** Commit first (`deploy.sh` sends the committed tree), then:
   ```bash
   PI=USER@DRONE_PI_IP  bash infra/pi/deploy.sh
   PI=USER@ROVER_PI2_IP bash infra/pi/deploy.sh
   ```
   On a fresh Pi also run `sudo apt install python3-opencv python3-picamera2` (64-bit Raspberry Pi OS).
3. **Drone Pi `.env`:** `DRONE_CAMERA=picamera2` (or `webcam` for a USB camera). Set
   `DRONE_CAM_ROTATE=180` if the picture is upside down. Then:
   ```bash
   ~/lms-rover/infra/pi/lms-pi.sh enable dronecam
   ```
   Test it from the laptop: `http://DRONE_PI_IP:8090/snapshot.jpg?token=YOUR_TOKEN`.
4. **Rover Pi #2 `.env`:** set `DRONE_SOURCE=mjpeg:http://DRONE_PI_IP:8090/stream.mjpg` and
   `MQTT_HOST=LAPTOP_IP`. Then:
   ```bash
   ~/lms-rover/infra/pi/lms-pi.sh enable dronevision
   ```
5. **Laptop `.env`:** `DRONE_URL=http://ROVER_PI2_IP:8081`. Restart (`stop_all.ps1`, `run_all.ps1`),
   open the dashboard, and go to **Live view**.

The `.service` files assume the user `pi` with the code in `/home/pi/lms-rover`. If a Pi uses
another username, change `User=` and the paths in `infra/pi/lms-drone-*.service` before
`lms-pi.sh install`.

**Fixed addresses help.** The drone IPs are not discovered automatically. Reserve fixed IPs
for the three Pis in the router or hotspot, so the `.env` values stay valid.

**Don't reuse the username `pi` on the drone Pi.** The laptop's `pi_watch` treats any Pi that
logs in as `pi` as *the rover* and would rewrite `ROVER_URL` to the drone's address. Use a
different user (for example `drone`) when you flash its SD card.

## Try it without the drone

With the laptop's webcam standing in for the drone camera:

```powershell
# .env: DRONE_URL=http://127.0.0.1:8081
.\infra\run_all.ps1 -MockRover -MockDrone
```

Live view then shows the synthetic rover and your webcam with YOLO boxes. Hold up a cow
picture on your phone to see detections.

## On the drone

- **Power the Pi from its own 5 V 3 A UBEC** on the battery lead, not from the Pixhawk's
  power module. The Pixhawk rail can't supply a Pi, and a brown-out there can drop the flight controller.
- **Camera points straight down**, fixed firmly with foam under it. Vibration from the props
  blurs the picture.
- **Keep the Pi away from the GPS/compass** and the receiver antennas. The Pi's Wi-Fi and USB are noisy.
- **Weight:** Pi Zero 2 W + camera + UBEC is about 40 g. A Pi 4 + camera + UBEC is about 110 g.
  Both are well within the S550's spare lift.
- **Wi-Fi range** from the Pi's built-in antenna is about 30–80 m in the open. The page shows
  "Drone camera offline" when the link drops, and the stream comes back by itself. For more
  range, use a USB Wi-Fi adapter with an antenna on the drone, or put the router/hotspot
  in the middle of the field.

## Limits today

- The drone feed uses `aerial.onnx`, which was trained on drone pictures. It finds cows
  (including black-and-white HF cows) and sheep well. It is **weak on people seen from high
  up**, because they are tiny. See
  [Aerial model](#aerial-model) below.
- Rover Pi #2 runs about 8 detections per second on a Pi 4. The drone stream is 15 fps, and
  the detector always takes the newest frame, so it stays live (no growing delay).
- Detections are not GPS-tagged yet. The landing guard below reads the Pixhawk, but the
  dashboard's cow detection doesn't use it yet.

## Aerial model

`ml/detection/models/aerial.onnx` (with `aerial_ncnn_model/` for NCNN) is YOLO11n fine-tuned
to find **cow, person and sheep** in pictures taken from a drone looking down. Rover Pi #2
uses it for the drone feed: `DRONE_DETECTOR=yolo:ml/detection/models/aerial.onnx@416`.

**Training data** (version 2, 30 Nov 2026: OpenCows2020 added)

`python -m ml.detection.prepare_aerial` builds the dataset: 11,424 training and 2,282
validation images.

| Source | What it gives |
|---|---|
| [WAID](https://github.com/xiaohuicui/WAID) | Cattle and sheep from drones, plus other animals as "not a cow" examples. The WAID test split is left out |
| [VisDrone2019-DET](https://github.com/VisDrone/VisDrone-Dataset) | People in drone footage over towns |
| OpenCows2020 (University of Bristol data repository) | Black-and-white Holstein-Friesian (HF) cows filmed from above: 3,157 train, 550 val. Whole 50-frame video blocks go to val, so near-identical frames don't leak |

Version 1 (WAID + VisDrone) trained 45 epochs from COCO YOLO11n at 640 px. Version 2
continued from it with OpenCows added, on the RTX 3050 laptop GPU; it was stopped after
epoch 24 of 30 (the laptop ran out of memory twice) with the score flat since epoch 20, and
`best.pt` is epoch 23. Already-built datasets can be extended without the old zips:
`prepare_aerial --only opencows --out <copy of the old dataset>`; `train --init <old best.pt>`
continues from a trained model.

**Results** (mAP50; P = precision, R = recall). All models scored on the same 2,282 version-2
validation images; "HF cows" is its 550 OpenCows images alone:

| Model | All | Cow | Sheep | Person | HF cows |
|---|---|---|---|---|---|
| Stock COCO YOLO11n, 640 (v1 val) | 0.096 | 0.155 | 0.021 | 0.113 | – |
| v1 (no OpenCows), 416 | 0.679 | 0.878 | 0.918 | 0.241 | **0.047** (R 0.11) |
| v2, 640 | 0.777 | 0.963 (P 0.93, R 0.95) | 0.968 (P 0.91, R 0.97) | 0.400 (P 0.69, R 0.32) | – |
| **v2, 416 (Pi export, in use)** | 0.707 | 0.944 (P 0.91, R 0.93) | 0.929 (P 0.85, R 0.92) | 0.250 (P 0.64, R 0.20) | **0.971** (P 0.92, R 0.94) |

Version 2 is better than version 1 on every class; on HF cows it goes from almost nothing to
0.97. Through `rover/vision.py` (OpenCV DNN, as on the Pi) the 416 ONNX takes about 15 ms per
frame on the laptop CPU and finds every labelled cow in OpenCows test frames. Version 1 is in
git history (commit `3fcfab8`). Full numbers: `ml/detection/models/aerial_report.json`.

**Limits**

- **People:** VisDrone people are often only 10–30 pixels tall, so the model misses many of
  them from height. For that reason the **landing guard keeps the stock COCO model**
  (`DRONE_GUARD_DETECTOR`). Below 5 m, people look close up, and the COCO model also knows
  horse, dog and cat, which the aerial model doesn't.
- **The cows in the training data are not your cows:** the WAID cattle are from other
  countries and other kinds of land. Flight videos saved in `DRONE_RECORD_DIR` are the best
  extra training data. Label a few hundred frames, add them to the dataset and retrain.
- **Black-and-white (Holstein / HF) cows: fixed in version 2.** Version 1 scored 0.04 on
  OpenCows2020 (it split one HF cow into many small "sheep" and missed big close-up cows);
  version 2 scores 0.97 on the held-out OpenCows blocks. Those blocks come from the same
  videos and farm as its training frames, so a new farm will score lower: your own labelled
  flight frames are still the best next step.

**To retrain**

```
python -m ml.detection.prepare_aerial --downloads D:/lms-ml/downloads --out D:/lms-ml/data/aerial_hf
python -m ml.detection.train --data D:/lms-ml/data/aerial_hf --init D:/lms-ml/runs/aerial-yolo11n/weights/best.pt --epochs 30 --imgsz 640 --batch 8 --name aerial-hf-yolo11n
python -m ml.detection.export --weights <run>/weights/best.pt --out-name aerial --imgsz 416
```
The first line needs all four zips in `--downloads` (`waid.zip`, `visdrone_train.zip`,
`visdrone_val.zip`, `opencows2020.zip`); on the laptop only `opencows2020.zip` is kept, and the
built datasets are in `D:/lms-ml/data/aerial` (v1) and `D:/lms-ml/data/aerial_hf` (v2). On this
laptop run training alone (no SITL or tests alongside); with little free memory set `workers=0`.

## Safe landing (the bottom plate keeps breaking)

The S550's bottom plate is also the power board. A crack there can cut power to the motors in
the air, so fix this before flying with the Pi.

**Who does what.** ArduPilot on the Pixhawk balances all six motors about 400 times a second.
The Pi with its camera manages about 8 frames a second, roughly 50 times slower. So the Pi
**never** controls the motors. It watches, warns, and at most asks the Pixhawk to hold or to
steer onto a pad. The pilot's RC mode switch always wins.

### 1. Find out why it breaks
- Look at where the plate cracks. Next to the landing-leg screws means the legs pass every impact
  straight into the PCB.
- Download the `.bin` logs (Mission Planner → *DataFlash Logs → Download DataFlash Log Via
  Mavlink*), then let the laptop read them all:
  ```powershell
  python -m drone.log_report "$env:USERPROFILE\Documents\Mission Planner\logs\HEXAROTOR\1"
  ```
  It lists every flight that left the ground and rates each touchdown OK / HARD / BAD with the
  same rules as the Pi's landing guard, with the battery voltage, the impact (g), the motor
  output and the autopilot's crash and failsafe messages next to it. Run it after every test day.
  For logs flown **before 1 Dec 2026** add `--volt-scale 1.066`: until then the Pixhawk read the
  battery ~0.7 V low (10.61 V on a pack a multimeter put at 11.32 V; `BATT_VOLT_MULT` 10.101 →
  10.769).
- **What the 49 logs on the Pixhawk showed (Oct 2025 to Nov 2026):** 12 flights, 11 touchdowns:
  **6 BAD, 1 HARD, 4 OK**. Every BAD one came down at 1.0–4.5 m/s (safe: 0.5) with a 4.7–8.6 g
  impact, and in every one the battery had sagged to 7.2–9.6 V in the air, with the motors at or
  near full output. Most flights started on a 10.1–10.5 V battery (a 3S is full at 12.6 V and
  nearly empty at 10.5 V), with pre-arm checks switched off (`ARMING_SKIPCHK -1`) and GPS turned
  off (`GPS1_TYPE 0`), so the battery failsafe's RTL failed and it fell back to LAND on a battery
  that could no longer brake. Vibration in the air was fine (median Z 15–25 m/s²).
  Those voltages were read ~6.6 % low (see `--volt-scale` above): the real in-air lows were about
  7.7–10.2 V and the starts about 10.8–11.2 V. Still a tired pack under load, but less flat than
  the raw numbers say.
  **Fix:** a charged, healthy battery (charge it, check each cell), pre-arm checks on,
  `BATT_ARM_VOLT` 12.0 so it won't arm on a flat pack, an earlier battery failsafe (see the SITL
  check below), and GPS on. All of this is in
  [`drone/ardupilot/s550_restore_4.7.1.param`](../drone/ardupilot/s550_restore_4.7.1.param),
  which restores the last setup (from log 49) after the Nov 2026 Pixhawk reset.
- **Back up after every calibration** (accel, radio, compass, battery voltage are all stored as
  parameters). Close Mission Planner, keep the USB in, then:
  ```powershell
  python -m drone.params backup             # -> drone/config_baseline/pixhawk_backup_<date>.param
  python -m drone.params restore drone/config_baseline/pixhawk_backup_<date>.param   # after a reset
  python -m drone.params logs               # flight logs off the SD card -> D:\lms-ml\drone-logs
  ```
  Flight logs are too big for git, so they go to `D:\lms-ml\drone-logs` (or `LMS_DRONE_LOGS`);
  logs already there are skipped, and a packet lost on the telemetry radio is fetched again.
  Restore keeps a copy of whatever was on the board first and reboots between passes, so settings
  that only appear once a feature is on (the `BATT_*` ones) are written too. On this Pixhawk the
  GPS is on **SERIAL 4/5** (the GPS port gave it no power), so `SERIAL3_PROTOCOL` is -1.
- To look at one log by hand, open it in Mission Planner → *Review a Log*. At each touchdown look at:

  | Log field | What it tells you |
  |---|---|
  | `CTUN.CRt` | How fast it was coming down. Above 0.5 m/s is hard on this frame |
  | `IMU.AccZ` | The size of the jolt at impact |
  | `BAT.Volt` | If it dropped below about 10.5 V, the battery sagged and the motors couldn't brake |
  | `RCOU` | One motor stuck at its maximum means a weak motor, ESC or prop |
  | `VIBE` | Vibration levels |

### 2. Mechanical fix (cheapest, biggest effect)
- Fit landing gear with **springs or rubber shock absorbers**. Or mount the legs on a separate
  G10/carbon plate (or a PETG 3D-printed bracket) that clamps the PCB from both sides, with rubber
  washers at the screws.
- **Replace the cracked plate.**
- Keep at least 3 cm between the battery and the ground when the legs flex. Fit soft TPU or foam feet.

### 3. Let ArduPilot land it softly
- Fit a downward **LiDAR** (Benewake **TF-Luna**) to the Pixhawk's **I2C** port, not to the Pi,
  through an I2C splitter so the compass stays connected. Put the TF-Luna in I2C mode (its pin 5 to
  GND); wires 5V, GND, SDA, SCL. SERIAL 4/5 is taken by the GPS on this Pixhawk. Don't use a Sharp IR
  sensor: sunlight blinds it outdoors.
- Load [`drone/ardupilot/s550_landing.param`](../drone/ardupilot/s550_landing.param) in Mission
  Planner (*Full Parameter List → Load from file → Write*), then reboot. It sets up:
  - the LiDAR
  - the final descent speed: **0.3 m/s** below 10 m
  - a maximum stick descent of 1 m/s
  - a battery failsafe that **lands before the battery sags**
  - the TELEM2 link to the Pi at **115200** (`DRONE_MAVLINK_BAUD=115200` on the Pi must match)

  Read the comments in the file: some names differ between ArduPilot versions.
- Check the LiDAR in Mission Planner: the *Status* tab should show `rangefinder1` changing as you
  lift the drone.
- **Land with the LAND mode switch, not by pulling the throttle down.** Run Autotune once after
  the mechanical fix.

### 4. The Pi's landing guard (`drone/landing_guard.py`)
Wire the Pi to Pixhawk **TELEM2**:

| Pi | Pixhawk TELEM2 |
|---|---|
| Pin 8 (TX) | Pin 3 (RX) |
| Pin 10 (RX) | Pin 2 (TX) |
| Pin 6 (GND) | Pin 6 (GND) |
| — | Pin 1 (5 V): leave unconnected |

On the Pi, enable the serial port: `raspi-config` → Interface → Serial (login shell **no**,
hardware **yes**). Then in its `.env` set `DRONE_MAVLINK=/dev/serial0` and restart `dronecam`.
The guard runs inside the camera stream, on the same frames:

| What | When | What it does |
|---|---|---|
| **Landing spot check** | Landing (LAND, RTL, or the LAND item of an AUTO mission), below 5 m | YOLO looks at the middle of the downward picture, about 3 times a second. A cow or person there shows **BLOCKED** on Live view. With `DRONE_ALLOW_HOLD=1` the Pi asks for **BRAKE** (hover in place), waits until the spot has been clear for 3 s, then asks for LAND/AUTO again, so **the landing carries on by itself**. Below 1.5 m, or on a weak battery (< 11.4 V, just above the 11.3 V battery failsafe), it lands anyway. After 3 holds in one approach, or a minute of waiting, it shows "pilot, take over" |
| **Landing pad** | Landing | Finds the pad's ArUco markers and sends their direction to ArduPilot about 10–15 times a second (ArduPilot wants at least 2 Hz). It sends `distance = 0`, so ArduPilot uses its own LiDAR. With `PLND_ENABLED=1`, ArduPilot steers onto the pad |
| **Touchdown record** | Every landing | Descent speed, impact g and battery, rated **OK** (≤ 0.5 m/s and ≤ 2.5 g), **HARD** or **BAD** |
| **Flight video** | While armed | Saved to `DRONE_RECORD_DIR` as one `.avi` per flight, a clean picture for training the aerial cow model. About 1 GB per 10 min |

**Landing pad:** run `python -m drone.make_pad` to get `landing_pad.png`, a 1 m pad with a big marker (id 0) and
a small one (id 1) next to it. Print it matte and glue it flat on a board. The guard uses the
biggest marker it can see: the big one from high up, the small one in the last metre. A 1 m pad
reads from about 10 m with the Pi Camera at 640×480; a 60 cm pad from about 6 m. Above that,
ArduPilot descends straight down until the pad comes into view.

Optional sharper angles: calibrate the camera (OpenCV chessboard/ChArUco), save `camera_matrix`
and `dist_coeffs` to an `.npz`, and set `DRONE_CAM_CALIB`. Without it, the field of view is used,
which is fine for the Pi Camera's lens.

### 5. Autonomous flight (`drone/mission.py`)
Set `DRONE_MISSION` on the drone Pi:

| Mission | What it flies |
|---|---|
| `hover:alt=10,time=30` | Take off to 10 m, hold 30 s while the camera records, then land with the landing guard and pad |
| `square:alt=12,side=20` | Take off, fly a 20 m square around the launch spot (2 s stop at each corner), come back, land on the launch spot. Needs a GPS fix |

Limits: height 3–30 m, square side up to 60 m, so it stays inside the geofence in the param file
(40 m up, 50 m radius).

The Pi uploads the mission to the Pixhawk while it is disarmed. It uploads again after a Pixhawk
reboot, and again for a square if you carry the drone more than 5 m to a new spot. Live view
shows "ready: arm, then switch to AUTO".

**Flying it:**
1. Put the pad (or just clear ground) under the drone. Wait for the GPS fix.
2. **Arm in Loiter** yourself. The Pi never arms.
3. Flip the mode switch to **AUTO** and raise the throttle a little. It takes off, flies the
   mission, records, and lands by itself.
4. **To take over at any moment, flip to Loiter.** The Pi stops asking for modes as soon as the
   pilot changes one.

Safety nets that don't depend on the Pi:
- RC signal lost → RTL (`FS_THR_ENABLE`)
- low battery → land (`BATT_FS_*`)
- fence breach → RTL (`FENCE_*`)

### Test order
0. **Laptop, automatic SITL check (Windows, no WSL):** [`drone/sitl_check.py`](../drone/sitl_check.py)
   loads the real param files into ArduPilot's simulated hexacopter and runs the Pi's own code
   (FlightLink, landing guard, mission) on a second MAVLink port, as on TELEM2. Get the Windows
   SITL build (`ArduCopter.elf` + the `cyg*.dll` files from
   firmware.ardupilot.org/Tools/MissionPlanner/sitl/CopterStable, renamed `ArduCopter.exe`) and
   `copter.parm` (ArduPilot repo, `Tools/autotest/default_params/`) into one folder, then in it:
   ```powershell
   python -m drone.sitl_check --write-defaults s550_sitl.parm     # again after changing a .param file
   .\ArduCopter.exe --model hexa --defaults copter.parm,s550_sitl.parm -I0 --home -35.363261,149.165230,584,353
   # second window, in the repo (about 8 minutes):
   python -m drone.sitl_check arm_refused_low_battery soft_land guard_hold_and_resume mission_hover
   # the battery check drains the whole 8 Ah pack: start SITL with --speedup 8 for it
   python -m drone.sitl_check battery_failsafe_lands --pack-ah 8
   ```
   Don't pass `-w`: SITL re-runs its own command line on every reboot and would wipe the
   parameters (delete `eeprom.bin` for a fresh start instead). This build exits when the test
   disconnects, so start it again for each run. Each check after the first reboots SITL, which
   gives it a fresh pack, as you would swap batteries in the field. `--set NAME=VALUE` tries
   another value in SITL only. To watch a run live, connect Mission Planner over TCP to
   127.0.0.1:5763; to replay one in 3D, drop SITL's `logs/*.BIN` on plot.ardupilot.org.

   | Check | Passes when | 1 Dec 2026 (8 Ah pack, TELEM2 115200, LiDAR on I2C) |
   |---|---|---|
   | `arm_refused_low_battery` | a 10.3 V pack is refused | refused: "Battery 1 below minimum arming voltage" |
   | `soft_land` | LAND from 10 m touches down at ≤ 0.5 m/s, rated OK by the Pi | 0.30 m/s, 1.3 g, OK |
   | `guard_hold_and_resume` | a cow on the spot below 5 m → BRAKE, held while it stays; clear 3 s → LAND, soft touchdown | BRAKE at 4.9 m, held 8 s, LAND 3 s after clear, 0.30 m/s OK |
   | `mission_hover` | the Pi uploads `hover:alt=8,time=10`; arm in Loiter, AUTO: takes off, hovers, lands itself | 0.31 m/s, OK |
   | `battery_failsafe_lands` | a whole pack drains in a hover: LAND starts before it sinks, and it touches down at ≤ 0.5 m/s | LAND at 11.29 V from 9.0 m, touchdown 0.32 m/s |

   SITL's battery model sags much faster than a real pack (the failsafe fired after ~2.9 of the 8 Ah),
   so it says nothing about real flight time. Read that from the first real hover's log.

   **What SITL taught us**, and changed in both `.param` files:
   - This hexacopter on 3S starts losing height at about **11.0 V under load** (SITL reports
     "Potential Thrust Loss"). With the old `BATT_LOW_VOLT 10.5` and a 10 s timer it was already
     sinking when the failsafe fired and hit the ground at 1.3–1.6 m/s, like the logged crashes.
     A pack that suddenly reads ~10.3 V under load fell at 4.4 m/s. Motor voltage compensation
     (`MOT_BAT_VOLT_MAX/MIN`) did not change this in SITL.
   - Now: `BATT_LOW_VOLT 11.3` → LAND, `BATT_CRT_VOLT 11.0`, `BATT_LOW_TIMER 5`,
     `BATT_ARM_VOLT 12.0` (it sags ~0.7 V on take-off), and `LAND_ALT_LOW_M 3` (slow 0.3 m/s only
     for the last 3 m: from 8 m the old 10 m setting took ~27 s and the pack sagged to thrust loss
     just before touchdown, 0.53 m/s; now ~13 s and 0.33 m/s). The landing guard no longer holds
     below 11.4 V, so it never fights the failsafe.
   - SITL's battery is harsher than the real one (the logs show the real drone still flying at
     ~10.3 V under load), so these values err on the safe side: expect shorter flights. Once the
     current sensor reads again, `BATT_FS_VOLTSRC 1` (sag-compensated) can buy some of it back.
   - Landing by pulling the throttle stick down arrives at `PILOT_SPD_DN` (1 m/s), which rates
     HARD: land with the LAND switch.
1. **Laptop with SITL (WSL):** `sim_vehicle.py -v ArduCopter -f hexa --out=udp:<laptop-ip>:14550`, then
   ```powershell
   python -m drone.camera_stream --camera webcam --mavlink udpin:0.0.0.0:14550 --mission hover:alt=10,time=20
   ```
   Live view should say "ready". In the SITL console: `mode loiter`, `arm throttle`, `mode auto`,
   `rc 3 1500`. Check that it takes off, hovers, lands, and records a touchdown. Hold the printed
   pad in front of the webcam during the landing and check the MAVLink Inspector shows
   LANDING_TARGET. Show a cow photo and check it holds; take the photo away and check it resumes.
2. **Bench, props off, on battery:**
   - The Pi shows the Pixhawk mode and the LiDAR height.
   - Mission Planner → *Plan* → *Read* shows the uploaded mission.
   - Flipping the RC switch changes the mode on the dashboard.
3. **Field, manual first:** hover at 2 m, then LAND over grass, 5 times. Every record should be
   **OK**. Check the plate.
4. **Field, pad:** set `PLND_ENABLED=1`. Fly LAND from 5 m over the pad. Check the PL log
   (`TAcq` = 1 while the pad is in view; `Heal` = 1).
5. **Field, autonomous:** start with `hover:alt=5,time=10`, then raise the height step by step.
   Keep a hand on the mode switch every time.

Sources used for this design:
- ArduPilot [precision landing](https://ardupilot.org/copter/docs/precision-landing-and-loiter.html)
  and [MAVLink precision landing](https://ardupilot.org/dev/docs/mavlink-precision-landing.html)
- the MAVLink [landing target protocol](https://mavlink.io/en/services/landing_target.html)
- ideas from [goodrobots/vision_landing](https://github.com/goodrobots/vision_landing): a big and a
  small marker, frame timestamps
