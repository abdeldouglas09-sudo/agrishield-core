"""Object detection + tracking on camera frames (Ultralytics YOLO family).

Three kinds of model are supported:

* YOLOE (``yoloe-*.pt``, default) and YOLO-World (``*world*.pt``): open
  vocabulary, they look for whatever words you list under ``watch`` (and
  their ``aliases``), no training needed. After the first start the model,
  with your words baked in, is saved under ``<data_dir>/models`` so later
  starts need no internet.
* Any other ``.pt``: a fixed-class model (COCO ``yolo11n.pt`` or one you
  trained yourself); ``watch`` labels must match its class names.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import DetectorConfig, WatchClass

log = logging.getLogger(__name__)


@dataclass
class Detection:
    label: str            # watch-class label (aliases already resolved), lower case
    confidence: float
    # normalised box (0..1), top-left origin
    x1: float
    y1: float
    x2: float
    y2: float
    track_id: int | None
    # Set by the camera pipeline when the detection is ignored (excluded class,
    # wrong real-world size). Ignored detections never alert or dispatch.
    rejected: str | None = None
    height_m: float | None = None  # estimated real-world height, if the camera aim is known

    @property
    def area(self) -> float:
        return max(0.0, self.x2 - self.x1) * max(0.0, self.y2 - self.y1)

    @property
    def bottom_center(self) -> tuple[float, float]:
        return (self.x1 + self.x2) / 2, self.y2

    @property
    def center(self) -> tuple[float, float]:
        return (self.x1 + self.x2) / 2, (self.y1 + self.y2) / 2


def prompt_map(watch: list[WatchClass]) -> dict[str, str]:
    """Every word the model should look for -> the watch label it belongs to."""
    out: dict[str, str] = {}
    for w in watch:
        for word in [w.label, *w.aliases]:
            out.setdefault(word.strip().lower(), w.label.lower())
    return out


def _open_vocab_kind(model_name: str) -> str | None:
    stem = Path(model_name).name.lower()
    if stem.startswith("yoloe"):
        return "yoloe"
    if "world" in stem:
        return "world"
    return None


def load_model(cfg: DetectorConfig, watch: list[WatchClass], cache_dir: str | Path | None):
    """Load the model, setting the vocabulary for open-vocabulary models.
    Returns (model, prompt -> label map)."""
    from ultralytics import YOLO

    prompts = prompt_map(watch)
    words = list(prompts)
    kind = _open_vocab_kind(cfg.model)
    if kind is None:
        model = YOLO(cfg.model)
        known = {str(n).lower() for n in model.names.values()}
        missing = [p for p in words if p not in known]
        if len(missing) == len(words):
            raise RuntimeError(f"model {cfg.model} knows none of the watch labels; use a yoloe model")
        if missing:
            log.warning("model %s cannot detect: %s (use a yoloe model or a custom-trained one)",
                        cfg.model, ", ".join(missing))
        return model, prompts

    cached: Path | None = None
    if cache_dir is not None:
        digest = hashlib.sha1(("|".join(words) + "|" + cfg.model).encode()).hexdigest()[:10]
        cached = Path(cache_dir) / f"{Path(cfg.model).stem}_{digest}.pt"
        if cached.exists():
            log.info("loading cached model %s", cached)
            if kind == "yoloe":
                from ultralytics import YOLOE

                return YOLOE(str(cached)), prompts
            from ultralytics import YOLOWorld

            return YOLOWorld(str(cached)), prompts

    log.info("preparing %s for: %s (first start downloads the model)", cfg.model, ", ".join(words))
    if kind == "yoloe":
        from ultralytics import YOLOE

        model = YOLOE(cfg.model)
        model.set_classes(words, model.get_text_pe(words))
    else:
        from ultralytics import YOLOWorld

        model = YOLOWorld(cfg.model)
        model.set_classes(words)
    if cached is not None:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            model.save(str(cached))
            log.info("saved model with vocabulary to %s (works offline from now on)", cached)
        except Exception as exc:  # caching is a convenience only
            log.warning("could not cache model: %s", exc)
    return model, prompts


class Detector:
    """One instance per camera: the tracker keeps state between frames."""

    def __init__(self, cfg: DetectorConfig, watch: list[WatchClass], cache_dir: str | Path | None = None):
        self.cfg = cfg
        self.watch = {w.label.lower(): w for w in watch}
        self.model, self.prompts = load_model(cfg, watch, cache_dir)
        self._query_conf = min([cfg.min_conf] + [w.min_conf for w in watch if w.min_conf is not None])
        log.info("detector ready: %s on %s", cfg.model, cfg.device)

    def detect(self, image: np.ndarray) -> list[Detection]:
        h, w = image.shape[:2]
        results = self.model.track(
            image,
            persist=True,
            conf=self._query_conf,
            imgsz=self.cfg.imgsz,
            device=self.cfg.device,
            tracker=self.cfg.tracker,
            agnostic_nms=True,  # one box per object even if two aliases match it
            verbose=False,
        )
        if not results:
            return []
        r = results[0]
        boxes = r.boxes
        if boxes is None or len(boxes) == 0:
            return []
        xyxy = boxes.xyxy.cpu().numpy()
        confs = boxes.conf.cpu().numpy()
        clss = boxes.cls.cpu().numpy().astype(int)
        ids = boxes.id.cpu().numpy().astype(int) if boxes.id is not None else [None] * len(confs)

        out: list[Detection] = []
        for (x1, y1, x2, y2), conf, cls, tid in zip(xyxy, confs, clss, ids):
            label = self.prompts.get(str(r.names[int(cls)]).lower())
            wc = self.watch.get(label) if label else None
            if wc is None:
                continue
            threshold = wc.min_conf if wc.min_conf is not None else self.cfg.min_conf
            if conf < threshold:
                continue
            out.append(
                Detection(
                    label=label,
                    confidence=float(conf),
                    x1=float(x1) / w,
                    y1=float(y1) / h,
                    x2=float(x2) / w,
                    y2=float(y2) / h,
                    track_id=int(tid) if tid is not None else None,
                )
            )
        return out
