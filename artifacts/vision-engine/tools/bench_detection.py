"""Measure hog detection on videos, with and without the two-stage species
check and the night/fog enhancement. Also runs each video through synthetic
dusk, IR-night and fog versions so the hard conditions can be compared.

    python tools/bench_detection.py samples/*.mp4 --model yoloe-11s-seg.pt --every 25

Prints, per video and variant, the number of hog boxes and frames with at
least one hog. With no ground-truth labels this measures *how much* is found,
not precision.

With labelled data (a dataset from tools/prepare_hog_dataset.py, or the farm
dataset exported by `python -m agrishield.dataset export`) it measures
precision, recall, the false-alarm rate on hog-free images and how often
livestock / dogs / deer / people are called a hog, per condition
(original, dusk, IR night, fog), and writes the report the dashboard shows
(GET /api/drone/model, "Model & dataset" panel):

    python tools/bench_detection.py --labelled data/datasets/hogs --model data/training/<run>/train/weights/best.pt
    python tools/bench_detection.py --labelled data/datasets/hogs --model yoloe-11s-seg.pt     # the stock model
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
sys.path.insert(0, str(Path(__file__).resolve().parent))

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


def _load_yolo_split(root: Path, split: str) -> tuple[list[Path], dict[str, list]]:
    imgs = sorted((root / "images" / split).glob("*.jpg"))
    truth = {}
    for p in imgs:
        lab = root / "labels" / split / (p.stem + ".txt")
        rows = []
        if lab.exists():
            for line in lab.read_text(encoding="utf-8").split("\n"):
                parts = line.split()
                if len(parts) == 5:
                    rows.append((int(parts[0]), *map(float, parts[1:])))
        truth[p.name] = rows
    return imgs, truth


def run_labelled(root: Path, predict, *, split: str = "val", variants=("original", "dusk", "ir_night", "fog"),
                 limit: int = 0) -> dict:
    """predict(img_bgr) -> [(cls, cx, cy, w, h, conf)] in dataset class ids. Returns the report."""
    from agrishield.model_status import benchmark

    imgs, truth = _load_yolo_split(root, split)
    if limit:
        imgs = imgs[:limit]
        truth = {p.name: truth[p.name] for p in imgs}
    out = {"dataset": str(root), "split": split, "conditions": {}}
    for v in variants:
        preds, t0 = {}, time.time()
        for p in imgs:
            img = cv2.imread(str(p))
            if img is None:
                continue
            preds[p.name] = predict(VARIANTS[v](img))
        rep = benchmark(truth, preds)
        rep["ms_per_image"] = round((time.time() - t0) / max(1, len(imgs)) * 1000, 1)
        out["conditions"][v] = rep
    first = out["conditions"].get("original") or next(iter(out["conditions"].values()), {})
    out.update({k: first.get(k) for k in ("images", "hog", "false_alarm_rate", "livestock_as_hog", "per_class")})
    return out


def ultralytics_predictor(model_path: str, conf: float = 0.25):
    """A fixed-class model (best.pt / .onnx / _ncnn_model): its class names are
    mapped onto the dataset classes by name."""
    from prepare_hog_dataset import CLASSES, class_of
    from ultralytics import YOLO

    m = YOLO(model_path)
    names = m.names if isinstance(m.names, dict) else dict(enumerate(m.names))
    remap = {i: (CLASSES.index(c) if (c := class_of(str(n)) or (str(n) if str(n) in CLASSES else None)) else None)
             for i, n in names.items()}

    def predict(img):
        r = m.predict(img, conf=conf, verbose=False)[0]
        out = []
        for b in r.boxes:
            ci = remap.get(int(b.cls))
            if ci is None:
                continue
            cx, cy, w, h = b.xywhn[0].tolist()
            out.append((ci, cx, cy, w, h, float(b.conf)))
        return out
    return predict


def engine_predictor(model_path: str):
    """The live engine pipeline (YOLOE open vocabulary + species check + enhancement)."""
    from prepare_hog_dataset import CLASSES, class_of

    det = Detector(DetectorConfig(model=model_path), _default_watch(), None)

    def predict(img):
        det.model.predictor = None   # unrelated images: no tracking between them
        x, _ = enhance(img)
        out = []
        for d in det.detect(x):      # Detection boxes are normalised 0-1 (see agrishield.dataset.evaluate)
            c = class_of(d.label)
            if c is not None:
                out.append((CLASSES.index(c), (d.x1 + d.x2) / 2, (d.y1 + d.y2) / 2, d.x2 - d.x1, d.y2 - d.y1,
                            d.confidence))
        return out
    return predict


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="*")
    ap.add_argument("--model", default="yoloe-11s-seg.pt")
    ap.add_argument("--every", type=int, default=25)
    ap.add_argument("--variants", default="original,dusk,ir_night,fog")
    ap.add_argument("--labelled", default="", help="YOLO dataset root (images/val + labels/val)")
    ap.add_argument("--split", default="val")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--report", default="data/ai/bench/latest.json", help="where the dashboard reads the report")
    a = ap.parse_args()
    if a.labelled:
        from agrishield.model_status import write_report

        predict = engine_predictor(a.model) if "yoloe" in Path(a.model).name else ultralytics_predictor(a.model, a.conf)
        rep = run_labelled(Path(a.labelled), predict, split=a.split, variants=tuple(a.variants.split(",")),
                           limit=a.limit)
        rep["model"] = a.model
        p = write_report(a.report, rep)
        write_report(p.parent / f"bench-{time.strftime('%Y%m%d-%H%M%S')}.json", rep)
        hog = rep.get("hog") or {}
        print(f"hog precision {hog.get('precision')} recall {hog.get('recall')}  false alarms on hog-free images "
              f"{rep.get('false_alarm_rate')}  livestock called hog {rep.get('livestock_as_hog')}  -> {p}")
        return
    if not a.videos:
        ap.error("give videos, or --labelled DATASET")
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
