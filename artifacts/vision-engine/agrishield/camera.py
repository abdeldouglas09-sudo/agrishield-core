"""Camera input: a background reader that always holds the newest frame.

RTSP cameras buffer frames; if you read slower than the camera sends, you
fall seconds behind. The reader thread drains the stream continuously and
keeps only the latest frame, reconnecting on its own when the link drops.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

# Use TCP for RTSP: UDP drops packets over Wi-Fi and produces smeared frames.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")

log = logging.getLogger(__name__)

_CRED_RE = re.compile(r"(://)([^:/@]+):([^@]+)@")


def redact(url: str) -> str:
    """Hide the password in a camera URL for logs and the dashboard."""
    return _CRED_RE.sub(r"\1\2:***@", url)


@dataclass
class Frame:
    image: np.ndarray
    timestamp: float
    index: int


class CameraReader:
    def __init__(self, name: str, source: str, *, loop_files: bool = True):
        self.name = name
        self.source = source
        self.loop_files = loop_files
        self.is_file = "://" not in source and not source.isdigit()
        self._lock = threading.Lock()
        self._frame: Frame | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._index = 0
        self.connected = False
        self.last_error: str | None = None
        self.fps = 0.0
        self.resolution: tuple[int, int] | None = None

    # ── Public ────────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, name=f"cam-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def latest(self) -> Frame | None:
        with self._lock:
            return self._frame

    def status(self) -> dict:
        return {
            "name": self.name,
            "source": redact(self.source),
            "connected": self.connected,
            "fps": round(self.fps, 1),
            "resolution": list(self.resolution) if self.resolution else None,
            "error": self.last_error,
        }

    # ── Internals ─────────────────────────────────────────────────────────────

    def _open(self) -> cv2.VideoCapture:
        src: str | int = int(self.source) if self.source.isdigit() else self.source
        if isinstance(src, str) and "://" in src:
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
        else:
            cap = cv2.VideoCapture(src)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:  # not all backends support it
            pass
        return cap

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            cap = self._open()
            if not cap.isOpened():
                self.connected = False
                self.last_error = "cannot open stream (check IP, username/password, and that RTSP is enabled)"
                log.warning("[%s] %s: %s", self.name, self.last_error, redact(self.source))
                cap.release()
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue

            log.info("[%s] connected: %s", self.name, redact(self.source))
            self.connected = True
            self.last_error = None
            backoff = 1.0
            file_fps = cap.get(cv2.CAP_PROP_FPS) if self.is_file else 0
            frame_period = 1.0 / file_fps if file_fps and file_fps > 0 else 0.0
            fails = 0
            count, t0 = 0, time.monotonic()
            next_due = time.monotonic()

            while not self._stop.is_set():
                ok, img = cap.read()
                if not ok or img is None:
                    if self.is_file and self.loop_files:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        ok, img = cap.read()
                    if not ok or img is None:
                        fails += 1
                        if fails >= 25 or self.is_file:
                            self.last_error = "stream ended or dropped"
                            log.warning("[%s] %s, reconnecting", self.name, self.last_error)
                            break
                        time.sleep(0.05)
                        continue
                fails = 0
                self._index += 1
                now = time.time()
                with self._lock:
                    self._frame = Frame(img, now, self._index)
                if self.resolution is None:
                    self.resolution = (img.shape[1], img.shape[0])

                count += 1
                elapsed = time.monotonic() - t0
                if elapsed >= 2.0:
                    self.fps = count / elapsed
                    count, t0 = 0, time.monotonic()

                if frame_period:  # play files in real time, like a live camera
                    next_due += frame_period
                    delay = next_due - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                    else:
                        next_due = time.monotonic()

            cap.release()
            self.connected = False
            self._stop.wait(backoff)
