"""Thermal (body heat) detection for a thermal camera on a drone or a mast.

A thermal camera sees the heat of an animal, not its colour, so it works in
total darkness, through smoke and light fog, and through gaps in foliage
where a colour camera sees only leaves. It does NOT see through dense
canopy, heavy rain (water on the lens and in the air absorbs long-wave IR)
or a wet, sun-heated ground that is as warm as the animal.

Hardware note: the Tapo C500 and other "night vision" security cameras are
not thermal. Their night mode is near-infrared: an IR lamp lights the scene
and the camera sees reflected light in grey. That is handled by
conditions.py. Real thermal needs a thermal core, e.g. on the drone a
radiometric gimbal camera (Siyi ZT6/ZT30, a FLIR Boson/Lepton module on a
companion computer) streaming over RTSP/UDP to this engine.

Two ways to classify:

1. A model trained on thermal images (set `cameras[].model` to the .pt
   file). Best results once farm footage has been labelled (dataset.py).
2. This module's `ThermalBlobDetector`, which needs no training: find warm
   blobs, measure them in metres from the drone's altitude and gimbal angle,
   and sort them by size and shape. Seen from above, an adult feral hog is
   about 0.9-1.8 m long and 0.3-0.7 m wide; cattle and horses are 1.8-2.8 m
   long. A deer or a calf can be hog-sized, so size alone gives "probably a
   hog", never "certainly": these get a confidence below the dispatch
   threshold, which routes them to the verify path. A group of three or more
   hog-sized blobs close together (a sounder) is scored higher.

All size and heat thresholds are GUESS from published feral hog and cattle
body sizes; tune them on the first night flights.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

import cv2
import numpy as np

from .config import ANIMAL_LABEL
from .detector import Detection


@dataclass
class ThermalConfig:
    white_hot: bool = True            # palette: hot = bright (white-hot) or dark (black-hot)
    min_contrast: float = 18.0        # grey levels above the local background to count as warm
    background_px: int = 61           # local background window (odd)
    hog_length_m: list[float] = field(default_factory=lambda: [0.7, 1.9])
    hog_width_m: list[float] = field(default_factory=lambda: [0.25, 0.8])
    big_length_m: float = 1.9         # longer than this: cattle / horse
    min_area_px: int = 12
    group_radius_m: float = 15.0
    group_size: int = 3
    hog_conf: float = 0.45            # single hog-sized blob: verify, not dispatch
    sounder_conf: float = 0.6         # 3+ hog-sized blobs together


class ThermalBlobDetector:
    """Drop-in for detector.Detector on thermal frames: detect(image) -> [Detection].

    `metres_per_px` is set by the pipeline each frame for a drone camera
    (geo.metres_per_pixel_air); without it blobs are reported as
    unclassified warm animals."""

    def __init__(self, cfg: ThermalConfig | None = None, hog_label: str = "wild boar",
                 metres_per_px: Callable[[int], float | None] | None = None):
        self.cfg = cfg or ThermalConfig()
        self.hog = hog_label
        self.metres_per_px = metres_per_px
        self._next_id = 1
        self._tracks: dict[int, tuple[float, float]] = {}

    def detect(self, image: np.ndarray, now: float | None = None) -> list[Detection]:
        c = self.cfg
        grey = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        if grey.dtype != np.uint8:   # 14/16-bit radiometric: stretch to 8 bits
            g = grey.astype(np.float32)
            lo, hi = np.percentile(g, 1), np.percentile(g, 99.5)
            grey = np.clip((g - lo) * 255.0 / max(hi - lo, 1.0), 0, 255).astype(np.uint8)
        if not c.white_hot:
            grey = 255 - grey
        h, w = grey.shape
        bg = cv2.medianBlur(grey, c.background_px if c.background_px % 2 else c.background_px + 1)
        warm = cv2.subtract(grey, bg)
        mask = (warm >= c.min_contrast).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
        mpp = self.metres_per_px(w) if self.metres_per_px else None

        blobs = []
        for i in range(1, n):
            x, y, bw, bh, area = stats[i]
            if area < c.min_area_px:
                continue
            ys, xs = np.nonzero(labels[y:y + bh, x:x + bw] == i)
            pts = np.column_stack([xs, ys]).astype(np.float32)
            (_, _), (ra, rb), _ = cv2.minAreaRect(pts) if len(pts) >= 5 else ((0, 0), (bw, bh), 0)
            length_px, width_px = max(ra, rb, 1.0), max(min(ra, rb), 1.0)
            contrast = float(warm[y:y + bh, x:x + bw][labels[y:y + bh, x:x + bw] == i].mean())
            blobs.append((x, y, bw, bh, length_px, width_px, contrast, cents[i]))

        kinds = []
        for x, y, bw, bh, lp, wp, contrast, cen in blobs:
            if mpp is None:
                kinds.append((ANIMAL_LABEL, min(0.4, contrast / 100.0)))
                continue
            L, W = lp * mpp, wp * mpp
            if c.hog_length_m[0] <= L <= c.hog_length_m[1] and c.hog_width_m[0] <= W <= c.hog_width_m[1]:
                kinds.append((self.hog, c.hog_conf))
            elif L > c.big_length_m:
                kinds.append(("livestock", 0.5))
            else:
                kinds.append((ANIMAL_LABEL, 0.3))
        # A sounder: several hog-sized blobs close together.
        if mpp is not None:
            hog_idx = [i for i, k in enumerate(kinds) if k[0] == self.hog]
            for i in hog_idx:
                ci = blobs[i][7]
                near = sum(1 for j in hog_idx if math.dist(ci, blobs[j][7]) * mpp <= c.group_radius_m)
                if near >= c.group_size:
                    kinds[i] = (self.hog, c.sounder_conf)

        out = []
        for (x, y, bw, bh, *_rest), (kind, conf) in zip(blobs, kinds):
            # Livestock-sized blobs are reported as "animal" (never a hog alert),
            # but species keeps "livestock" so an optical->thermal check can tell.
            label = ANIMAL_LABEL if kind == "livestock" else kind
            cx, cy = (x + bw / 2) / w, (y + bh / 2) / h
            out.append(Detection(label, conf, x / w, y / h, (x + bw) / w, (y + bh) / h,
                                 self._track(cx, cy), stage1="thermal", species=kind))
        return out

    def _track(self, cx: float, cy: float) -> int:
        """Nearest-neighbour ids so the threat analyser can confirm over frames."""
        best, bd = None, 0.05
        for tid, (x, y) in self._tracks.items():
            d = math.hypot(cx - x, cy - y)
            if d < bd:
                best, bd = tid, d
        if best is None:
            best = self._next_id
            self._next_id += 1
        self._tracks[best] = (cx, cy)
        if len(self._tracks) > 500:
            self._tracks = dict(list(self._tracks.items())[-200:])
        return best
