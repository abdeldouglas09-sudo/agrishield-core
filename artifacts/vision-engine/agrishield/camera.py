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
import zlib
from dataclasses import dataclass

import cv2
import numpy as np

from . import camera_sources
from .camera_sources import CameraSourceError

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
# Reconnect if a live source keeps sending the exact same picture this long
# (encoder or decoder stuck: the stream is "up" but the image is frozen).
# A real sensor never repeats bit for bit: noise and every key frame differ.
FREEZE_TIMEOUT_S = 20.0

log = logging.getLogger(__name__)

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def redact(url: str) -> str:
    """Hide the password in a camera URL (or in every URL inside a message)
    for logs and the dashboard.

    Safety review item 10: the old regex stopped at the first "@", so a
    password such as "p@ss:w0rd" left "ss:w0rd" visible. The user info is
    everything before the LAST "@" of the authority (RFC 3986), and it is
    replaced whole: user:*** (or *** when there is no user name)."""
    return _URL_RE.sub(lambda m: _redact_one(m.group(0)), url)


def _redact_one(url: str) -> str:
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    end = len(rest)
    for ch in "/?#":
        i = rest.find(ch)
        if i != -1:
            end = min(end, i)
    authority, tail = rest[:end], rest[end:]
    if "@" not in authority:
        return url
    userinfo, host = authority.rsplit("@", 1)
    user = userinfo.split(":", 1)[0] if ":" in userinfo else ""
    return f"{scheme}://{user + ':' if user else ''}***@{host}{tail}"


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
        backend: str = "auto",
        username: str = "",
        password: str = "",
        fps: float = 0.0,
        onvif_profile: int = 0,
        stream: str = "",
        freeze_timeout_s: float = FREEZE_TIMEOUT_S,
        loop_files: bool = True,
        open_timeout_s: float = OPEN_TIMEOUT_S,
        read_timeout_s: float = READ_TIMEOUT_S,
        stall_timeout_s: float = STALL_TIMEOUT_S,
        max_backoff_s: float = 30.0,
        size: tuple[int, int] | None = None,
    ):
        self.name = name
        self.source = source
        self.backend = camera_sources.normalise_backend(backend, source)
        self.username = username
        self.password = password
        self.capture_fps = fps
        self.onvif_profile = onvif_profile
        self.stream = stream
        self.freeze_timeout_s = freeze_timeout_s
        self.loop_files = loop_files
        self.is_file = self.backend == "file"
        self.opened_url: str | None = None   # what was actually opened (e.g. the RTSP URL an onvif camera gave)
        self.frozen_s = 0.0                  # how long the live picture has not changed
        self.freezes = 0                     # times a frozen picture forced a reconnect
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
            "backend": self.backend,
            "source": redact(self.opened_url or self.source),
            "connected": self.connected,
            "fps": round(self.fps, 1),
            "resolution": list(self.resolution) if self.resolution else None,
            "error": self.last_error,
            "reconnects": self.reconnects,
            "frozen_s": round(self.frozen_s, 1),
            "freezes": self.freezes,
            "frame_age_s": None if (a := self.frame_age_s()) is None else round(a, 1),
        }

    # ── Internals ─────────────────────────────────────────────────────────────

    def _open(self) -> cv2.VideoCapture:
        spec = camera_sources.resolve(
            self.backend, self.source, username=self.username, password=self.password, size=self.size,
            fps=self.capture_fps, onvif_profile=self.onvif_profile, stream=self.stream,
            timeout=self.open_timeout_s)
        self.opened_url = spec.target if isinstance(spec.target, str) else None
        return camera_sources.open_capture(spec, size=self.size, fps=self.capture_fps,
                                           open_timeout_s=self.open_timeout_s,
                                           read_timeout_s=self.read_timeout_s)

    def _link_event(self, state: str, reason: str | None = None) -> None:
        try:
            from . import jsonlog
            jsonlog.log_event("vision", "camera_link", camera=self.name, backend=self.backend, state=state,
                              reason=reason, reconnects=self.reconnects, source=redact(self.opened_url or self.source))
        except Exception:  # logging must never stop the camera
            pass

    @staticmethod
    def _signature(img: np.ndarray) -> int:
        """Cheap fingerprint of a frame: CRC of every 4th pixel."""
        return zlib.crc32(np.ascontiguousarray(img[::4, ::4]).data)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                cap = self._open()
            except CameraSourceError as exc:
                self.connected = False
                self.last_error = str(exc)
                log.warning("[%s] %s (retry in %.0fs)", self.name, self.last_error, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.max_backoff_s)
                continue
            if not cap.isOpened():
                self.connected = False
                self.last_error = "cannot open stream (check IP, username/password, and that RTSP is enabled)"
                log.warning("[%s] %s: %s (retry in %.0fs)", self.name, self.last_error, redact(self.source), backoff)
                cap.release()
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.max_backoff_s)
                continue

            log.info("[%s] connected (%s): %s", self.name, self.backend, redact(self.opened_url or self.source))
            self._link_event("connected")
            self.connected = True
            self.connected_since = time.time()
            self.last_error = None
            file_fps = cap.get(cv2.CAP_PROP_FPS) if self.is_file else 0
            frame_period = 1.0 / file_fps if file_fps and file_fps > 0 else 0.0
            count, t0 = 0, time.monotonic()
            next_due = time.monotonic()
            last_good = time.monotonic()
            got_any = False
            last_sig: int | None = None
            changed_at = time.monotonic()
            self.frozen_s = 0.0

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
                if not self.is_file and self.freeze_timeout_s > 0:
                    sig = self._signature(img)
                    if sig == last_sig:
                        # Same picture again: do not publish it as a new frame (so it is
                        # never re-analysed as fresh evidence and its age keeps growing).
                        self.frozen_s = last_good - changed_at
                        if self.frozen_s >= self.freeze_timeout_s:
                            self.freezes += 1
                            self.last_error = f"picture frozen for {self.frozen_s:.0f}s (stream stuck), reconnecting"
                            log.warning("[%s] %s", self.name, self.last_error)
                            break
                        continue
                    last_sig, changed_at, self.frozen_s = sig, last_good, 0.0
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
            if was_connected:
                self._link_event("disconnected", self.last_error)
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


def camera_reader_args(cam, simulation: bool = False) -> dict:
    """CameraReader keyword arguments for a config.CameraConfig."""
    args = dict(cam.capture(simulation))
    args["size"] = tuple(cam.capture_size) if getattr(cam, "capture_size", None) else None
    args["freeze_timeout_s"] = getattr(cam, "freeze_timeout_s", FREEZE_TIMEOUT_S)
    return args
