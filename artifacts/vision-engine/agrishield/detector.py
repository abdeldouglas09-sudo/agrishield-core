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
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import ANIMAL_LABEL, DetectorConfig, WatchClass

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
    # Two-stage result: what the first (whole-frame) pass called it, and what
    # the close-up species check said (None if not checked this frame).
    stage1: str | None = None
    species: str | None = None
    scene: str | None = None        # conditions.Scene.kind of the frame

    @property
    def area(self) -> float:
        return max(0.0, self.x2 - self.x1) * max(0.0, self.y2 - self.y1)

    @property
    def bottom_center(self) -> tuple[float, float]:
        return (self.x1 + self.x2) / 2, self.y2

    @property
    def center(self) -> tuple[float, float]:
        return (self.x1 + self.x2) / 2, (self.y1 + self.y2) / 2


def prompt_map(watch: list[WatchClass], recall_words: list[str] = ()) -> dict[str, str]:
    """Every word the model should look for -> the watch label it belongs to.
    `recall_words` (cow, horse, ...) that are not a watch class map to the
    generic "animal" label so the first pass boxes every animal."""
    out: dict[str, str] = {}
    for w in watch:
        for word in [w.label, *w.aliases]:
            out.setdefault(word.strip().lower(), w.label.lower())
    for word in recall_words:
        out.setdefault(word.strip().lower(), ANIMAL_LABEL)
    return out


def hog_label(watch: list[WatchClass]) -> str | None:
    """The watch class whose response is herding (the hog class)."""
    for w in watch:
        if w.response == "herd":
            return w.label.lower()
    return None


def _open_vocab_kind(model_name: str) -> str | None:
    stem = Path(model_name).name.lower()
    if stem.startswith("yoloe"):
        return "yoloe"
    if "world" in stem:
        return "world"
    return None


def load_model(cfg: DetectorConfig, watch: list[WatchClass], cache_dir: str | Path | None,
               prompts: dict[str, str] | None = None):
    """Load the model, setting the vocabulary for open-vocabulary models.
    Returns (model, prompt -> label map)."""
    from ultralytics import YOLO

    if prompts is None:
        prompts = prompt_map(watch, cfg.recall_words if _open_vocab_kind(cfg.model) else ())
    words = list(prompts)
    kind = _open_vocab_kind(cfg.model)
    if kind is None:
        model = YOLO(cfg.model)
        known = {str(n).lower() for n in model.names.values()}
        prompts = {p: lab for p, lab in prompts.items() if lab != ANIMAL_LABEL or p in known}
        words = list(prompts)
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


class SpeciesCheck:
    """Stage 2: look again at one animal on a close-up crop, with hog words and
    livestock words side by side, and say which it resembles most.

    The whole-frame pass is good at finding animals but, with livestock words
    in its vocabulary, tends to call small dark hogs "cow". On a crop the
    animal fills the picture and the same model separates them far better
    (sample videos: 71-92 % of hog boxes labelled hog). Each track is checked
    every `species_every_s` up to `species_max_checks` times; the votes are
    kept by the threat analyser."""

    def __init__(self, cfg: DetectorConfig, watch: list[WatchClass], cache_dir, hog: str):
        self.cfg = cfg
        self.hog = hog
        hog_wc = next(w for w in watch if w.label.lower() == hog)
        words: dict[str, str] = {}
        for word in [hog_wc.label, *hog_wc.aliases]:
            words[word.strip().lower()] = hog
        for word in cfg.species_words:
            words.setdefault(word.strip().lower(), word.strip().lower())
        self.model, self.words = load_model(cfg, watch, cache_dir, prompts=words)
        self._last: dict[int, tuple[float, int]] = {}   # track id -> (time, checks)

    def due(self, track_id: int | None, now: float) -> bool:
        if track_id is None:
            return True
        t, n = self._last.get(track_id, (-1e9, 0))
        return n < self.cfg.species_max_checks and now - t >= self.cfg.species_every_s

    def classify(self, image: np.ndarray, boxes: list[tuple[int, int, int, int]]) -> list[tuple[str, float] | None]:
        h, w = image.shape[:2]
        crops = []
        for x1, y1, x2, y2 in boxes:
            pw, ph = (x2 - x1) * 0.25, (y2 - y1) * 0.25
            crops.append(image[int(max(0, y1 - ph)):int(min(h, y2 + ph)), int(max(0, x1 - pw)):int(min(w, x2 + pw))])
        if not crops:
            return []
        results = self.model.predict(crops, conf=0.05, imgsz=self.cfg.species_imgsz, device=self.cfg.device,
                                     agnostic_nms=True, verbose=False)
        out: list[tuple[str, float] | None] = []
        for r in results:
            if r.boxes is None or len(r.boxes) == 0:
                out.append(None)
                continue
            k = int(r.boxes.conf.argmax())
            word = str(r.names[int(r.boxes.cls[k])]).lower()
            out.append((self.words.get(word, word), float(r.boxes.conf[k])))
        return out

    def mark(self, track_id: int | None, now: float) -> None:
        if track_id is None:
            return
        _, n = self._last.get(track_id, (-1e9, 0))
        self._last[track_id] = (now, n + 1)
        if len(self._last) > 2000:   # forget old tracks
            for k in sorted(self._last, key=lambda k: self._last[k][0])[:1000]:
                del self._last[k]


class Detector:
    """One instance per camera: the tracker keeps state between frames."""

    def __init__(self, cfg: DetectorConfig, watch: list[WatchClass], cache_dir: str | Path | None = None):
        self.cfg = cfg
        self.watch = {w.label.lower(): w for w in watch}
        self.model, self.prompts = load_model(cfg, watch, cache_dir)
        self._query_conf = min([cfg.min_conf] + [w.min_conf for w in watch if w.min_conf is not None])
        self.hog = hog_label(watch)
        self.species: SpeciesCheck | None = None
        if cfg.species_check and self.hog and _open_vocab_kind(cfg.model):
            self.species = SpeciesCheck(cfg, watch, cache_dir, self.hog)
        log.info("detector ready: %s on %s (species check: %s)", cfg.model, cfg.device,
                 "on" if self.species else "off")

    def detect(self, image: np.ndarray, now: float | None = None) -> list[Detection]:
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
        to_check: list[tuple[Detection, tuple[int, int, int, int]]] = []
        now = time.time() if now is None else now
        for (x1, y1, x2, y2), conf, cls, tid in zip(xyxy, confs, clss, ids):
            word = str(r.names[int(cls)]).lower()
            label = self.prompts.get(word)
            wc = self.watch.get(label) if label else None
            if wc is None:
                continue
            threshold = wc.min_conf if wc.min_conf is not None else self.cfg.min_conf
            if conf < threshold:
                continue
            det = Detection(
                label=label,
                confidence=float(conf),
                x1=float(x1) / w,
                y1=float(y1) / h,
                x2=float(x2) / w,
                y2=float(y2) / h,
                track_id=int(tid) if tid is not None else None,
                stage1=word,
            )
            out.append(det)
            # Animals (and stage-1 hogs) get a close-up second look.
            if self.species is not None and label in (ANIMAL_LABEL, self.hog) and self.species.due(det.track_id, now):
                to_check.append((det, (int(x1), int(y1), int(x2), int(y2))))
        if to_check:
            verdicts = self.species.classify(image, [b for _, b in to_check])
            for (det, _), v in zip(to_check, verdicts):
                self.species.mark(det.track_id, now)
                if v is None:
                    continue
                det.species = v[0]
                if v[0] == self.hog:
                    det.label = self.hog
                    det.confidence = max(det.confidence, v[1]) if det.stage1 and self.prompts.get(det.stage1) == self.hog \
                        else v[1]
                elif det.label == self.hog:
                    det.label = v[0] if v[0] in self.watch else ANIMAL_LABEL
        return out
