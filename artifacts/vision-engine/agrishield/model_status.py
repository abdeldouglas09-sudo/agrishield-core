"""Model, dataset, training and benchmark status for the dashboard.

Three files written by the tools (never by guesswork) are read here:

    <dataset>/MANIFEST.json               tools/prepare_hog_dataset.py  (what was actually downloaded)
    <run>/TRAINING_STATUS.json            tools/train_hog_detector.py   (planned / running / completed / failed)
    <data_dir>/ai/bench/latest.json       tools/bench_detection.py --labelled  (precision, recall, false positives)

`load_status` finds the newest of each under <data_dir> and returns one dict
for GET /api/drone/model. A missing file is reported as missing: the
dashboard then says "not run yet" instead of inventing numbers.

The benchmark maths (`benchmark`) is here so it is unit-tested once and used
by every tool.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

# Dataset classes (tools/prepare_hog_dataset.py). Index = YOLO class id.
HOG_CLASSES = ["feral_hog", "piglet_sounder", "cattle_livestock", "dog_predator", "deer_wildlife", "human"]
HOG_IDS = {0, 1}


def _iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx1, by1, bx2, by2 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    iw, ih = max(0.0, min(ax2, bx2) - max(ax1, bx1)), max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def benchmark(truth: dict[str, list], preds: dict[str, list], classes: list[str] = HOG_CLASSES,
              iou: float = 0.4, hog_ids: set[int] = HOG_IDS) -> dict:
    """Per-class precision / recall plus the numbers a farmer cares about.

    truth / preds: image -> [(cls, cx, cy, w, h[, conf])] (normalised YOLO boxes).
    Returns per_class, hog (classes 0+1 merged), false_alarm_rate (share of
    images with no hog in the truth where the model still reported a hog),
    and livestock_as_hog (cattle / dog / deer / human boxes the model called a hog).
    """
    per = {}
    for ci, name in enumerate(classes):
        tp = fp = fn = 0
        for img, t in truth.items():
            gt = [b[1:5] for b in t if b[0] == ci]
            pr = [b[1:5] for b in preds.get(img, []) if b[0] == ci]
            used: set[int] = set()
            for p in pr:
                j = max(range(len(gt)), key=lambda k: _iou(p, gt[k]), default=None)
                if j is not None and j not in used and _iou(p, gt[j]) >= iou:
                    used.add(j)
                    tp += 1
                else:
                    fp += 1
            fn += len(gt) - len(used)
        per[name] = {"tp": tp, "fp": fp, "fn": fn,
                     "precision": round(tp / (tp + fp), 4) if tp + fp else None,
                     "recall": round(tp / (tp + fn), 4) if tp + fn else None}
    # Hog as one class (piglets count as hogs for the drone's decision).
    tp = fp = fn = 0
    neg_imgs = neg_alarm = 0
    confused = 0
    for img, t in truth.items():
        gt = [b[1:5] for b in t if b[0] in hog_ids]
        others = [b[1:5] for b in t if b[0] not in hog_ids]
        pr = [b[1:5] for b in preds.get(img, []) if b[0] in hog_ids]
        used: set[int] = set()
        for p in pr:
            j = max(range(len(gt)), key=lambda k: _iou(p, gt[k]), default=None)
            if j is not None and j not in used and _iou(p, gt[j]) >= iou:
                used.add(j)
                tp += 1
            else:
                fp += 1
                if any(_iou(p, o) >= iou for o in others):
                    confused += 1
        fn += len(gt) - len(used)
        if not gt:
            neg_imgs += 1
            neg_alarm += bool(pr)
    hog = {"tp": tp, "fp": fp, "fn": fn,
           "precision": round(tp / (tp + fp), 4) if tp + fp else None,
           "recall": round(tp / (tp + fn), 4) if tp + fn else None}
    return {
        "images": len(truth),
        "iou": iou,
        "per_class": per,
        "hog": hog,
        "false_alarm_rate": round(neg_alarm / neg_imgs, 4) if neg_imgs else None,
        "negative_images": neg_imgs,
        "livestock_as_hog": confused,
    }


def write_report(path: str | Path, report: dict) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    report = {"written_at": time.time(), **report}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p


def _read(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _newest(root: Path, pattern: str, limit: int = 2000) -> Path | None:
    if not root.exists():
        return None
    best = None
    for i, p in enumerate(root.rglob(pattern)):
        if i >= limit:
            break
        if best is None or p.stat().st_mtime > best.stat().st_mtime:
            best = p
    return best


def load_status(data_dir: str | Path, live_model: str = "") -> dict:
    root = Path(data_dir)
    manifest_p = _newest(root / "datasets", "MANIFEST.json")
    train_p = _newest(root / "training", "TRAINING_STATUS.json")
    bench_p = root / "ai" / "bench" / "latest.json"
    manifest = _read(manifest_p) if manifest_p else None
    training = _read(train_p) if train_p else None
    bench = _read(bench_p) if bench_p.exists() else None
    farm_ds = root / "dataset" / "raw"
    farm_images = sum(1 for _ in farm_ds.rglob("*.jpg")) if farm_ds.exists() else 0
    return {
        "live_model": live_model,
        "classes": HOG_CLASSES,
        "dataset": None if manifest is None else {"path": str(manifest_p.parent), **{
            k: manifest.get(k) for k in ("created", "sources", "class_counts", "images", "splits", "skipped",
                                        "downloaded", "failed", "notes", "dry_run")}},
        "farm_dataset_images": farm_images,
        "training": None if training is None else {"path": str(train_p.parent), **training},
        "bench": bench,
        "missing": [name for name, v in (("dataset", manifest), ("training", training), ("bench", bench)) if v is None],
    }
