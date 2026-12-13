"""Measure hog detection on videos, with and without the two-stage species
check and the night/fog enhancement. Also runs each video through synthetic
dusk, IR-night and fog versions so the hard conditions can be compared.

    python tools/bench_detection.py samples/*.mp4 --model yoloe-11s-seg.pt --every 25

Prints, per video and variant, the number of hog boxes and frames with at
least one hog. With no ground-truth labels this measures *how much* is found,
not precision: for that, label frames and use `python -m agrishield.dataset evaluate`.
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agrishield.conditions import enhance  # noqa: E402
from agrishield.config import DetectorConfig, _default_watch  # noqa: E402
from agrishield.detector import Detector  # noqa: E402

rng = np.random.default_rng(0)


def dusk(img):
    return np.clip(img.astype(np.float32) * 0.35 + rng.normal(0, 3, img.shape), 0, 255).astype(np.uint8)


def night_ir(img):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32) * 0.55 + rng.normal(0, 5, img.shape[:2])
    return cv2.cvtColor(np.clip(g, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)


def fog(img):
    return (img.astype(np.float32) * 0.4 + 200 * 0.6).astype(np.uint8)


VARIANTS = {"original": lambda x: x, "dusk": dusk, "ir_night": night_ir, "fog": fog}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--model", default="yoloe-11s-seg.pt")
    ap.add_argument("--every", type=int, default=25)
    ap.add_argument("--variants", default="original,dusk,ir_night,fog")
    a = ap.parse_args()
    watch = _default_watch()
    old_watch = [dataclasses.replace(w, min_conf=None) for w in watch]
    setups = {
        "one-stage, hog words only (old)": (DetectorConfig(model=a.model, recall_words=[], species_check=False), False),
        "two-stage, no enhance": (DetectorConfig(model=a.model, species_every_s=0, species_max_checks=10**9), False),
        "two-stage + enhance (new)": (DetectorConfig(model=a.model, species_every_s=0, species_max_checks=10**9), True),
    }
    # The old setup also had no per-class min_conf (all at detector.min_conf 0.3).
    dets = {k: Detector(c, old_watch if "old" in k else watch, None) for k, (c, _) in setups.items()}
    for vid in a.videos:
        cap = cv2.VideoCapture(vid)
        frames, i = [], 0
        while True:
            ok, f = cap.read()
            if not ok:
                break
            if i % a.every == 0:
                frames.append(f)
            i += 1
        for vname in a.variants.split(","):
            fn = VARIANTS[vname]
            for name, (cfg, use_enh) in setups.items():
                d = dets[name]
                d.model.predictor = None
                if d.species:
                    d.species._last.clear()
                boxes = with_hog = 0
                t0 = time.time()
                for f in frames:
                    x = fn(f)
                    if use_enh:
                        x, _ = enhance(x)
                    hogs = [r for r in d.detect(x) if r.label == "wild boar"]
                    boxes += len(hogs)
                    with_hog += bool(hogs)
                ms = (time.time() - t0) / max(1, len(frames)) * 1000
                print(f"{Path(vid).name:20s} {vname:9s} {name:34s} hog boxes {boxes:4d}  "
                      f"frames with hog {with_hog:3d}/{len(frames)}  {ms:5.0f} ms/frame", flush=True)


if __name__ == "__main__":
    main()
