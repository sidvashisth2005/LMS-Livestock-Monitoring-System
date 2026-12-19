"""The planner and the learned policy on the same rooms neither has seen.

    ~/lms-ml/bin/python -m ml.nav.compare --rooms 500

Both run through the code the rover runs (rover/planner.py), one control step every 0.1 s. Writes
ml/nav/report.json; `use` is the navigator with fewer collisions (ties: more arrivals).
"""

import argparse
import json
import math
from multiprocessing import Pool
from pathlib import Path

import torch

from ml.nav.env import DT, Rooms
from rover.config import RoverConfig
from rover.planner import PlannerNavigator, PolicyNavigator

NAVS = {"planner": PlannerNavigator, "learned": PolicyNavigator}
SEED = 900_001  # training uses small seeds


def drive(job) -> list[dict]:
    name, rooms, seed = job
    torch.set_num_threads(1)
    env = Rooms(rooms, "cpu", seed)
    navs = [NAVS[name](RoverConfig()) for _ in range(rooms)]
    result: list[dict | None] = [None] * rooms
    while any(r is None for r in result):
        v, w = torch.zeros(rooms), torch.zeros(rooms)
        for i, nav in enumerate(navs):
            if result[i] is not None:
                continue
            now, pose = float(env.t[i]) * DT, tuple(env.est[i].tolist())
            sonar = float(env.sonar[i])
            sonar = None if math.isinf(sonar) else sonar
            nav.observe(pose, sonar, now)
            v[i], w[i] = nav.steer(pose, tuple(env.goal_est[i].tolist()), sonar, now)
        arrived, hit, timeout, _, _ = env.step(v, w, torch.zeros(rooms, 2))
        for i in range(rooms):
            # it cannot know better than its own position, which drifts: standing on the goal as it
            # believes counts, the distance left is in "cm_off"
            there = bool(arrived[i]) or float((env.goal_est[i] - env.est[i, :2]).norm()) < 8
            if result[i] is None and (there or hit[i] or timeout[i]):
                end = "hit" if hit[i] else "arrived" if there else "too slow"
                off = float((env.goal[i] - env.pose[i, :2]).norm())
                result[i] = {"end": end, "seconds": round(float(env.t[i]) * DT, 1), "off": round(off)}
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--rooms", type=int, default=500)
    ap.add_argument("--only", choices=list(NAVS))
    args = ap.parse_args()
    report = {"rooms": args.rooms}
    parts = 5
    with Pool(parts) as pool:
        for name in [args.only] if args.only else NAVS:
            runs = pool.map(drive, [(name, args.rooms // parts, SEED + k) for k in range(parts)])
            runs = [r for part in runs for r in part]
            times = sorted(r["seconds"] for r in runs if r["end"] == "arrived")
            report[name] = {e: sum(r["end"] == e for r in runs) for e in ("arrived", "hit", "too slow")}
            off = sorted(r["off"] for r in runs if r["end"] == "arrived")
            report[name]["cm_off_90_percent"] = off[int(len(off) * 0.9)] if off else None
            report[name]["median_seconds"] = times[len(times) // 2] if times else None
            print(name, report[name], flush=True)
    if not args.only:
        report["use"] = min(NAVS, key=lambda n: (report[n]["hit"], -report[n]["arrived"]))
        (Path(__file__).resolve().parent / "report.json").write_text(json.dumps(report, indent=2))
        print("use:", report["use"])


if __name__ == "__main__":
    main()
