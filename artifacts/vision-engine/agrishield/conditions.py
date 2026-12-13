"""Seeing in bad conditions: tell what the camera is looking at, then clean it up.

`assess()` looks at simple frame statistics (no model needed, ~2 ms on a
640 px frame) and names the scene:

    day      normal colour image
    lowlight dawn / dusk / overcast: colour, but dark or flat
    night_ir the camera switched to infrared night mode (Tapo C500 and most
             security cameras do this by themselves): the image is grey
    fog      haze / fog / dust / heavy rain: bright, washed out, low contrast
    dark     too dark to see anything (IR off, lens blocked, camera fault)

`enhance()` then applies what helps for that scene before the detector sees it:

    lowlight / night_ir   CLAHE local contrast + gamma lift on the brightness channel
    fog                   dark-channel-prior dehazing, then CLAHE
    day                   unchanged

Why this matters: the open-vocabulary detector is trained on daylight colour
photos. Infrared night images and fog are far from that, so its confidence on
real hogs drops. Enhancement claws back part of that, and the pipeline also
uses the scene to decide when a detection is too uncertain to trust and needs
a drone to go and look (see threat.py `verify`).

What software cannot do: no preprocessing makes a hog visible that the sensor
did not capture. Beyond the IR illuminator's range (Tapo C500: ~30 m), in a
dense fog bank, or in a downpour that blinds the lens, the camera sees nothing
and the system says so (scene "dark"/"fog" with `visibility` "poor") instead of
pretending. A thermal camera (thermal.py) sees body heat through darkness and
light fog; nothing sees reliably through a storm.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

# Thresholds were set on the sample videos and synthetic darkened / hazed
# frames (tests/test_conditions.py). GUESS for real cameras: log `scene` from
# the dashboard for a few nights and adjust.
GREY_SATURATION = 12.0      # mean HSV saturation below this = IR night mode (grey image)
DARK_MEAN = 18.0            # mean brightness below this = nothing usable
LOWLIGHT_MEAN = 85.0        # mean brightness below this = dawn/dusk/overcast
FOG_DARK_CHANNEL = 95.0     # median dark channel above this = haze veil over the whole image
FOG_CONTRAST = 38.0         # ...and RMS contrast below this


@dataclass
class Scene:
    kind: str                 # day | lowlight | night_ir | fog | dark
    brightness: float         # mean grey level 0-255
    contrast: float           # RMS contrast (std of grey)
    saturation: float         # mean HSV saturation 0-255
    haze: float               # median dark channel 0-255 (high = hazy)

    @property
    def degraded(self) -> bool:
        """True when the detector is working outside what it was trained on."""
        return self.kind != "day"

    @property
    def visibility(self) -> str:
        if self.kind == "dark" or (self.kind == "fog" and self.contrast < FOG_CONTRAST * 0.5):
            return "poor"
        return "reduced" if self.degraded else "good"

    def to_dict(self) -> dict:
        return {"kind": self.kind, "visibility": self.visibility, "brightness": round(self.brightness, 1),
                "contrast": round(self.contrast, 1), "saturation": round(self.saturation, 1),
                "haze": round(self.haze, 1)}


def _small(image: np.ndarray, width: int = 320) -> np.ndarray:
    h, w = image.shape[:2]
    if w <= width:
        return image
    return cv2.resize(image, (width, max(1, int(h * width / w))), interpolation=cv2.INTER_AREA)


def _dark_channel(bgr: np.ndarray, patch: int = 15) -> np.ndarray:
    mins = bgr.min(axis=2)
    return cv2.erode(mins, cv2.getStructuringElement(cv2.MORPH_RECT, (patch, patch)))


def assess(image: np.ndarray) -> Scene:
    small = _small(image)
    if small.ndim == 2:
        small = cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)
    grey = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    brightness = float(grey.mean())
    contrast = float(grey.std())
    saturation = float(cv2.cvtColor(small, cv2.COLOR_BGR2HSV)[..., 1].mean())
    haze = float(np.median(_dark_channel(small, 7)))

    if brightness < DARK_MEAN:
        kind = "dark"
    elif saturation < GREY_SATURATION:
        kind = "night_ir"
    elif haze > FOG_DARK_CHANNEL and contrast < FOG_CONTRAST:
        kind = "fog"
    elif brightness < LOWLIGHT_MEAN or contrast < FOG_CONTRAST * 0.6:
        kind = "lowlight"
    else:
        kind = "day"
    return Scene(kind, brightness, contrast, saturation, haze)


_CLAHE = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))


def _clahe_lab(bgr: np.ndarray, gamma: float | None = None) -> np.ndarray:
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l_chan = lab[..., 0]
    if gamma is not None and gamma != 1.0:
        lut = np.clip(((np.arange(256) / 255.0) ** gamma) * 255.0, 0, 255).astype(np.uint8)
        l_chan = cv2.LUT(l_chan, lut)
    lab[..., 0] = _CLAHE.apply(l_chan)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def dehaze(bgr: np.ndarray, omega: float = 0.85, t_min: float = 0.2) -> np.ndarray:
    """Dark channel prior (He et al. 2009). Transmission is estimated at
    quarter size and smoothed, which is enough for detection and keeps it
    cheap on a Raspberry Pi."""
    h, w = bgr.shape[:2]
    small = cv2.resize(bgr, (max(1, w // 4), max(1, h // 4)), interpolation=cv2.INTER_AREA)
    dark = _dark_channel(small, 7)
    # Atmospheric light: mean colour of the brightest 0.1 % of the dark channel.
    flat = dark.reshape(-1)
    n = max(1, flat.size // 1000)
    idx = np.argpartition(flat, -n)[-n:]
    a = small.reshape(-1, 3)[idx].astype(np.float32).mean(axis=0)
    a = np.maximum(a, 1.0)
    norm = (small.astype(np.float32) / a).min(axis=2)
    t = 1.0 - omega * cv2.erode(norm, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
    t = cv2.GaussianBlur(t, (0, 0), 3)
    t = cv2.resize(t, (w, h), interpolation=cv2.INTER_LINEAR)
    t = np.maximum(t, t_min)[..., None]
    out = (bgr.astype(np.float32) - a) / t + a
    return np.clip(out, 0, 255).astype(np.uint8)


def enhance(image: np.ndarray, scene: Scene | None = None) -> tuple[np.ndarray, Scene]:
    """Return (frame for the detector, scene). Day frames pass through untouched."""
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    scene = scene or assess(image)
    if scene.kind == "day":
        return image, scene
    if scene.kind == "fog":
        return _clahe_lab(dehaze(image)), scene
    # Darker scenes get a stronger lift (gamma < 1 brightens shadows).
    gamma = 0.6 if scene.brightness < 50 else 0.8
    if scene.kind == "night_ir":
        grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        lut = np.clip(((np.arange(256) / 255.0) ** gamma) * 255.0, 0, 255).astype(np.uint8)
        grey = _CLAHE.apply(cv2.LUT(grey, lut))
        return cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR), scene
    return _clahe_lab(image, gamma), scene
