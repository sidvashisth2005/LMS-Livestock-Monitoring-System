"""Continue training the stock YOLO11n for the rover's low camera, without making it forget people.

    ~/lms-ml/bin/python -m ml.detection.train_follow        (WSL, after prepare_follow)

Frozen backbone, small learning rate, COCO's own class numbers. Scores the stock and the new model on whole
photos (val) and low crops (val_low) at the rover's 320 px. `use_it` in the report is true only when the
new model finds people at least as well on whole photos (within 0.5 points of recall and mAP50) AND better
on low crops; otherwise the rover keeps the stock model.
"""

import argparse
import json
import time
from pathlib import Path

from ultralytics import YOLO

from ml.detection.prepare_follow import KEEP, OUT
from ml.detection.train import ThermalGuard

RUNS = Path.home() / "lms-runs"
NAME = "follow-yolo11n"


def score(model: YOLO) -> dict:
    out = {}
    for split in ("val", "val_low"):
        data = str(OUT / f"{split}.yaml")
        m = model.val(data=data, imgsz=320, batch=16, classes=list(KEEP.values()), plots=False, verbose=False)
        rows = {}
        for n, c in enumerate(m.box.ap_class_index):
            p, r, ap50, ap = m.box.class_result(n)
            rows[model.names[int(c)]] = {"precision": p, "recall": r, "mAP50": ap50, "mAP50_95": ap}
        out[split] = {k: {a: round(float(b), 4) for a, b in v.items()} for k, v in rows.items()}
        out[split]["all_mAP50"] = round(float(m.box.map50), 4)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--epochs", type=int, default=25)
    ap.add_argument("--lr", type=float, default=0.0005)
    ap.add_argument("--resume", action="store_true", help="go on from the last finished epoch")
    args = ap.parse_args()
    stock = str(RUNS / "yolo11n.pt")
    report = {"args": vars(args), "stock": score(YOLO(stock))}
    print("stock", json.dumps(report["stock"]), flush=True)
    last = RUNS / NAME / "weights" / "last.pt"
    model = YOLO(str(last) if args.resume else stock)
    guard = ThermalGuard(RUNS / f"{NAME}-thermal.csv", 78, 70, 0.05, 20)
    model.add_callback("on_train_batch_end", guard)
    t0 = time.time()
    model.train(
        resume=args.resume, data=str(OUT / "val.yaml"),
        epochs=args.epochs, imgsz=416, batch=16, workers=2, device=0, freeze=10,
        optimizer="AdamW", lr0=args.lr, lrf=0.05, warmup_epochs=1, mosaic=0.5, close_mosaic=8, patience=10,
        project=str(RUNS), name=NAME, exist_ok=True, seed=0, plots=False,
    )  # fmt: skip
    report["train_minutes"] = round((time.time() - t0) / 60, 1)
    report["max_temp_c"] = guard.max_temp
    report["new"] = score(YOLO(str(RUNS / NAME / "weights" / "best.pt")))
    old, new = report["stock"], report["new"]
    report["use_it"] = (
        all(new["val"]["person"][k] >= old["val"]["person"][k] - 0.005 for k in ("recall", "mAP50"))
        and new["val_low"]["person"]["mAP50"] > old["val_low"]["person"]["mAP50"]
        and new["val_low"]["person"]["recall"] > old["val_low"]["person"]["recall"]
    )
    (RUNS / NAME / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
