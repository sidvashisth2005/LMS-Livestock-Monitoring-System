# Drone config baseline (30 Nov 2026)

A frozen copy of the drone settings as they were after the first full software test
(landing guard, BRAKE hold, pad, touchdown record all working in simulation).
**Don't edit the files in this folder.** Change the live copies, and use these to go back.

Git tag `drone-config-baseline` points to the same moment, with all of the drone code.

| File here | Live copy | What it is |
|---|---|---|
| `s550_landing.param` | `drone/ardupilot/s550_landing.param` | ArduPilot parameters for the Pixhawk (LiDAR, slow landing, failsafes, fence, TELEM2) |
| `pi.env.example` | `~/lms-rover/.env` on each Pi (from `infra/pi/pi.env.example`) | Drone Pi and rover Pi #2 settings (camera, MAVLink, guard detector, hold, pad, mission) |
| `laptop.env.example` | `.env` on the laptop | `DRONE_URL`, `DRONE_TOKEN` |
| `lms-drone-cam.service`, `lms-drone-vision.service` | `infra/pi/` | systemd services on the Pis |
| `guard_defaults.txt` | `GuardConfig` in `drone/landing_guard.py` | Landing guard numbers (5 m check height, 1.5 m no-hold height, 10.8 V, 3 s resume, OK/HARD/BAD limits) |

Mission limits at this point (`drone/mission.py`): height 3–30 m, square side up to 60 m, hover up to 180 s.

## The Pixhawk's own original parameters

`pixhawk_original.param` was rebuilt on 30 Nov 2026 from DataFlash log 49 (ArduCopter 4.7.1, the last
setup before the Pixhawk was factory-reset that day), 1018 parameters. It is the setup as it flew,
including its faults (pre-arm checks off, GPS off): to fly, load
`drone/ardupilot/s550_restore_4.7.1.param` instead, which is the same setup with those fixed.

### How it was meant to be made

The real "factory" state of the drone is on the Pixhawk, not in this repo. **Before** loading
`s550_landing.param` for the first time, connect Mission Planner and go to
*Config → Full Parameter List → Save to file*. Save it here as `pixhawk_original.param`.
That file is what brings the drone back exactly as it flew before.

## Going back

- One file: `git checkout drone-config-baseline -- drone/ardupilot/s550_landing.param`
  (or copy it from this folder).
- All drone code and config: `git checkout drone-config-baseline -- drone infra/pi`
- Pixhawk: Mission Planner → *Full Parameter List → Load from file* → `pixhawk_original.param`
  (or `s550_landing.param`) → *Write Params* → reboot the Pixhawk.
