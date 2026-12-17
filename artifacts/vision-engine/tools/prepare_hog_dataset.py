"""Build a YOLO dataset for the hog detector from open camera-trap data.

Classes (YOLO id = position):
    0 feral_hog   1 piglet_sounder   2 cattle_livestock   3 dog_predator   4 deer_wildlife   5 human

Sources it understands:

  * COCO Camera Traps JSON (the LILA BC format, lila.science), local or URL,
    .json or .json.zip. Two presets on LILA's public Google Cloud bucket:

        --preset nacti   North American Camera Trap Images: 139,439 images
                         labelled "sus scrofa", 2.0 M "bos taurus", dogs, deer
                         (counted from nacti_metadata.1.14.json, 2026-12-15).
                         Labels are per IMAGE (no species boxes), so pass
                         MegaDetector results (--md-results) to get boxes.
        --preset ena24   ENA24-detection (eastern North America): species
                         boxes included; no hogs, but deer, dogs, coyotes,
                         foxes, horses and people as hard negatives.

  * MegaDetector batch-output JSON (--md-results): animal / person boxes for
    images whose species is known only per image. Run MegaDetector on the
    laptop/GPU (pip install megadetector; see UPGRADE_NOTES.md), or use the
    results LILA publishes for its datasets.
  * A YOLO-format folder (--yolo DIR with data.yaml), e.g. a Roboflow export
    or the farm's own labelled frames: class names are re-mapped by name.
  * iNaturalist: export observations to CSV yourself (image_url,
    scientific_name, id). Photos are per image, so this also needs
    --md-results. (api.inaturalist.org is not reachable from every network.)

piglet_sounder: no public dataset labels piglets. `--piglet-rel-area 0.35`
(off by default) marks hog boxes smaller than 35 % of the largest hog box in
the same image as piglets: a heuristic, recorded as such in the manifest;
relabel by hand for a real piglet class.

Output: <out>/images/{train,val}/*.jpg, <out>/labels/{train,val}/*.txt,
<out>/data.yaml and <out>/MANIFEST.json (what was actually fetched, counts,
failures, sources). `--dry-run` downloads only the metadata and writes
PLAN.json instead (nothing is claimed as a dataset).

Splits are by camera location (or by image id when there is none) so the
same camera never appears in both train and val.

    python tools/prepare_hog_dataset.py --preset ena24 --out data/datasets/hogs --max-per-class 200
    python tools/prepare_hog_dataset.py --preset nacti --md-results nacti_md.json --out data/datasets/hogs
    python tools/prepare_hog_dataset.py --yolo ~/roboflow-feral-hogs --out data/datasets/hogs
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import io
import json
import random
import re
import shutil
import sys
import time
import urllib.request
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

CLASSES = ["feral_hog", "piglet_sounder", "cattle_livestock", "dog_predator", "deer_wildlife", "human"]

_NAMES = {
    "feral_hog": ["sus scrofa", "wild pig", "wild boar", "feral hog", "feral pig", "feral swine", "pig", "hog", "boar",
                  "wild hog", "feral hog"],
    "piglet_sounder": ["piglet", "piglet sounder", "piglets"],
    "cattle_livestock": ["bos taurus", "cattle", "cow", "domestic cattle", "domestic cow", "horse", "equus ferus",
                         "equus caballus", "equus africanus", "donkey", "goat", "capra hircus", "sheep", "ovis aries",
                         "livestock", "cattle livestock", "bull", "calf"],
    "dog_predator": ["canis familiaris", "dog", "domestic dog", "canis latrans", "coyote", "canis lupus", "wolf",
                     "puma concolor", "mountain lion", "cougar", "lynx rufus", "bobcat", "red fox", "grey fox",
                     "gray fox", "vulpes vulpes", "urocyon cinereoargenteus", "dog predator"],
    "deer_wildlife": ["odocoileus virginianus", "odocoileus hemionus", "white tailed deer", "white-tailed deer",
                      "mule deer", "deer", "unidentified deer", "cervus canadensis", "cervus elaphus", "elk",
                      "alces alces", "moose", "deer wildlife"],
    "human": ["human", "person", "homo sapiens", "people", "hunter"],
}
NAME_TO_CLASS = {n: c for c, names in _NAMES.items() for n in names}

LILA = "https://storage.googleapis.com/public-datasets-lila"
PRESETS = {
    "nacti": {"metadata": f"{LILA}/nacti/nacti_metadata.1.14.json.zip", "images": f"{LILA}/nacti-unzipped/",
              "info": "https://lila.science (North American Camera Trap Images)"},
    "ena24": {"metadata": f"{LILA}/ena24/ena24_public.json", "images": f"{LILA}/ena24/images/",
              "info": "https://lila.science (ENA24-detection)"},
}


def class_of(name: str) -> str | None:
    n = re.sub(r"[_\s]+", " ", name.strip().lower())
    return NAME_TO_CLASS.get(n)


# ── Reading metadata ──────────────────────────────────────────────────────────


def fetch_bytes(src: str, cache_dir: Path | None = None, timeout: float = 120.0) -> bytes:
    if re.match(r"^https?://", src):
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached = cache_dir / (hashlib.sha1(src.encode()).hexdigest()[:16] + "_" + src.rsplit("/", 1)[-1])
            if cached.exists():
                return cached.read_bytes()
        req = urllib.request.Request(src, headers={"User-Agent": "agrishield-dataset-tool"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
        if cache_dir is not None:
            cached.write_bytes(data)
        return data
    return Path(src).expanduser().read_bytes()


def _unzip_json(raw: bytes) -> bytes:
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            name = next(n for n in z.namelist() if n.endswith(".json"))
            return z.read(name)
    return raw


_FLAT = re.compile(rb"\{[^{}]*\}")


def parse_cct(raw: bytes, big_bytes: int = 200_000_000) -> dict:
    """COCO Camera Traps JSON -> {images, annotations, categories}.

    Big files (NACTI's is 1.1 GB) are not json.load-ed whole: every image /
    annotation record is a flat object, so each top-level array is sliced out
    and its objects are parsed one by one (much less memory)."""
    raw = _unzip_json(raw)
    if len(raw) < big_bytes:
        d = json.loads(raw)
        return {"images": d.get("images", []), "annotations": d.get("annotations", []),
                "categories": d.get("categories", [])}
    keys = {}
    for k in (b'"images"', b'"annotations"', b'"categories"', b'"info"'):
        i = raw.find(k)
        if i >= 0:
            keys[k] = i
    order = sorted(keys.items(), key=lambda kv: kv[1])
    out: dict[str, list] = {"images": [], "annotations": [], "categories": []}
    for n, (k, start) in enumerate(order):
        end = order[n + 1][1] if n + 1 < len(order) else len(raw)
        name = k.strip(b'"').decode()
        if name in out:
            out[name] = [json.loads(m.group(0)) for m in _FLAT.finditer(raw, start, end)]
    return out


def parse_md(raw: bytes) -> dict[str, list[dict]]:
    """MegaDetector batch output -> file -> detections (normalised xywh, top-left)."""
    d = json.loads(_unzip_json(raw))
    cats = d.get("detection_categories", {"1": "animal", "2": "person", "3": "vehicle"})
    out = {}
    for im in d.get("images", []):
        dets = []
        for det in im.get("detections") or []:
            dets.append({"what": cats.get(str(det.get("category")), "?"), "conf": float(det.get("conf", 0)),
                         "bbox": det.get("bbox")})
        out[im["file"].replace("\\", "/")] = dets
    return out


# ── Building samples ──────────────────────────────────────────────────────────


@dataclass
class Sample:
    source: str
    file: str                   # path relative to the image base
    location: str
    boxes: list[tuple[int, float, float, float, float]] = field(default_factory=list)   # cls, cx, cy, w, h
    classes: set = field(default_factory=set)


def samples_from_cct(meta: dict, source: str, md: dict[str, list[dict]] | None, md_conf: float,
                     skipped: Counter, labelled: Counter | None = None) -> list[Sample]:
    cats = {c["id"]: class_of(str(c.get("name", ""))) for c in meta["categories"]}
    images = {im["id"]: im for im in meta["images"]}
    by_img: dict = defaultdict(list)
    for a in meta["annotations"]:
        by_img[a["image_id"]].append(a)
    out = []
    for iid, anns in by_img.items():
        im = images.get(iid)
        if im is None:
            continue
        mapped = {cats.get(a["category_id"]) for a in anns} - {None}
        if not mapped:
            skipped["unmapped_class"] += 1
            continue
        if labelled is not None:
            labelled.update(mapped)
        s = Sample(source, im["file_name"], str(im.get("location", iid)))
        W, H = im.get("width"), im.get("height")
        boxed = [a for a in anns if a.get("bbox") and cats.get(a["category_id"])]
        if boxed and W and H:
            for a in boxed:
                x, y, w, h = a["bbox"]
                s.boxes.append((CLASSES.index(cats[a["category_id"]]), (x + w / 2) / W, (y + h / 2) / H, w / W, h / H))
        elif md is not None:
            dets = md.get(im["file_name"]) or md.get(im["file_name"].split("/", 1)[-1])
            if dets is None:
                skipped["no_md_result"] += 1
                continue
            animals = [c for c in mapped if c != "human"]
            if len(animals) > 1:
                skipped["multi_species_image"] += 1
                continue
            for d in dets:
                if d["conf"] < md_conf or not d["bbox"]:
                    continue
                x, y, w, h = d["bbox"]
                if d["what"] == "animal" and animals:
                    s.boxes.append((CLASSES.index(animals[0]), x + w / 2, y + h / 2, w, h))
                elif d["what"] == "person":
                    s.boxes.append((CLASSES.index("human"), x + w / 2, y + h / 2, w, h))
            if not s.boxes:
                skipped["md_found_nothing"] += 1
                continue
        else:
            skipped["no_boxes_needs_md_results"] += 1
            continue
        s.classes = {CLASSES[b[0]] for b in s.boxes}
        out.append(s)
    return out


def samples_from_yolo(root: Path, skipped: Counter) -> list[Sample]:
    import yaml

    data = yaml.safe_load((root / "data.yaml").read_text(encoding="utf-8"))
    names = data["names"]
    names = names if isinstance(names, list) else [names[k] for k in sorted(names)]
    remap = {i: class_of(n) for i, n in enumerate(names)}
    out = []
    for img in sorted(root.rglob("*.jpg")) + sorted(root.rglob("*.png")):
        lab = Path(str(img.with_suffix(".txt")).replace("/images/", "/labels/"))
        if not lab.exists():
            skipped["yolo_no_label"] += 1
            continue
        s = Sample(f"yolo:{root.name}", str(img.relative_to(root)), img.parent.name)
        for line in lab.read_text(encoding="utf-8").split("\n"):
            p = line.split()
            if len(p) != 5:
                continue
            c = remap.get(int(p[0]))
            if c is None:
                skipped["yolo_unmapped_box"] += 1
                continue
            s.boxes.append((CLASSES.index(c), *map(float, p[1:])))
        if s.boxes:
            s.classes = {CLASSES[b[0]] for b in s.boxes}
            out.append(s)
    return out


def mark_piglets(samples: list[Sample], rel_area: float) -> int:
    n = 0
    for s in samples:
        hogs = [i for i, b in enumerate(s.boxes) if b[0] == 0]
        if len(hogs) < 3:
            continue
        big = max(s.boxes[i][3] * s.boxes[i][4] for i in hogs)
        for i in hogs:
            b = s.boxes[i]
            if b[3] * b[4] < rel_area * big:
                s.boxes[i] = (1, *b[1:])
                n += 1
        s.classes = {CLASSES[b[0]] for b in s.boxes}
    return n


def select(samples: list[Sample], max_per_class: int, seed: int) -> list[Sample]:
    """Up to max_per_class images per class, spread round-robin over camera locations."""
    rng = random.Random(seed)
    chosen: dict[str, Sample] = {}
    counts: Counter = Counter()
    for cls in CLASSES:
        by_loc: dict[str, list[Sample]] = defaultdict(list)
        for s in samples:
            if cls in s.classes:
                by_loc[s.location].append(s)
        for v in by_loc.values():
            rng.shuffle(v)
        locs = sorted(by_loc)
        rng.shuffle(locs)
        while counts[cls] < max_per_class and any(by_loc[l] for l in locs):
            for l in locs:
                if by_loc[l] and counts[cls] < max_per_class:
                    s = by_loc[l].pop()
                    key = f"{s.source}|{s.file}"
                    if key not in chosen:
                        chosen[key] = s
                        for c in s.classes:
                            counts[c] += 1
    return list(chosen.values())


def split_of(location: str, val_fraction: float, seed: int) -> str:
    h = int(hashlib.sha1(f"{seed}:{location}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "val" if h < val_fraction else "train"


# ── Writing ───────────────────────────────────────────────────────────────────


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)


def fetch_image(base: str, rel: str, dst: Path, max_side: int, retries: int = 3) -> bool:
    if dst.exists() and dst.stat().st_size > 0:
        return True
    src = base + rel if re.match(r"^https?://", base) else str(Path(base).expanduser() / rel)
    for attempt in range(retries):
        try:
            raw = fetch_bytes(src, None, timeout=60)
            if max_side:
                import cv2
                import numpy as np

                img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
                if img is None:
                    return False
                h, w = img.shape[:2]
                k = max_side / max(h, w)
                if k < 1:
                    img = cv2.resize(img, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
                ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
                if not ok:
                    return False
                raw = enc.tobytes()
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw)
            return True
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return False


def write_dataset(out: Path, chosen: list[Sample], bases: dict[str, str], *, val_fraction: float, seed: int,
                  max_side: int, workers: int) -> tuple[Counter, Counter, int, list[str]]:
    jobs = []
    for s in chosen:
        split = split_of(f"{s.source}|{s.location}", val_fraction, seed)
        stem = _safe(f"{s.source}__{s.file.rsplit('.', 1)[0]}")
        jobs.append((s, split, out / "images" / split / f"{stem}.jpg", out / "labels" / split / f"{stem}.txt"))
    box_counts: Counter = Counter()
    split_counts: Counter = Counter()
    failed: list[str] = []

    def run(job):
        s, split, img, lab = job
        base = bases[s.source]
        src_base = base if base.endswith("/") or not re.match(r"^https?://", base) else base + "/"
        return job, fetch_image(src_base, s.file, img, max_side)

    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for (s, split, img, lab), ok in ex.map(run, jobs):
            if not ok:
                failed.append(s.file)
                continue
            lab.parent.mkdir(parents=True, exist_ok=True)
            lab.write_text("".join(f"{b[0]} {b[1]:.6f} {b[2]:.6f} {b[3]:.6f} {b[4]:.6f}\n" for b in s.boxes),
                           encoding="utf-8")
            split_counts[split] += 1
            for b in s.boxes:
                box_counts[CLASSES[b[0]]] += 1
    names = "\n".join(f"  {i}: {n}" for i, n in enumerate(CLASSES))
    (out / "data.yaml").write_text(f"path: {out.resolve()}\ntrain: images/train\nval: images/val\nnames:\n{names}\n",
                                   encoding="utf-8")
    return box_counts, split_counts, len(jobs) - len(failed), failed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", action="append", choices=sorted(PRESETS), default=[])
    ap.add_argument("--cct", action="append", default=[], help="COCO Camera Traps JSON (path or URL)")
    ap.add_argument("--images", action="append", default=[], help="image base (URL or folder), one per --cct")
    ap.add_argument("--md-results", action="append", default=[], help="MegaDetector results JSON (any source)")
    ap.add_argument("--md-conf", type=float, default=0.5)
    ap.add_argument("--yolo", action="append", default=[], help="YOLO folder with data.yaml")
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-per-class", type=int, default=500)
    ap.add_argument("--val", type=float, default=0.2)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--max-side", type=int, default=1280, help="downscale images (0 = keep)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--piglet-rel-area", type=float, default=0.0)
    ap.add_argument("--cache", default="", help="metadata cache folder (default <out>/.cache)")
    ap.add_argument("--dry-run", action="store_true", help="read metadata, plan, write PLAN.json, no image download")
    a = ap.parse_args(argv)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    cache = Path(a.cache) if a.cache else out / ".cache"
    skipped: Counter = Counter()
    labelled: Counter = Counter()
    md: dict[str, list[dict]] = {}
    for m in a.md_results:
        md.update(parse_md(fetch_bytes(m, cache)))
    sources, bases, samples = [], {}, []
    cct_list = [(p, PRESETS[p]["metadata"], PRESETS[p]["images"]) for p in a.preset]
    cct_list += [(f"cct{i}", c, a.images[i] if i < len(a.images) else "") for i, c in enumerate(a.cct)]
    for name, meta_src, base in cct_list:
        print(f"[{name}] reading metadata {meta_src}", flush=True)
        meta = parse_cct(fetch_bytes(meta_src, cache))
        s = samples_from_cct(meta, name, md or None, a.md_conf, skipped, labelled)
        print(f"[{name}] {len(meta['images'])} images in metadata, {len(s)} usable with boxes", flush=True)
        bases[name] = base
        samples += s
        sources.append({"name": name, "metadata": meta_src, "images": base,
                        "info": PRESETS.get(name, {}).get("info", ""), "usable": len(s)})
    for y in a.yolo:
        root = Path(y).expanduser()
        s = samples_from_yolo(root, skipped)
        bases[f"yolo:{root.name}"] = str(root)
        samples += s
        sources.append({"name": f"yolo:{root.name}", "images": str(root), "usable": len(s)})
    piglets = mark_piglets(samples, a.piglet_rel_area) if a.piglet_rel_area > 0 else 0
    available = Counter(c for s in samples for c in s.classes)
    chosen = select(samples, a.max_per_class, a.seed)
    notes = []
    if available["feral_hog"] == 0:
        notes.append("No feral_hog boxes: NACTI hog images are labelled per image; add --md-results "
                     "(MegaDetector output) to turn them into boxes.")
    if piglets:
        notes.append(f"{piglets} piglet_sounder boxes come from the size heuristic (--piglet-rel-area "
                     f"{a.piglet_rel_area}), not from human labels.")
    if available["piglet_sounder"] == 0:
        notes.append("No piglet_sounder labels: no public source; label farm footage by hand.")
    plan = {"created": time.time(), "classes": CLASSES, "sources": sources, "available_images_by_class": available,
            "labelled_images_by_class": labelled,
            "selected_images": len(chosen), "skipped": dict(skipped), "notes": notes}
    if a.dry_run:
        (out / "PLAN.json").write_text(json.dumps(plan, indent=2, default=dict), encoding="utf-8")
        print(json.dumps(plan, indent=2, default=dict))
        return 0
    boxes, splits, downloaded, failed = write_dataset(out, chosen, bases, val_fraction=a.val, seed=a.seed,
                                                      max_side=a.max_side, workers=a.workers)
    manifest = {**plan, "dry_run": False, "class_counts": dict(boxes), "images": downloaded,
                "splits": dict(splits), "downloaded": downloaded, "failed": len(failed),
                "failed_examples": failed[:20]}
    (out / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, default=dict), encoding="utf-8")
    print(f"wrote {downloaded} images ({dict(splits)}), boxes {dict(boxes)}, failed {len(failed)} -> {out}")
    if cache.exists() and not a.cache:
        shutil.rmtree(cache, ignore_errors=True)
    return 0 if downloaded else 1


if __name__ == "__main__":
    sys.exit(main())
