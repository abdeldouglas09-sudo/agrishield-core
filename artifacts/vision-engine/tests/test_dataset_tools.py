"""Dataset pipeline (tools/prepare_hog_dataset.py), training helpers
(tools/train_hog_detector.py), labelled benchmark (tools/bench_detection.py)
and the status the dashboard reads (agrishield/model_status.py).

Everything runs on small synthetic fixtures: no network, no model, no GPU.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from agrishield import model_status

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))
prep = __import__("prepare_hog_dataset")
train = __import__("train_hog_detector")


def _bench():
    spec = importlib.util.spec_from_file_location("bench_detection", TOOLS / "bench_detection.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_fixture(tmp: Path) -> tuple[Path, Path, Path]:
    """6 images at 3 camera sites: species boxes for some, image-level + MegaDetector for the hogs."""
    imgs = tmp / "src"
    for site in ("a", "b", "c"):
        (imgs / site).mkdir(parents=True)
    images, anns = [], []
    rng = np.random.default_rng(0)
    k = 0
    for site in ("a", "b", "c"):
        for j in range(2):
            name = f"{site}/img{j}.jpg"
            cv2.imwrite(str(imgs / name), rng.integers(0, 255, (120, 160, 3), dtype=np.uint8))
            images.append({"id": f"{site}{j}", "file_name": name, "location": site, "width": 160, "height": 120})
            k += 1
    cats = [{"id": 1, "name": "Sus scrofa"}, {"id": 2, "name": "bos taurus"}, {"id": 3, "name": "White_Tailed_Deer"},
            {"id": 4, "name": "empty"}, {"id": 5, "name": "Canis familiaris"}]
    anns += [{"id": "1", "image_id": "a0", "category_id": 1},                                  # hog, image-level
             {"id": "2", "image_id": "a1", "category_id": 1},
             {"id": "3", "image_id": "b0", "category_id": 2, "bbox": [16, 12, 32, 24]},        # cattle box
             {"id": "4", "image_id": "b1", "category_id": 3, "bbox": [80, 60, 40, 30]},        # deer box
             {"id": "5", "image_id": "c0", "category_id": 4},                                   # empty
             {"id": "6", "image_id": "c1", "category_id": 1},                                  # hog + dog: multi
             {"id": "7", "image_id": "c1", "category_id": 5}]
    cct = tmp / "meta.json"
    cct.write_text(json.dumps({"images": images, "annotations": anns, "categories": cats, "info": {}}))
    md = tmp / "md.json"
    md.write_text(json.dumps({"detection_categories": {"1": "animal", "2": "person"}, "images": [
        {"file": "a/img0.jpg", "detections": [{"category": "1", "conf": 0.9, "bbox": [0.1, 0.1, 0.2, 0.2]},
                                               {"category": "1", "conf": 0.2, "bbox": [0.5, 0.5, 0.1, 0.1]}]},
        {"file": "a/img1.jpg", "detections": [{"category": "1", "conf": 0.8, "bbox": [0.4, 0.4, 0.3, 0.2]},
                                               {"category": "2", "conf": 0.7, "bbox": [0.0, 0.0, 0.1, 0.4]}]},
        {"file": "c/img1.jpg", "detections": [{"category": "1", "conf": 0.9, "bbox": [0.1, 0.1, 0.2, 0.2]}]},
    ]}))
    return cct, md, imgs


def test_class_mapping():
    assert prep.class_of("Sus scrofa") == prep.class_of("wild_pig") == "feral_hog"
    assert prep.class_of("Bos Taurus") == prep.class_of("horse") == "cattle_livestock"
    assert prep.class_of("coyote") == prep.class_of("Canis familiaris") == "dog_predator"
    assert prep.class_of("White_Tailed_Deer") == "deer_wildlife" and prep.class_of("Human") == "human"
    assert prep.class_of("Eastern Chipmunk") is None
    assert prep.CLASSES == model_status.HOG_CLASSES


def test_big_file_parser_matches_json(tmp_path):
    cct, _, _ = make_fixture(tmp_path)
    raw = cct.read_bytes()
    assert prep.parse_cct(raw, big_bytes=1) == prep.parse_cct(raw)


def test_samples_use_species_boxes_and_megadetector(tmp_path):
    cct, md, _ = make_fixture(tmp_path)
    from collections import Counter
    skipped, labelled = Counter(), Counter()
    meta = prep.parse_cct(cct.read_bytes())
    without = prep.samples_from_cct(meta, "t", None, 0.5, skipped, labelled)
    assert {s.file for s in without} == {"b/img0.jpg", "b/img1.jpg"}
    assert skipped["no_boxes_needs_md_results"] == 3 and skipped["unmapped_class"] == 1
    assert labelled["feral_hog"] == 3
    cattle = next(s for s in without if s.file == "b/img0.jpg").boxes[0]
    assert cattle[0] == 2 and cattle[1:] == pytest.approx((0.2, 0.2, 0.2, 0.2))
    skipped = Counter()
    withmd = prep.samples_from_cct(meta, "t", prep.parse_md(md.read_bytes()), 0.5, skipped)
    hogs = {s.file: s for s in withmd if "feral_hog" in s.classes}
    assert set(hogs) == {"a/img0.jpg", "a/img1.jpg"}
    assert len(hogs["a/img0.jpg"].boxes) == 1                                   # low-confidence box dropped
    assert hogs["a/img0.jpg"].boxes[0][1:] == pytest.approx((0.2, 0.2, 0.2, 0.2))
    assert "human" in hogs["a/img1.jpg"].classes                                 # MD person box
    assert skipped["multi_species_image"] == 1


def test_end_to_end_local_build_splits_by_site(tmp_path):
    cct, md, imgs = make_fixture(tmp_path)
    out = tmp_path / "ds"
    rc = prep.main(["--cct", str(cct), "--images", str(imgs), "--md-results", str(md), "--out", str(out),
                    "--max-per-class", "10", "--val", "0.5", "--seed", "3", "--max-side", "64", "--workers", "2"])
    assert rc == 0
    man = json.loads((out / "MANIFEST.json").read_text())
    assert man["downloaded"] == 4 and man["failed"] == 0 and not man["dry_run"]
    assert man["class_counts"]["feral_hog"] == 2 and man["class_counts"]["cattle_livestock"] == 1
    assert "data.yaml" in {p.name for p in out.iterdir()}
    assert "0: feral_hog" in (out / "data.yaml").read_text()
    # Images were downscaled, labels sit next to them.
    for p in (out / "images").rglob("*.jpg"):
        assert max(cv2.imread(str(p)).shape[:2]) <= 64
        assert (out / "labels" / p.parent.name / (p.stem + ".txt")).exists()
    # One camera site never lands in both splits.
    sites = {}
    for p in (out / "images").rglob("*.jpg"):
        site = p.stem.split("__", 1)[1].split("_", 1)[0]
        sites.setdefault(site, set()).add(p.parent.name)
    assert all(len(v) == 1 for v in sites.values())


def test_dry_run_plans_without_claiming_a_dataset(tmp_path):
    cct, _, imgs = make_fixture(tmp_path)
    out = tmp_path / "plan"
    assert prep.main(["--cct", str(cct), "--images", str(imgs), "--out", str(out), "--dry-run"]) == 0
    plan = json.loads((out / "PLAN.json").read_text())
    assert not (out / "MANIFEST.json").exists() and not (out / "images").exists()
    assert any("MegaDetector" in n for n in plan["notes"])
    assert plan["labelled_images_by_class"]["feral_hog"] == 3


def test_yolo_source_remaps_names_and_piglet_heuristic(tmp_path):
    root = tmp_path / "rf"
    (root / "train" / "images").mkdir(parents=True)
    (root / "train" / "labels").mkdir(parents=True)
    (root / "data.yaml").write_text("names: ['pig', 'cow', 'tree']\n")
    cv2.imwrite(str(root / "train" / "images" / "x.jpg"), np.zeros((50, 50, 3), np.uint8))
    (root / "train" / "labels" / "x.txt").write_text(
        "0 0.5 0.5 0.4 0.4\n0 0.2 0.2 0.1 0.1\n0 0.8 0.8 0.12 0.1\n1 0.3 0.7 0.2 0.2\n2 0.1 0.1 0.1 0.1\n")
    from collections import Counter
    sk = Counter()
    s = prep.samples_from_yolo(root, sk)
    assert len(s) == 1 and sk["yolo_unmapped_box"] == 1
    assert [b[0] for b in s[0].boxes] == [0, 0, 0, 2]
    assert prep.mark_piglets(s, 0.35) == 2
    assert [b[0] for b in s[0].boxes] == [0, 1, 1, 2]


# ── Training helpers ──────────────────────────────────────────────────────────

def test_augmentations_keep_shape_and_type():
    img = np.random.default_rng(1).integers(0, 255, (96, 128, 3), dtype=np.uint8)
    rng = random.Random(0)
    for kind in train.AUGS:
        out, labels = train.augment_image(img, [[0, 0.5, 0.5, 0.2, 0.2]], kind, rng)
        assert out.shape == img.shape and out.dtype == np.uint8
        assert len(labels) <= 1
    g = train.ir_gray(img, rng)
    assert np.array_equal(g[..., 0], g[..., 1])                     # grey like an IR camera
    assert train.low_light(img, rng).mean() < img.mean()


def test_brush_drops_hidden_boxes():
    img = np.full((100, 100, 3), 200, np.uint8)
    rng = random.Random(5)
    tiny_everywhere = [[0, x / 10 + 0.05, y / 10 + 0.05, 0.02, 0.02] for x in range(10) for y in range(10)]
    out, kept = train.brush(img, rng, tiny_everywhere)
    assert 0 < len(kept) < len(tiny_everywhere)
    assert (out != img).any()


def test_augment_split_and_dry_run_status(tmp_path):
    root = tmp_path / "ds"
    (root / "images" / "train").mkdir(parents=True)
    (root / "labels" / "train").mkdir(parents=True)
    for i in range(3):
        cv2.imwrite(str(root / "images" / "train" / f"i{i}.jpg"), np.full((40, 40, 3), 90, np.uint8))
        (root / "labels" / "train" / f"i{i}.txt").write_text("0 0.5 0.5 0.3 0.3\n")
    counts = train.augment_split(root, 2, ("low_light", "ir_gray"), 0)
    assert sum(counts.values()) == 6
    assert len(list((root / "images" / "train").glob("*__aug_*.jpg"))) == 6
    (root / "data.yaml").write_text("names: {0: feral_hog}\n")
    rc = train.main(["--data", str(root / "data.yaml"), "--runs", str(tmp_path / "runs"), "--name", "r1", "--dry-run"])
    assert rc == 0
    st = json.loads((tmp_path / "runs" / "r1" / "TRAINING_STATUS.json").read_text())
    assert st["state"] == "planned" and "nothing trained" in st["note"]


@pytest.mark.skipif(importlib.util.find_spec("ultralytics") is not None, reason="ultralytics installed")
def test_training_without_ultralytics_fails_honestly(tmp_path):
    (tmp_path / "data.yaml").write_text("names: {0: feral_hog}\n")
    rc = train.main(["--data", str(tmp_path / "data.yaml"), "--runs", str(tmp_path / "runs"), "--name", "r"])
    assert rc == 3
    st = json.loads((tmp_path / "runs" / "r" / "TRAINING_STATUS.json").read_text())
    assert st["state"] == "failed" and "ultralytics" in st["error"]


# ── Benchmark and dashboard status ────────────────────────────────────────────

def test_benchmark_counts_false_alarms_and_livestock_called_hog():
    truth = {"1": [(0, 0.5, 0.5, 0.2, 0.2)], "2": [(2, 0.3, 0.3, 0.2, 0.2)], "3": []}
    preds = {"1": [(0, 0.5, 0.5, 0.2, 0.2, 0.9)], "2": [(0, 0.3, 0.3, 0.2, 0.2, 0.8)], "3": []}
    r = model_status.benchmark(truth, preds)
    assert r["hog"]["tp"] == 1 and r["hog"]["fp"] == 1 and r["hog"]["precision"] == 0.5
    assert r["livestock_as_hog"] == 1
    assert r["false_alarm_rate"] == 0.5 and r["negative_images"] == 2
    assert r["per_class"]["cattle_livestock"]["fn"] == 1


def test_labelled_bench_per_condition_and_dashboard_status(tmp_path):
    cct, md, imgs = make_fixture(tmp_path)
    ds = tmp_path / "data" / "datasets" / "hogs"
    prep.main(["--cct", str(cct), "--images", str(imgs), "--md-results", str(md), "--out", str(ds), "--val", "0.99",
               "--max-side", "0", "--workers", "1"])
    bench = _bench()
    labels = {}
    for p in (ds / "labels" / "val").glob("*.txt"):
        labels[p.stem] = [tuple([int(r.split()[0])] + list(map(float, r.split()[1:]))) for r in p.read_text().splitlines()]
    calls = []

    def oracle(img):          # a perfect detector, to check the plumbing (not a real model score)
        calls.append(img.shape)
        stem = sorted(labels)[(len(calls) - 1) % len(labels)]
        return [(*b, 0.9) for b in labels[stem]]

    rep = bench.run_labelled(ds, oracle, variants=("original", "ir_night"))
    assert set(rep["conditions"]) == {"original", "ir_night"} and rep["images"] == len(labels)
    model_status.write_report(tmp_path / "data" / "ai" / "bench" / "latest.json", {**rep, "model": "oracle"})
    run = tmp_path / "data" / "training" / "r1"
    train.write_status(run, state="completed", metrics={"map50": 0.5})
    st = model_status.load_status(tmp_path / "data", "yoloe-11s-seg.pt")
    assert st["missing"] == [] and st["live_model"] == "yoloe-11s-seg.pt"
    assert st["dataset"]["downloaded"] >= 1 and st["training"]["state"] == "completed"
    assert st["bench"]["model"] == "oracle"
