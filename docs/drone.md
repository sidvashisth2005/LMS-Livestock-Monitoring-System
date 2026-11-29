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

- The drone feed uses `aerial.onnx`, which was trained on drone pictures. It finds cows and
  sheep well. It is **weak on people seen from high up**, because they are tiny. See
  [Aerial model](#aerial-model) below.
- Rover Pi #2 runs about 8 detections per second on a Pi 4. The drone stream is 15 fps, and
  the detector always takes the newest frame, so it stays live (no growing delay).
- Detections are not GPS-tagged yet. The landing guard below reads the Pixhawk, but the
  dashboard's cow detection doesn't use it yet.

## Aerial model

`ml/detection/models/aerial.onnx` (with `aerial_ncnn_model/` for NCNN) is YOLO11n fine-tuned
to find **cow, person and sheep** in pictures taken from a drone looking down. Rover Pi #2
uses it for the drone feed: `DRONE_DETECTOR=yolo:ml/detection/models/aerial.onnx@416`.

**Training data**

`python -m ml.detection.prepare_aerial --no-opencows` builds the dataset: 8,267 training and
1,732 validation images.

| Source | What it gives |
|---|---|
| [WAID](https://github.com/xiaohuicui/WAID) | Cattle and sheep from drones, plus other animals as "not a cow" examples. The WAID test split is left out |
| [VisDrone2019-DET](https://github.com/VisDrone/VisDrone-Dataset) | People in drone footage over towns |

Training ran on an RTX 3050 Laptop GPU at 640 px for 45 epochs. Scores stopped improving
after epoch 42.

**Results** on the 1,732 validation images (mAP50; P = precision, R = recall):

| Model | All | Cow | Sheep | Person |
|---|---|---|---|---|
| Stock COCO YOLO11n, 640 | 0.096 | 0.155 | 0.021 | 0.113 |
| aerial, 640 | 0.778 | 0.964 (P 0.93, R 0.95) | 0.969 (P 0.90, R 0.97) | 0.400 (P 0.70, R 0.31) |
| **aerial, 416 (Pi export)** | 0.706 | 0.943 (P 0.91, R 0.92) | 0.929 (P 0.82, R 0.93) | 0.247 (P 0.62, R 0.20) |

The exported 416 model runs about twice as fast as 640 (17 vs 33 ms per image on a laptop
CPU). At 416 the cow score drops only from 0.964 to 0.943. The ONNX and NCNN exports give the
same results through `rover/vision.py`.

**Limits**

- **People:** VisDrone people are often only 10–30 pixels tall, so the model misses many of
  them from height. For that reason the **landing guard keeps the stock COCO model**
  (`DRONE_GUARD_DETECTOR`). Below 5 m, people look close up, and the COCO model also knows
  horse, dog and cat, which the aerial model doesn't.
- **The cows in the training data are not your cows:** the WAID cattle are from other
  countries and other kinds of land. Flight videos saved in `DRONE_RECORD_DIR` are the best
  extra training data. Label a few hundred frames, add them to the dataset and retrain.
- **Black-and-white (Holstein / HF) cows fail.** The model was tested on all 3,707
  OpenCows2020 images, which it never saw in training. It scored only **0.04 cow mAP50**
  (recall 0.08) at both 416 and 640.
  - From a drone, it splits one black-and-white cow into many small "sheep".
  - It misses big close-up cows (2–4 m) altogether.

  The WAID cattle it learned from are mostly small brown cows, which is why it fails here.

  **Fix before relying on it for HF herds:** rebuild the dataset *with* OpenCows (drop
  `--no-opencows`; whole 50-frame blocks go to validation) and retrain. Also add your own
  labelled flight frames.

**To retrain**

```
python -m ml.detection.prepare_aerial --downloads D:/lms-ml/downloads --out D:/lms-ml/data/aerial
python -m ml.detection.train --data D:/lms-ml/data/aerial --epochs 50 --imgsz 640 --batch 8 --name aerial-yolo11n
python -m ml.detection.export --weights <run>/weights/best.pt --out-name aerial --imgsz 416
```

## Safe landing (the bottom plate keeps breaking)

The S550's bottom plate is also the power board. A crack there can cut power to the motors in
the air, so fix this before flying with the Pi.

**Who does what.** ArduPilot on the Pixhawk balances all six motors about 400 times a second.
The Pi with its camera manages about 8 frames a second, roughly 50 times slower. So the Pi
**never** controls the motors. It watches, warns, and at most asks the Pixhawk to hold or to
steer onto a pad. The pilot's RC mode switch always wins.

### 1. Find out why it breaks (no code)
- Look at where the plate cracks. Next to the landing-leg screws means the legs pass every impact
  straight into the PCB.
- Copy the `.bin` logs from the Pixhawk SD card and open them in Mission Planner → *Review a Log*.
  At each touchdown look at:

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
- Fit a downward **LiDAR** (Benewake **TF-Luna** or **TFmini-S**) to the Pixhawk **SERIAL 4/5**
  port, not to the Pi. Don't use a Sharp IR sensor: sunlight blinds it outdoors.
- Load [`drone/ardupilot/s550_landing.param`](../drone/ardupilot/s550_landing.param) in Mission
  Planner (*Full Parameter List → Load from file → Write*), then reboot. It sets up:
  - the LiDAR
  - the final descent speed: **0.3 m/s** below 10 m
  - a maximum stick descent of 1 m/s
  - a battery failsafe that **lands before the battery sags**
  - the TELEM2 link to the Pi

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
| **Landing spot check** | Landing (LAND, RTL, or the LAND item of an AUTO mission), below 5 m | YOLO looks at the middle of the downward picture, about 3 times a second. A cow or person there shows **BLOCKED** on Live view. With `DRONE_ALLOW_HOLD=1` the Pi asks for **BRAKE** (hover in place), waits until the spot has been clear for 3 s, then asks for LAND/AUTO again, so **the landing carries on by itself**. Below 1.5 m, or on a weak battery (< 10.8 V), it lands anyway. After 3 holds in one approach, or a minute of waiting, it shows "pilot, take over" |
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
