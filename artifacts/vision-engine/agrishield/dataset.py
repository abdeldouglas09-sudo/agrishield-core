"""Farm dataset: collect frames, review labels, fine-tune, measure.

The stock open-vocabulary model was never trained on Texas feral hogs at
night on a Tapo IR camera. The way to make it reliable on *this* farm is to
train on *this* farm's footage. The engine collects that footage on its own:

    sighting         a camera confirmed something (pseudo-labels from the model)
    drone_confirmed  a drone camera confirmed what the fixed camera was unsure of
    false_alarm      a drone went to look and found nothing: a hard negative,
                     the most valuable kind of example

Frames land in `<data_dir>/dataset/raw/<tag>/<scene>/` with a YOLO label
file next to each image and a line in `manifest.jsonl`. Labels written by the
model are guesses: open them in a labelling tool (Label Studio, CVAT, Roboflow
all read YOLO txt), fix them, then:

    python -m agrishield.dataset export   data/dataset          # -> data/dataset/yolo/data.yaml
    python -m agrishield.dataset train    data/dataset --model yolo11s.pt --epochs 80
    python -m agrishield.dataset evaluate data/dataset --model runs/detect/train/weights/best.pt

`evaluate` reports recall and precision per scene (day / lowlight / night_ir /
fog), so you can see whether night detection actually got better before you
switch `detector.model` to the new weights. Train on a GPU PC or a cloud GPU;
a Raspberry Pi can run the result but not train it.

How much data: a few hundred labelled hog images per condition (day, dusk,
IR night) is a reasonable first target; include cattle, deer, dogs and empty
frames as negatives so the model learns what is *not* a hog.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import threading
import time
from pathlib import Path

import cv2
import numpy as np

# Fixed class order for every exported dataset (YOLO class index = position).
CLASSES = ["wild boar", "person", "animal", "cattle", "horse", "deer", "dog", "coyote", "car"]
_ALIASES = {"cow": "cattle", "hog": "wild boar", "boar": "wild boar", "feral pig": "wild boar",
            "wild pig": "wild boar", "goat": "animal", "sheep": "animal", "truck": "car", "fox": "coyote"}


def class_index(label: str) -> int | None:
    label = _ALIASES.get(label.lower(), label.lower())
    return CLASSES.index(label) if label in CLASSES else None


class DatasetRecorder:
    def __init__(self, root: str | Path, max_images: int = 5000, min_interval_s: float = 5.0):
        self.root = Path(root)
        self.max_images = max_images
        self.min_interval_s = min_interval_s
        self._last: dict[tuple, float] = {}
        self._count: int | None = None
        self._lock = threading.Lock()

    def _n(self) -> int:
        if self._count is None:
            m = self.root / "manifest.jsonl"
            self._count = sum(1 for _ in m.open(encoding="utf-8")) if m.exists() else 0
        return self._count

    def save(self, image: np.ndarray, dets, *, tag: str, scene: str, camera: str) -> Path | None:
        now = time.time()
        key = (camera, tag)
        with self._lock:
            if now - self._last.get(key, 0.0) < self.min_interval_s or self._n() >= self.max_images:
                return None
            self._last[key] = now
            self._count = self._n() + 1
        folder = self.root / "raw" / tag / (scene or "unknown")
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{time.strftime('%Y%m%d_%H%M%S')}_{int(now * 1000) % 1000:03d}_{camera.replace(' ', '_')}"
        img_path = folder / f"{stem}.jpg"
        if not cv2.imwrite(str(img_path), image, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            return None
        lines = []
        for d in dets:
            ci = class_index(d.label)
            if ci is None or getattr(d, "rejected", None):
                continue
            cx, cy = (d.x1 + d.x2) / 2, (d.y1 + d.y2) / 2
            lines.append(f"{ci} {cx:.6f} {cy:.6f} {d.x2 - d.x1:.6f} {d.y2 - d.y1:.6f}")
        (folder / f"{stem}.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        rec = {"image": str(img_path.relative_to(self.root)), "tag": tag, "scene": scene, "camera": camera,
               "time": now, "boxes": len(lines), "reviewed": False}
        with self._lock, (self.root / "manifest.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return img_path


# ─── Offline tools ────────────────────────────────────────────────────────────


def export(root: str | Path, val_fraction: float = 0.2, seed: int = 0) -> Path:
    """Copy raw/ into a YOLO train/val layout split by scene, write data.yaml."""
    root = Path(root)
    images = sorted((root / "raw").rglob("*.jpg"))
    if not images:
        raise SystemExit(f"no images under {root / 'raw'}")
    out = root / "yolo"
    if out.exists():
        shutil.rmtree(out)
    rng = random.Random(seed)
    by_scene: dict[str, list[Path]] = {}
    for p in images:
        by_scene.setdefault(p.parent.name, []).append(p)
    for scene, files in by_scene.items():
        rng.shuffle(files)
        n_val = max(1, int(len(files) * val_fraction)) if len(files) > 1 else 0
        for i, p in enumerate(files):
            split = "val" if i < n_val else "train"
            for sub, src in (("images", p), ("labels", p.with_suffix(".txt"))):
                dst = out / sub / split / f"{scene}__{p.name if sub == 'images' else src.name}"
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.exists():
                    shutil.copy2(src, dst)
    yaml = out / "data.yaml"
    names = "\n".join(f"  {i}: {n}" for i, n in enumerate(CLASSES))
    yaml.write_text(f"path: {out.resolve()}\ntrain: images/train\nval: images/val\nnames:\n{names}\n", encoding="utf-8")
    return yaml


def _read_labels(p: Path) -> list[tuple[int, float, float, float, float]]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").split("\n"):
        parts = line.split()
        if len(parts) == 5:
            out.append((int(parts[0]), *map(float, parts[1:])))
    return out


def _iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx1, by1, bx2, by2 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    iw, ih = max(0.0, min(ax2, bx2) - max(ax1, bx1)), max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def score(truth: dict[str, list], preds: dict[str, list], cls: int = 0, iou: float = 0.4) -> dict:
    """Recall / precision for one class. truth/preds: image -> [(cls, cx, cy, w, h)]."""
    tp = fp = fn = 0
    for img, t in truth.items():
        gt = [b[1:] for b in t if b[0] == cls]
        pr = [b[1:] for b in preds.get(img, []) if b[0] == cls]
        used = set()
        for p in pr:
            j = max(range(len(gt)), key=lambda k: _iou(p, gt[k]), default=None)
            if j is not None and j not in used and _iou(p, gt[j]) >= iou:
                used.add(j)
                tp += 1
            else:
                fp += 1
        fn += len(gt) - len(used)
    return {"tp": tp, "fp": fp, "fn": fn, "recall": tp / (tp + fn) if tp + fn else None,
            "precision": tp / (tp + fp) if tp + fp else None}


def evaluate(root: str | Path, model: str, split: str = "val") -> dict:
    """Per-scene hog recall/precision of `model` on the exported dataset,
    run through the same detector (+ species check, + enhancement) as live."""
    from .conditions import enhance
    from .config import DetectorConfig, _default_watch
    from .detector import Detector

    root = Path(root) / "yolo"
    det = Detector(DetectorConfig(model=model), _default_watch(), None)
    truth: dict[str, dict[str, list]] = {}
    preds: dict[str, dict[str, list]] = {}
    for img in sorted((root / "images" / split).glob("*.jpg")):
        scene = img.name.split("__", 1)[0]
        frame = cv2.imread(str(img))
        frame, _ = enhance(frame)
        det.model.predictor = None  # no tracking between unrelated images
        boxes = []
        for d in det.detect(frame):
            ci = class_index(d.label)
            if ci is not None:
                boxes.append((ci, (d.x1 + d.x2) / 2, (d.y1 + d.y2) / 2, d.x2 - d.x1, d.y2 - d.y1))
        truth.setdefault(scene, {})[img.name] = _read_labels(root / "labels" / split / img.with_suffix(".txt").name)
        preds.setdefault(scene, {})[img.name] = boxes
    return {scene: score(truth[scene], preds[scene]) for scene in truth}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m agrishield.dataset")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("root")
    e.add_argument("--val", type=float, default=0.2)
    t = sub.add_parser("train")
    t.add_argument("root")
    t.add_argument("--model", default="yolo11s.pt")
    t.add_argument("--epochs", type=int, default=80)
    t.add_argument("--imgsz", type=int, default=640)
    t.add_argument("--device", default=None)
    v = sub.add_parser("evaluate")
    v.add_argument("root")
    v.add_argument("--model", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "export":
        print(export(args.root, args.val))
    elif args.cmd == "train":
        from ultralytics import YOLO

        data = Path(args.root) / "yolo" / "data.yaml"
        if not data.exists():
            data = export(args.root)
        # Augmentations that mimic the hard cases: grey IR frames, haze, blur.
        YOLO(args.model).train(data=str(data), epochs=args.epochs, imgsz=args.imgsz, device=args.device,
                               hsv_s=0.9, hsv_v=0.6, degrees=5, mosaic=1.0, mixup=0.1)
    else:
        print(json.dumps(evaluate(args.root, args.model), indent=2))


if __name__ == "__main__":
    main()
