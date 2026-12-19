"""Dataset for the follower: the rover's camera is 20-30 cm above the floor, so close up it sees legs,
not whole people or animals. COCO hardly has such pictures, so they are cut out of it.

    ~/lms-ml/bin/python -m ml.detection.prepare_follow        (WSL, after prepare_cow_person)

Uses the COCO photos already downloaded for the cow+person model, plus the COCO validation photos with
dogs, cats, horses, sheep and birds (~60 MB). Labels keep COCO's own 80 class numbers, so training
continues the stock model with its head instead of replacing it (what made the cow+person model
forget people). Writes ~/lms-data/follow: train (photos + one low crop each), val (whole photos),
val_low (low crops of the val photos).
"""

import argparse
import json
import random
import shutil
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2

KEEP = {"person": 0, "bird": 14, "cat": 15, "dog": 16, "horse": 17, "sheep": 18, "cow": 19}
COCO = Path.home() / "fiftyone" / "coco-2017"
OLD = Path.home() / "lms-data" / "cow_person" / "images"
OUT = Path.home() / "lms-data" / "follow"
CACHE = Path.home() / "lms-data" / "coco_val"


def load(split: str):
    raw = json.loads((COCO / "raw" / f"instances_{split}2017.json").read_text())
    cls = {c["id"]: KEEP[c["name"]] for c in raw["categories"] if c["name"] in KEEP}
    boxes = defaultdict(list)
    crowd = set()
    for a in raw["annotations"]:
        if a["category_id"] not in cls:
            continue
        if a["iscrowd"]:
            crowd.add(a["image_id"])
        else:
            x, y, w, h = a["bbox"]
            boxes[a["image_id"]].append((cls[a["category_id"]], x, y, x + w, y + h))
    return {i["id"]: i["file_name"] for i in raw["images"]}, boxes, crowd


def low_crop(shape, boxes, rng: random.Random):
    """A 4:3 window on the lower part of one big person or animal, or None: (window, its boxes)."""
    h, w = shape[:2]
    big = [b for b in boxes if b[4] - b[2] > 0.35 * h and b[3] - b[1] > 24]
    if not big:
        return None
    _, x1, y1, x2, y2 = rng.choice(big)
    top = y1 + rng.uniform(0.35, 0.65) * (y2 - y1)
    bottom = min(h, y2 + rng.uniform(0.0, 0.12) * (y2 - y1))
    ch = bottom - top
    cw = max(ch * 4 / 3, (x2 - x1) * 1.1)
    cw = min(cw, w)
    if ch < 60 or cw < 80:
        return None
    left = (x1 + x2) / 2 - cw * rng.uniform(0.35, 0.65)
    left = max(0.0, min(w - cw, left))
    out = []
    for c, a, b, d, e in boxes:
        ix1, iy1, ix2, iy2 = max(a, left), max(b, top), min(d, left + cw), min(e, bottom)
        if ix2 - ix1 < 6 or iy2 - iy1 < 6:
            continue
        seen = (ix2 - ix1) * (iy2 - iy1) / max(1.0, (d - a) * (e - b))
        if seen < 0.12:
            continue
        out.append((c, ix1 - left, iy1 - top, ix2 - left, iy2 - top))
    return (int(left), int(top), int(left + cw), int(bottom)), out


def write(img, boxes, split: str, stem: str) -> None:
    h, w = img.shape[:2]
    cv2.imwrite(str(OUT / "images" / split / f"{stem}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    lines = [
        f"{c} {(x1 + x2) / 2 / w:.6f} {(y1 + y2) / 2 / h:.6f} {(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}"
        for c, x1, y1, x2, y2 in boxes
    ]
    (OUT / "labels" / split / f"{stem}.txt").write_text("\n".join(lines))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-val-download", type=int, default=420)
    args = ap.parse_args()
    if OUT.exists():
        shutil.rmtree(OUT)
    for split in ("train", "val", "val_low"):
        for kind in ("images", "labels"):
            (OUT / kind / split).mkdir(parents=True)
    rng = random.Random(0)
    count = defaultdict(int)

    names, boxes, crowd = load("train")
    by_file = {Path(f).stem: i for i, f in names.items()}
    for p in sorted((OLD / "train").glob("coco_*.jpg")):
        i = by_file.get(p.stem.removeprefix("coco_"))
        img = cv2.imread(str(p))
        if i is None or i in crowd or img is None:
            continue
        write(img, boxes[i], "train", p.stem)
        count["train"] += 1
        low = low_crop(img.shape, boxes[i], rng)
        if low:
            (a, b, c, d), bx = low
            write(img[b:d, a:c], bx, "train", p.stem + "_low")
            count["train_low"] += 1

    names, boxes, crowd = load("val")
    CACHE.mkdir(exist_ok=True)
    have = {}
    for p in (OLD / "val").glob("coco_*.jpg"):
        have[p.stem.removeprefix("coco_")] = p
    want = [i for i, bx in boxes.items() if any(b[0] not in (0, 19) for b in bx) and i not in crowd]
    rng.shuffle(want)
    todo = [names[i] for i in want if Path(names[i]).stem not in have][: args.max_val_download]

    def fetch(name: str) -> None:
        if (CACHE / name).exists():
            return
        try:
            with urllib.request.urlopen(f"http://images.cocodataset.org/val2017/{name}", timeout=15) as r:
                (CACHE / name).write_bytes(r.read())
        except OSError as e:
            print("skipped", name, e)

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(fetch, todo))
    for p in CACHE.glob("*.jpg"):
        have[p.stem] = p
    by_file = {Path(f).stem: i for i, f in names.items()}
    for stem, p in sorted(have.items()):
        i = by_file.get(stem)
        img = cv2.imread(str(p))
        if i is None or i in crowd or img is None:
            continue
        write(img, boxes[i], "val", stem)
        count["val"] += 1
        low = low_crop(img.shape, boxes[i], rng)
        if low:
            (a, b, c, d), bx = low
            write(img[b:d, a:c], bx, "val_low", stem)
            count["val_low"] += 1

    from ultralytics import YOLO

    all_names = YOLO(str(Path.home() / "lms-runs" / "yolo11n.pt")).names
    for split in ("val", "val_low"):
        text = [f"path: {OUT}", "train: images/train", f"val: images/{split}", "names:"]
        text += [f"  {k}: {v}" for k, v in all_names.items()]
        (OUT / f"{split}.yaml").write_text("\n".join(text) + "\n")
    (OUT / "manifest.json").write_text(json.dumps(count, indent=2))
    print(dict(count))


if __name__ == "__main__":
    main()
