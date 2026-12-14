"""Camera input: a background reader that always holds the newest frame.

RTSP cameras buffer frames; if you read slower than the camera sends, you
fall seconds behind. The reader thread drains the stream continuously and
keeps only the latest frame, reconnecting on its own when the link drops.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

# Use TCP for RTSP: UDP drops packets over Wi-Fi and produces smeared frames.
# "timeout" is the RTSP socket I/O timeout in microseconds on FFmpeg 5+;
# "stimeout" is the same thing on FFmpeg 4. Each version ignores the other key.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|timeout;5000000|stimeout;5000000")

# Give up on connecting / on a frame after this long. Passed to OpenCV as
# open/read timeouts so a camera that drops off Wi-Fi mid-stream cannot block
# the reader forever (FFmpeg's own socket timeout is not honoured by every build).
OPEN_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 5.0
# Reconnect if no good frame arrives for this long, even if reads "succeed".
STALL_TIMEOUT_S = 10.0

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
    def __init__(
        self,
        name: str,
        source: str,
        *,
        loop_files: bool = True,
        open_timeout_s: float = OPEN_TIMEOUT_S,
        read_timeout_s: float = READ_TIMEOUT_S,
        stall_timeout_s: float = STALL_TIMEOUT_S,
        max_backoff_s: float = 30.0,
        size: tuple[int, int] | None = None,
    ):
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
        self.open_timeout_s = open_timeout_s
        self.read_timeout_s = read_timeout_s
        self.stall_timeout_s = stall_timeout_s
        self.max_backoff_s = max_backoff_s
        self.size = size             # requested capture size for USB / UVC devices (e.g. 720x480)
        self.reconnects = 0          # times the link dropped after being up
        self.connected_since: float | None = None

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

    def latest(self, max_age_s: float | None = None) -> Frame | None:
        """Newest frame, or None if there is none or it is older than max_age_s
        (so a frozen image from a dead camera is never analysed as live)."""
        with self._lock:
            f = self._frame
        if f is not None and max_age_s is not None and time.time() - f.timestamp > max_age_s:
            return None
        return f

    def frame_age_s(self) -> float | None:
        f = self._frame
        return None if f is None else max(0.0, time.time() - f.timestamp)

    def status(self) -> dict:
        return {
            "name": self.name,
            "source": redact(self.source),
            "connected": self.connected,
            "fps": round(self.fps, 1),
            "resolution": list(self.resolution) if self.resolution else None,
            "error": self.last_error,
            "reconnects": self.reconnects,
            "frame_age_s": None if (a := self.frame_age_s()) is None else round(a, 1),
        }

    # ── Internals ─────────────────────────────────────────────────────────────

    def _open(self) -> cv2.VideoCapture:
        src: str | int = int(self.source) if self.source.isdigit() else self.source
        if isinstance(src, str) and "://" in src:
            params: list[int] = []
            if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
                params += [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(self.open_timeout_s * 1000)]
            if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
                params += [cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(self.read_timeout_s * 1000)]
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG, params) if params else cv2.VideoCapture(src, cv2.CAP_FFMPEG)
        elif isinstance(src, int) and sys.platform == "win32":
            # USB / UVC devices (laptop webcam, 5.8 GHz analog receivers, USB
            # thermal cores): DirectShow opens cheap capture sticks faster and
            # more reliably than the default Media Foundation backend.
            cap = cv2.VideoCapture(src, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap.release()
                cap = cv2.VideoCapture(src)
        else:
            cap = cv2.VideoCapture(src)
        if isinstance(src, int) and self.size:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.size[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.size[1])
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
                log.warning("[%s] %s: %s (retry in %.0fs)", self.name, self.last_error, redact(self.source), backoff)
                cap.release()
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.max_backoff_s)
                continue

            log.info("[%s] connected: %s", self.name, redact(self.source))
            self.connected = True
            self.connected_since = time.time()
            self.last_error = None
            file_fps = cap.get(cv2.CAP_PROP_FPS) if self.is_file else 0
            frame_period = 1.0 / file_fps if file_fps and file_fps > 0 else 0.0
            count, t0 = 0, time.monotonic()
            next_due = time.monotonic()
            last_good = time.monotonic()
            got_any = False

            while not self._stop.is_set():
                ok, img = cap.read()
                if not ok or img is None:
                    if self.is_file and self.loop_files:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        ok, img = cap.read()
                    if not ok or img is None:
                        stalled = time.monotonic() - last_good
                        if self.is_file or stalled >= self.stall_timeout_s:
                            self.last_error = (
                                "stream ended" if self.is_file
                                else f"no frames for {stalled:.0f}s (camera offline or Wi-Fi dropped)"
                            )
                            log.warning("[%s] %s, reconnecting", self.name, self.last_error)
                            break
                        time.sleep(0.05)
                        continue
                if not got_any:
                    got_any = True
                    backoff = 1.0  # only reset once the link actually delivers video
                last_good = time.monotonic()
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
            was_connected = self.connected
            self.connected = False
            self.connected_since = None
            self.fps = 0.0
            if self._stop.is_set():
                break
            if was_connected and not self.is_file:
                self.reconnects += 1
            # Files loop straight away; live streams back off (1, 2, 4 ... 30 s)
            # so a camera that accepts and then drops us is not hammered.
            if self.is_file:
                self._stop.wait(0.2)
            else:
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.max_backoff_s)
