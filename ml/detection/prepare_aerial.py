"""Build the aerial (drone, looking down) detection dataset: cow, person, sheep, in YOLO format.

    python -m ml.detection.prepare_aerial --downloads D:/lms-ml/downloads --out D:/lms-ml/data/aerial

Sources (zips in --downloads, read directly without unpacking everything):
- opencows2020.zip   University of Bristol OpenCows2020, detection part: Holstein-Friesian cows
                     filmed from a drone / overhead, YOLO labels (real images only, not the synthetic ones).
                     Non-Commercial Government Licence v2.0.
- waid.zip           WAID (Wildlife Aerial Images from Drone, github.com/xiaohuicui/WAID): cattle and
                     sheep (zebra/seal/camel/kiang images kept as a few "not a cow" negatives).
- visdrone_*.zip     VisDrone2019-DET (drone footage over towns): pedestrians/people -> person.

Images are shrunk so the longest side is at most --max-side (1024) to save disk; labels are
normalised, so they don't change. Each image also gets a COCO-id label copy (labels_coco/) so
ml/detection/train.py can score the stock COCO model on the same validation images.
"""

import argparse
import json
import random
import re
import zipfile
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

CLASSES = {"cow": 0, "person": 1, "sheep": 2}
COCO_IDS = {"cow": 19, "person": 0, "sheep": 18}
TO_COCO = {CLASSES[n]: COCO_IDS[n] for n in CLASSES}


class Writer:
    def __init__(self, out: Path, max_side: int):
        self.out, self.max_side = out, max_side
        self.counts: Counter = Counter()
        for sub in ("images", "labels", "labels_coco"):
            for split in ("train", "val"):
                (out / sub / split).mkdir(parents=True, exist_ok=True)

    def add(self, data: bytes, split: str, stem: str, rows: list[tuple], source: str) -> bool:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return False
        h, w = img.shape[:2]
        s = self.max_side / max(h, w)
        if s < 1:
            img = cv2.resize(img, (round(w * s), round(h * s)), interpolation=cv2.INTER_AREA)
        cv2.imwrite(str(self.out / "images" / split / f"{stem}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        fmt = "{} {:.6f} {:.6f} {:.6f} {:.6f}"
        (self.out / "labels" / split / f"{stem}.txt").write_text("\n".join(fmt.format(*r) for r in rows))
        coco = [(TO_COCO[r[0]], *r[1:]) for r in rows]
        (self.out / "labels_coco" / split / f"{stem}.txt").write_text("\n".join(fmt.format(*r) for r in coco))
        self.counts[(source, split)] += 1
        for r in rows:
            self.counts[(source, split, r[0])] += 1
        return True


def yolo_rows(text: str, mapping: dict) -> list[tuple]:
    rows = []
    for line in text.splitlines():
        p = line.split()
        if len(p) >= 5 and int(float(p[0])) in mapping:
            cx, cy, bw, bh = (min(1.0, max(0.0, float(v))) for v in p[1:5])
            if bw > 0 and bh > 0:
                rows.append((mapping[int(float(p[0]))], cx, cy, bw, bh))
    return rows


def opencows(z: zipfile.ZipFile, w: Writer, val_frac: float, rng: random.Random) -> None:
    """Real images are 000001..003707; frames come from videos, so whole blocks of 50 consecutive
    images go to val (a random split would leak near-identical frames into val)."""
    names = z.namelist()
    imgs = {}
    for n in names:
        m = re.search(r"detection_and_localisation/images/(\d+)\.jpg$", n)
        if m and int(m.group(1)) <= 3707:
            imgs[int(m.group(1))] = n
    labels = {
        int(m.group(1)): n
        for n in names
        if (m := re.search(r"detection_and_localisation/labels-darknet/(\d+)\.txt$", n))
    }
    blocks = sorted({i // 50 for i in imgs})
    val_blocks = set(rng.sample(blocks, max(1, round(len(blocks) * val_frac))))
    for i, n in sorted(imgs.items()):
        if i not in labels:
            continue
        rows = yolo_rows(z.read(labels[i]).decode(), {0: CLASSES["cow"]})
        split = "val" if i // 50 in val_blocks else "train"
        w.add(z.read(n), split, f"opencows_{i:06d}", rows, "opencows")


def waid(z: zipfile.ZipFile, w: Writer, rng: random.Random, max_sheep: int, max_neg: int) -> None:
    """WAID classes.txt: sheep, cattle, seal, camelus, kiang, zebra (ids 0-5)."""
    mapping = {0: CLASSES["sheep"], 1: CLASSES["cow"]}
    names = z.namelist()
    label_of = {}
    for n in names:
        m = re.search(r"WAID/labels/(train|valid|test)/(.+)\.txt$", n)
        if m:
            label_of[(m.group(1), m.group(2))] = n
    items = []
    for n in names:
        m = re.search(r"WAID/images/(train|valid|test)/(.+)\.(jpe?g|png)$", n, re.I)
        if m and (m.group(1), m.group(2)) in label_of:
            items.append((m.group(1), m.group(2), n))
    rng.shuffle(items)
    taken = Counter()
    for part, stem, n in items:
        if part == "test":
            continue  # kept out entirely
        split = "val" if part == "valid" else "train"
        rows = yolo_rows(z.read(label_of[(part, stem)]).decode(), mapping)
        has_cow = any(r[0] == CLASSES["cow"] for r in rows)
        has_sheep = any(r[0] == CLASSES["sheep"] for r in rows)
        if has_cow:
            kind = "cow"
        elif has_sheep:
            kind = "sheep"
            if taken[(split, kind)] >= (max_sheep if split == "train" else max_sheep // 5):
                continue
        else:
            kind = "neg"  # zebra / seal / camel / kiang only: teaches "not a cow"
            if taken[(split, kind)] >= (max_neg if split == "train" else max_neg // 5):
                continue
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", stem)
        if w.add(z.read(n), split, f"waid_{part}_{safe}", rows, "waid"):
            taken[(split, kind)] += 1


def visdrone(z: zipfile.ZipFile, w: Writer, split: str, cap: int, rng: random.Random) -> None:
    """VisDrone annotation rows: x,y,w,h,score,category,trunc,occl (pixels); category 1 = pedestrian,
    2 = people. Tiny boxes (< 1 % of the image height) are dropped; an image is used only if it has
    a person at least 3 % of the image height (about what a person is from 10-20 m up)."""
    names = z.namelist()
    anns = {Path(n).stem: n for n in names if re.search(r"annotations/[^/]+\.txt$", n)}
    imgs = [n for n in names if re.search(r"images/[^/]+\.jpg$", n) and Path(n).stem in anns]
    rng.shuffle(imgs)
    used = 0
    for n in imgs:
        if used >= cap:
            break
        data = z.read(n)
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
        if img is None:
            continue
        H, W = img.shape[0] * 2, img.shape[1] * 2
        rows, big = [], False
        for line in z.read(anns[Path(n).stem]).decode().splitlines():
            p = [int(v) for v in line.strip().rstrip(",").split(",")[:6] if v.strip() != ""]
            if len(p) < 6 or p[4] == 0 or p[5] not in (1, 2):
                continue
            x, y, bw, bh = p[:4]
            if bh < 0.01 * H:
                continue
            big = big or bh >= 0.03 * H
            rows.append((CLASSES["person"], (x + bw / 2) / W, (y + bh / 2) / H, bw / W, bh / H))
        if rows and big and w.add(data, split, f"visdrone_{Path(n).stem}", rows, "visdrone"):
            used += 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--downloads", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-side", type=int, default=1024)
    ap.add_argument("--max-sheep", type=int, default=2000, help="WAID sheep-only images in train")
    ap.add_argument("--max-neg", type=int, default=500, help="WAID other-animal images in train")
    ap.add_argument("--visdrone-train", type=int, default=2500)
    ap.add_argument("--visdrone-val", type=int, default=300)
    ap.add_argument(
        "--no-opencows",
        dest="opencows",
        action="store_false",
        help="leave OpenCows2020 out (e.g. to keep it as an independent test set)",
    )
    ap.add_argument(
        "--only",
        choices=["opencows", "waid", "visdrone"],
        action="append",
        help="add just these sources to --out (repeatable); counts merge into the existing "
        "manifest.json, so an already-built dataset can be extended without its zips",
    )
    args = ap.parse_args()
    dl, out = Path(args.downloads), Path(args.out)
    want = set(args.only or ["opencows", "waid", "visdrone"])
    if not args.opencows:
        want.discard("opencows")
    rng = random.Random(0)
    w = Writer(out, args.max_side)

    if "opencows" in want:
        cows = dl / "opencows2020.zip"
        if not zipfile.is_zipfile(cows):
            raise SystemExit(f"{cows} missing or not a zip (use --no-opencows to leave it out)")
        with zipfile.ZipFile(cows) as z:
            opencows(z, w, 0.15, rng)
        print("opencows done", flush=True)
    else:
        print("opencows skipped", flush=True)
    if "waid" in want:
        with zipfile.ZipFile(dl / "waid.zip") as z:
            waid(z, w, rng, args.max_sheep, args.max_neg)
        print("waid done", flush=True)
    if "visdrone" in want:
        with zipfile.ZipFile(dl / "visdrone_train.zip") as z:
            visdrone(z, w, "train", args.visdrone_train, rng)
        with zipfile.ZipFile(dl / "visdrone_val.zip") as z:
            visdrone(z, w, "val", args.visdrone_val, rng)
        print("visdrone done", flush=True)

    names = "\n".join(f"  {i}: {n}" for n, i in CLASSES.items())
    (out / "data.yaml").write_text(f"path: {out.as_posix()}\ntrain: images/train\nval: images/val\nnames:\n{names}\n")
    inv = {v: k for k, v in CLASSES.items()}
    old = out / "manifest.json"
    summary = json.loads(old.read_text())["sources"] if args.only and old.exists() else {}
    for src in {k[0] for k in w.counts}:
        summary.pop(src, None)  # a re-added source replaces its old counts
    for key, n in sorted(w.counts.items(), key=str):
        if len(key) == 2:
            summary.setdefault(key[0], {})[f"{key[1]}_images"] = n
        else:
            summary.setdefault(key[0], {})[f"{key[1]}_{inv[key[2]]}_boxes"] = n
    manifest = {"classes": CLASSES, "coco_ids": COCO_IDS, "max_side": args.max_side, "sources": summary}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
