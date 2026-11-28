"""Make the landing-pad image to print: a big ArUco marker (seen from high up) with a small one
right next to it (seen in the last metre), DICT_4X4_50 ids 0 and 1 (DRONE_PAD_MARKERS=0,1).

    python -m drone.make_pad                    -> landing_pad.png, for a 1 m pad (readable from ~10 m)
    python -m drone.make_pad --size-cm 60 --out pad60.png   (60 cm: readable from ~6 m)

Print it on a flex banner / several A4 sheets, glue it flat on a board, and put it where the
drone takes off. Matte paper: a shiny print reflects the sun and hides the marker.
"""

import argparse

import cv2
import numpy as np

DPI = 100  # pixels per inch in the image (scale up when printing)


def make_pad(size_cm: float) -> np.ndarray:
    px_per_cm = DPI / 2.54
    side = int(size_cm * px_per_cm)
    pad = np.full((side, side), 255, np.uint8)
    d = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)

    def tag(mid: int, n: int) -> np.ndarray:
        if hasattr(cv2.aruco, "generateImageMarker"):
            return cv2.aruco.generateImageMarker(d, mid, n)
        return cv2.aruco.drawMarker(d, mid, n)

    big = int(side * 0.58)  # white margin all round = quiet zone the detector needs
    small = int(side * 0.15)
    y0 = (side - big) // 2
    x0 = int(side * 0.05)
    pad[y0 : y0 + big, x0 : x0 + big] = tag(0, big)
    # gap of almost one small marker: ArUco drops one of two markers that sit closer than
    # minMarkerDistanceRate x perimeter (and it was dropping the big one)
    sx = x0 + big + int(side * 0.12)
    sy = (side - small) // 2
    pad[sy : sy + small, sx : sx + small] = tag(1, small)
    cv2.putText(
        pad,
        f"LMS pad  ids 0+1  {size_cm:.0f} cm  FRONT ^",
        (x0, side - int(side * 0.04)),
        cv2.FONT_HERSHEY_SIMPLEX,
        side / 1400,
        0,
        max(1, side // 700),
        cv2.LINE_AA,
    )
    return pad


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--size-cm", type=float, default=100)
    ap.add_argument("--out", default="landing_pad.png")
    args = ap.parse_args()
    cv2.imwrite(args.out, make_pad(args.size_cm))
    print(f"wrote {args.out}: print it {args.size_cm:.0f} x {args.size_cm:.0f} cm")


if __name__ == "__main__":
    main()
