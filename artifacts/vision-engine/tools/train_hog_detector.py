"""Train the hog detector (YOLOv8n / YOLOv8s) with night / thermal / brush
augmentation, then export ONNX and NCNN for a Raspberry Pi 5.

Run this on the laptop with a GPU (or a cloud GPU), not on the Pi and not in
a CPU-only container: YOLOv8s for 100 epochs on a few thousand images takes
hours on a GPU and days on a CPU.

    pip install ultralytics            # brings torch; use the CUDA build of torch on a GPU laptop
    python tools/train_hog_detector.py --data data/datasets/hogs/data.yaml --model yolov8n.pt --epochs 100
    python tools/train_hog_detector.py --data ... --model yolov8s.pt --device 0 --export onnx,ncnn --imgsz 640

Steps:
  1. Offline augmentation of the TRAIN split (val is never touched): for each
     image, `--aug-copies` new images with one hard condition each:
        low_light   dusk / no-moon frames: gamma, gain down, sensor noise
        ir_gray     IR night camera: grey, flattened contrast, IR bloom
        thermal     thermal-like: grey, inverted-ish, blurred heat blobs
        motion_blur drone moving / animal trotting
        brush       mesquite / oak brush in front of the animal (occluders;
                    a box hidden more than 60 % is dropped from the labels)
     Labels are copied (geometry is unchanged except for occlusion drops).
  2. ultralytics training with colour/flip/mosaic augmentation on top.
  3. Export: ONNX (opset 12) and NCNN (Ultralytics' recommended format for
     Raspberry Pi; docs.ultralytics.com/guides/raspberry-pi).
  4. TRAINING_STATUS.json in the run folder: planned -> running ->
     completed / failed, with metrics and export paths. The dashboard reads it
     (GET /api/drone/model). A dry run writes "planned" and trains nothing.

Benchmark the result on labelled frames with tools/bench_detection.py --labelled.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import shutil
import sys
import time
from pathlib import Path

import cv2
import numpy as np

AUGS = ("low_light", "ir_gray", "thermal", "motion_blur", "brush")


# ── Augmentations (uint8 BGR in, uint8 BGR out) ───────────────────────────────


def low_light(img: np.ndarray, rng: random.Random) -> np.ndarray:
    gamma = rng.uniform(1.6, 2.6)
    gain = rng.uniform(0.25, 0.5)
    lut = np.clip(((np.arange(256) / 255.0) ** gamma) * 255.0 * gain * 1.8, 0, 255).astype(np.uint8)
    out = cv2.LUT(img, lut)
    noise = np.random.default_rng(rng.randrange(1 << 30)).normal(0, rng.uniform(3, 8), img.shape[:2])
    return np.clip(out.astype(np.int16) + noise[..., None].astype(np.int16), 0, 255).astype(np.uint8)


def ir_gray(img: np.ndarray, rng: random.Random) -> np.ndarray:
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=rng.uniform(1.0, 2.5), tileGridSize=(8, 8))
    g = clahe.apply(cv2.convertScaleAbs(g, alpha=rng.uniform(0.6, 0.9), beta=rng.uniform(5, 25)))
    h, w = g.shape
    yy, xx = np.mgrid[0:h, 0:w]
    cx, cy = w / 2 + rng.uniform(-0.1, 0.1) * w, h / 2 + rng.uniform(-0.1, 0.1) * h
    vignette = 1.0 - 0.45 * (((xx - cx) / w) ** 2 + ((yy - cy) / h) ** 2) * 2.0   # IR illuminator hot-spot
    g = np.clip(g * vignette, 0, 255).astype(np.uint8)
    return cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)


def thermal(img: np.ndarray, rng: random.Random) -> np.ndarray:
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    g = cv2.GaussianBlur(g, (0, 0), rng.uniform(1.5, 3.0))
    if rng.random() < 0.5:
        g = 255 - g   # black-hot / white-hot palettes
    g = cv2.normalize(g, None, 0, 255, cv2.NORM_MINMAX)
    return cv2.cvtColor(g.astype(np.uint8), cv2.COLOR_GRAY2BGR)


def motion_blur(img: np.ndarray, rng: random.Random) -> np.ndarray:
    k = rng.choice([7, 9, 11, 15])
    kernel = np.zeros((k, k), np.float32)
    kernel[k // 2, :] = 1.0 / k
    rot = cv2.getRotationMatrix2D((k / 2 - 0.5, k / 2 - 0.5), rng.uniform(0, 180), 1.0)
    kernel = cv2.warpAffine(kernel, rot, (k, k))
    kernel /= max(kernel.sum(), 1e-6)
    return cv2.filter2D(img, -1, kernel)


def brush(img: np.ndarray, rng: random.Random, labels: list[list[float]]) -> tuple[np.ndarray, list[list[float]]]:
    """Draw branch-like occluders; drop boxes hidden more than 60 %."""
    h, w = img.shape[:2]
    out = img.copy()
    mask = np.zeros((h, w), np.uint8)
    for _ in range(rng.randint(4, 10)):
        x0, y0 = rng.uniform(0, w), rng.uniform(h * 0.3, h)
        pts = [(x0, y0)]
        for _ in range(rng.randint(3, 6)):
            x0 += rng.uniform(-0.15, 0.15) * w
            y0 -= rng.uniform(0.02, 0.15) * h
            pts.append((x0, y0))
        thick = rng.randint(max(2, w // 200), max(3, w // 60))
        color = tuple(int(c) for c in (rng.uniform(10, 50), rng.uniform(25, 70), rng.uniform(20, 55)))
        arr = np.array(pts, np.int32).reshape(-1, 1, 2)
        cv2.polylines(out, [arr], False, color, thick, cv2.LINE_AA)
        cv2.polylines(mask, [arr], False, 255, thick, cv2.LINE_AA)
    kept = []
    for lab in labels:
        c, cx, cy, bw, bh = lab
        x1, y1 = int(max(0, (cx - bw / 2) * w)), int(max(0, (cy - bh / 2) * h))
        x2, y2 = int(min(w, (cx + bw / 2) * w)), int(min(h, (cy + bh / 2) * h))
        area = max((x2 - x1) * (y2 - y1), 1)
        hidden = float((mask[y1:y2, x1:x2] > 0).sum()) / area
        if hidden <= 0.6:
            kept.append(lab)
    return out, kept


def augment_image(img: np.ndarray, labels: list[list[float]], kind: str, rng: random.Random
                  ) -> tuple[np.ndarray, list[list[float]]]:
    if kind == "brush":
        return brush(img, rng, labels)
    fn = {"low_light": low_light, "ir_gray": ir_gray, "thermal": thermal, "motion_blur": motion_blur}[kind]
    return fn(img, rng), labels


def _read_labels(p: Path) -> list[list[float]]:
    if not p.exists():
        return []
    return [list(map(float, line.split())) for line in p.read_text(encoding="utf-8").split("\n") if len(line.split()) == 5]


def augment_split(root: Path, copies: int, kinds: tuple[str, ...], seed: int) -> dict:
    """Write augmented copies of images/train into the same split. Returns counts per kind."""
    rng = random.Random(seed)
    img_dir, lab_dir = root / "images" / "train", root / "labels" / "train"
    counts = {k: 0 for k in kinds}
    originals = [p for p in sorted(img_dir.glob("*.jpg")) if "__aug_" not in p.name]
    for p in originals:
        img = cv2.imread(str(p))
        if img is None:
            continue
        labels = _read_labels(lab_dir / (p.stem + ".txt"))
        for i in range(copies):
            kind = rng.choice(kinds)
            out, kept = augment_image(img, labels, kind, rng)
            stem = f"{p.stem}__aug_{kind}_{i}"
            cv2.imwrite(str(img_dir / f"{stem}.jpg"), out, [cv2.IMWRITE_JPEG_QUALITY, 90])
            (lab_dir / f"{stem}.txt").write_text(
                "".join(f"{int(l[0])} {l[1]:.6f} {l[2]:.6f} {l[3]:.6f} {l[4]:.6f}\n" for l in kept), encoding="utf-8")
            counts[kind] += 1
    return counts


# ── Status file ───────────────────────────────────────────────────────────────


def write_status(run_dir: Path, **fields) -> dict:
    run_dir.mkdir(parents=True, exist_ok=True)
    p = run_dir / "TRAINING_STATUS.json"
    cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    cur.update(fields, updated=time.time())
    p.write_text(json.dumps(cur, indent=2, default=str), encoding="utf-8")
    return cur


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="data.yaml from prepare_hog_dataset.py (or agrishield.dataset export)")
    ap.add_argument("--model", default="yolov8n.pt", choices=["yolov8n.pt", "yolov8s.pt", "yolo11n.pt", "yolo11s.pt"])
    ap.add_argument("--epochs", type=int, default=100)
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--device", default=None, help="0 for the first GPU, cpu to force CPU")
    ap.add_argument("--aug-copies", type=int, default=1, help="augmented copies per train image (0 = none)")
    ap.add_argument("--aug", default=",".join(AUGS))
    ap.add_argument("--export", default="onnx,ncnn", help="comma list: onnx, ncnn ('' = none)")
    ap.add_argument("--export-imgsz", type=int, default=416, help="smaller input for the Pi 5")
    ap.add_argument("--runs", default="data/training", help="run folders go here (the dashboard reads them)")
    ap.add_argument("--name", default="")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true", help="augment nothing, train nothing: write the plan only")
    a = ap.parse_args(argv)

    data = Path(a.data).expanduser().resolve()
    if not data.exists():
        print(f"no such data.yaml: {data}", file=sys.stderr)
        return 2
    root = data.parent
    name = a.name or f"{Path(a.model).stem}-{time.strftime('%Y%m%d-%H%M%S')}"
    run_dir = Path(a.runs) / name
    kinds = tuple(k for k in a.aug.split(",") if k)
    bad = [k for k in kinds if k not in AUGS]
    if bad:
        print(f"unknown augmentation(s): {bad}; choose from {AUGS}", file=sys.stderr)
        return 2
    exports = [e for e in a.export.split(",") if e]
    plan = dict(state="planned", model=a.model, data=str(data), epochs=a.epochs, imgsz=a.imgsz, batch=a.batch,
                device=a.device, augment=dict(copies=a.aug_copies, kinds=list(kinds)), exports_planned=exports,
                host=platform.node(), python=platform.python_version())
    if a.dry_run:
        st = write_status(run_dir, **plan, note="dry run: nothing trained")
        print(json.dumps(st, indent=2, default=str))
        return 0
    try:
        from ultralytics import YOLO
    except ImportError:
        write_status(run_dir, **{**plan, "state": "failed"}, error="ultralytics not installed (pip install ultralytics)")
        print("ultralytics is not installed: pip install ultralytics (on the GPU laptop)", file=sys.stderr)
        return 3
    write_status(run_dir, **{**plan, "state": "running"}, started=time.time())
    try:
        aug_counts = augment_split(root, a.aug_copies, kinds, a.seed) if a.aug_copies > 0 else {}
        write_status(run_dir, augmented=aug_counts)
        model = YOLO(a.model)
        model.train(data=str(data), epochs=a.epochs, imgsz=a.imgsz, batch=a.batch, device=a.device,
                    project=str(run_dir.resolve()), name="train", exist_ok=True, seed=a.seed,
                    hsv_h=0.015, hsv_s=0.7, hsv_v=0.5, degrees=3.0, translate=0.1, scale=0.5, fliplr=0.5,
                    mosaic=1.0, mixup=0.1, close_mosaic=10)
        best = run_dir / "train" / "weights" / "best.pt"
        metrics = YOLO(str(best)).val(data=str(data), imgsz=a.imgsz, device=a.device, split="val")
        res = {"map50": float(metrics.box.map50), "map50_95": float(metrics.box.map),
               "precision": float(metrics.box.mp), "recall": float(metrics.box.mr)}
        exported = {}
        for fmt in exports:
            kw = {"opset": 12, "simplify": True} if fmt == "onnx" else {}
            exported[fmt] = str(YOLO(str(best)).export(format=fmt, imgsz=a.export_imgsz, **kw))
        write_status(run_dir, state="completed", finished=time.time(), weights=str(best), metrics=res,
                     exports=exported)
        if exported.get("ncnn"):
            print(f"copy {exported['ncnn']} to the Pi and set detector.model to it")
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        write_status(run_dir, state="failed", finished=time.time(), error=repr(exc))
        raise


if __name__ == "__main__":
    sys.exit(main())
