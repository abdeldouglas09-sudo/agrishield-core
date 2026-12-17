"""Hardware-agnostic camera sources.

Every camera, fixed or on the drone, RGB or thermal, is opened through one
function here, picked by `backend` (config.yaml `cameras[].backend`, or
CAMERA_BACKEND / THERMAL_BACKEND in .env). Nothing in the engine knows the
camera's brand: the reader (camera.py) only ever sees an OpenCV capture.

    backend     source                               opened with
    ─────────   ──────────────────────────────────   ───────────────────────────
    auto        guessed from the source (default)     see below
    rtsp        rtsp://host:554/path                  FFmpeg (TCP)
    http        http(s)://... MJPEG / MPEG-TS         FFmpeg
    usb         0, 1, ... or /dev/video2              DirectShow (Windows) / V4L2 (Linux)
    csi         "" / camera name / nvargus:0          GStreamer: libcamerasrc (Raspberry Pi) or
                                                      nvarguscamerasrc (Jetson)
    gstreamer   a full pipeline ending in appsink     GStreamer
    file        a video or image path                 FFmpeg (loops)
    onvif       host[:port] of any ONVIF camera       asks the camera for its RTSP URL
                                                      (GetStreamUri), then rtsp
    tapo_test   TAPO_IP / TAPO_USER / TAPO_PASSWORD   rtsp:// on port 554 (bench test camera only)

`auto` keeps old configs working: a number is usb, rtsp:// is rtsp, http:// is
http, a string with " ! " is gstreamer, anything else is a file.

Credentials (`username` / `password`, or CAMERA_USER / CAMERA_PASSWORD) are put
into rtsp / onvif URLs that do not carry their own.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit, urlunsplit

BACKENDS = ("auto", "rtsp", "http", "usb", "csi", "gstreamer", "file", "onvif", "tapo_test")
# Backends whose source is a live device or stream (freeze / stall detection,
# reconnect back-off). `file` loops instead.
LIVE = {"rtsp", "http", "usb", "csi", "gstreamer", "onvif", "tapo_test"}


class CameraSourceError(RuntimeError):
    """The source cannot be opened as configured (bad backend, missing piece)."""


@dataclass
class OpenSpec:
    """What to hand to cv2.VideoCapture."""
    backend: str             # resolved backend (never "auto")
    target: str | int        # URL, path, device index or GStreamer pipeline
    api: str                 # "ffmpeg", "gstreamer", "usb", "any"
    live: bool


def guess_backend(source: str) -> str:
    s = source.strip()
    low = s.lower()
    if s.isdigit() or low.startswith("/dev/video"):
        return "usb"
    if low.startswith(("rtsp://", "rtsps://")):
        return "rtsp"
    if low.startswith(("http://", "https://")):
        return "http"
    if " ! " in s or low.startswith(("libcamerasrc", "nvarguscamerasrc", "v4l2src")):
        return "gstreamer"
    if low.startswith("onvif://"):
        return "onvif"
    return "file"


def normalise_backend(backend: str | None, source: str) -> str:
    b = (backend or "").strip().lower().replace("-", "_") or "auto"
    if b not in BACKENDS:
        raise CameraSourceError(f"unknown camera backend '{backend}' (use one of: {', '.join(BACKENDS)})")
    return guess_backend(source) if b == "auto" else b


def with_credentials(url: str, username: str, password: str) -> str:
    """Put user:password into a URL that has none (URL-encoded)."""
    if not username:
        return url
    parts = urlsplit(url)
    if "@" in parts.netloc:
        return url
    cred = quote(username, safe="")
    if password:
        cred += ":" + quote(password, safe="")
    return urlunsplit((parts.scheme, f"{cred}@{parts.netloc}", parts.path, parts.query, parts.fragment))


def tapo_test_url(source: str = "", username: str = "", password: str = "", stream: str = "") -> str:
    """RTSP URL of a TP-Link Tapo bench camera. Only used by backend tapo_test:
    the Tapo is a temporary test input, not part of the design. Values not
    TAPO_IP / TAPO_USER / TAPO_PASSWORD / TAPO_STREAM win when set (the test
    profile lives in .env); `source` (camera IP) and the credentials are the
    fallback, e.g. from an old `tapo:` block in config.yaml."""
    env_ip = os.environ.get("TAPO_IP", "").strip()
    ip = env_ip or source.strip()
    if not env_ip and ip.isdigit():
        ip = ""   # a webcam index left over in CAMERA_SOURCE / OPTICAL_CAMERA, not an IP
    user = os.environ.get("TAPO_USER", "") or username
    pwd = os.environ.get("TAPO_PASSWORD", "") or password
    stream = os.environ.get("TAPO_STREAM", "").strip() or stream or "stream1"
    if not ip or not user or not pwd:
        raise CameraSourceError("tapo_test needs TAPO_IP, TAPO_USER and TAPO_PASSWORD in .env "
                                "(the Tapo app's Camera account, not the TP-Link cloud login)")
    host = ip if ":" in ip else f"{ip}:554"
    return f"rtsp://{quote(user, safe='')}:{quote(pwd, safe='')}@{host}/{stream.lstrip('/')}"


def csi_pipeline(source: str, size: tuple[int, int] | None, fps: float) -> str:
    """GStreamer pipeline for a ribbon-cable (CSI) camera.

    ""/"libcamera"/a camera name -> libcamerasrc (Raspberry Pi camera modules,
    any libcamera-supported sensor); "nvargus" or "nvargus:N" -> Jetson's
    nvarguscamerasrc sensor N. Frames come out as BGR into appsink, newest only.
    """
    w, h = size or (1280, 720)
    rate = max(1, int(round(fps or 30)))
    s = source.strip()
    tail = "videoconvert ! video/x-raw,format=BGR ! appsink drop=true max-buffers=1 sync=false"
    if s.lower().startswith("nvargus"):
        sensor = s.split(":", 1)[1] if ":" in s else "0"
        return (f"nvarguscamerasrc sensor-id={sensor} ! video/x-raw(memory:NVMM),width={w},height={h},"
                f"framerate={rate}/1 ! nvvidconv ! video/x-raw,format=BGRx ! {tail}")
    name = "" if s.lower() in ("", "libcamera", "0") else f' camera-name="{s}"'
    return f"libcamerasrc{name} ! video/x-raw,width={w},height={h},framerate={rate}/1 ! {tail}"


# ── ONVIF (any brand that speaks the standard, Tapo included on port 2020) ───

_NS_SOAP = "http://www.w3.org/2003/05/soap-envelope"


def _wsse(username: str, password: str) -> str:
    if not username:
        return ""
    nonce = secrets.token_bytes(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return (
        '<Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/'
        'oasis-200401-wss-wssecurity-secext-1.0.xsd"><UsernameToken>'
        f"<Username>{_xml_escape(username)}</Username>"
        '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0'
        f'#PasswordDigest">{digest}</Password>'
        '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0'
        f'#Base64Binary">{base64.b64encode(nonce).decode()}</Nonce>'
        '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        f"{created}</Created></UsernameToken></Security>"
    )


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _soap(url: str, body: str, username: str, password: str, timeout: float) -> ET.Element:
    import requests

    env = (f'<s:Envelope xmlns:s="{_NS_SOAP}"><s:Header>{_wsse(username, password)}</s:Header>'
           f"<s:Body>{body}</s:Body></s:Envelope>")
    try:
        r = requests.post(url, data=env.encode(), timeout=timeout,
                          headers={"Content-Type": "application/soap+xml; charset=utf-8"})
    except Exception as exc:
        raise CameraSourceError(f"ONVIF camera not reachable at {url}: {exc}") from exc
    if r.status_code >= 400:
        hint = " (wrong username / password?)" if r.status_code in (400, 401, 500) else ""
        raise CameraSourceError(f"ONVIF request to {url} failed: HTTP {r.status_code}{hint}")
    try:
        return ET.fromstring(r.content)
    except ET.ParseError as exc:
        raise CameraSourceError(f"ONVIF answer from {url} is not XML") from exc


def _find(root: ET.Element, local: str) -> list[ET.Element]:
    return [e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == local]


def onvif_stream_uri(source: str, username: str = "", password: str = "", profile: int = 0,
                     timeout: float = 5.0) -> str:
    """Ask an ONVIF camera for the RTSP URL of media profile `profile`
    (0 = main stream, 1 = sub stream on most cameras)."""
    s = source.strip()
    if s.lower().startswith("onvif://"):
        s = s[len("onvif://"):]
    if not s:
        raise CameraSourceError("onvif needs the camera address as source, e.g. 192.168.1.50:2020 "
                                "(Tapo) or 192.168.1.60:80 (most others)")
    base = s if s.startswith(("http://", "https://")) else f"http://{s}"
    if urlsplit(base).path in ("", "/"):
        base = base.rstrip("/") + "/onvif/device_service"
    caps = _soap(base, '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl">'
                       "<Category>Media</Category></GetCapabilities>", username, password, timeout)
    media = next((x.text.strip() for m in _find(caps, "Media") for x in _find(m, "XAddr") if x.text), None)
    if not media:
        raise CameraSourceError(f"ONVIF camera at {base} has no media service")
    profs = _soap(media, '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>', username, password, timeout)
    tokens = [p.get("token") for p in _find(profs, "Profiles") if p.get("token")]
    if not tokens:
        raise CameraSourceError("ONVIF camera returned no media profiles")
    token = tokens[min(max(profile, 0), len(tokens) - 1)]
    ans = _soap(
        media,
        '<GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl"><StreamSetup>'
        '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
        '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol></Transport>'
        f"</StreamSetup><ProfileToken>{_xml_escape(token)}</ProfileToken></GetStreamUri>",
        username, password, timeout)
    uri = next((u.text.strip() for u in _find(ans, "Uri") if u.text), None)
    if not uri:
        raise CameraSourceError("ONVIF camera returned no stream URI")
    return with_credentials(uri, username, password)


# ── Resolve ───────────────────────────────────────────────────────────────────

def resolve(backend: str | None, source: str, *, username: str = "", password: str = "",
            size: tuple[int, int] | None = None, fps: float = 0.0, onvif_profile: int = 0,
            stream: str = "", timeout: float = 5.0) -> OpenSpec:
    """Turn (backend, source) into what OpenCV opens. May talk to the network
    (onvif), so the reader calls it on every (re)connect, not at start-up."""
    b = normalise_backend(backend, source)
    src = (source or "").strip()
    if b == "usb":
        if src.isdigit():
            return OpenSpec(b, int(src), "usb", True)
        if src.startswith("/dev/video"):
            return OpenSpec(b, src, "usb", True)
        raise CameraSourceError(f"usb camera source must be an index such as 0 or /dev/videoN (got '{src}')")
    if b == "rtsp":
        if not src.lower().startswith(("rtsp://", "rtsps://")):
            raise CameraSourceError(f"rtsp camera source must start with rtsp:// (got '{src}')")
        return OpenSpec(b, with_credentials(src, username, password), "ffmpeg", True)
    if b == "http":
        if not src.lower().startswith(("http://", "https://")):
            raise CameraSourceError(f"http camera source must start with http:// (got '{src}')")
        return OpenSpec(b, with_credentials(src, username, password), "ffmpeg", True)
    if b == "tapo_test":
        return OpenSpec(b, tapo_test_url(src, username, password, stream), "ffmpeg", True)
    if b == "onvif":
        return OpenSpec(b, onvif_stream_uri(src, username, password, onvif_profile, timeout), "ffmpeg", True)
    if b == "csi":
        return OpenSpec(b, csi_pipeline(src, size, fps), "gstreamer", True)
    if b == "gstreamer":
        if "appsink" not in src:
            raise CameraSourceError("gstreamer pipeline must end in appsink, e.g. "
                                    "'v4l2src device=/dev/video0 ! videoconvert ! appsink'")
        return OpenSpec(b, src, "gstreamer", True)
    if not src:
        raise CameraSourceError("file camera needs a video or image path")
    return OpenSpec("file", src, "any", False)


def gstreamer_available() -> bool:
    try:
        import cv2
        info = cv2.getBuildInformation()
    except Exception:
        return False
    for line in info.splitlines():
        if "GStreamer" in line:
            return "YES" in line.upper()
    return False


GSTREAMER_HINT = (
    "this OpenCV build has no GStreamer (the pip wheel never has it). On a Raspberry Pi / Jetson: "
    "sudo apt install python3-opencv gstreamer1.0-libcamera gstreamer1.0-plugins-good, then make the venv "
    "with `python3 -m venv --system-site-packages .venv` and `pip uninstall opencv-python-headless`"
)


def open_capture(spec: OpenSpec, *, size: tuple[int, int] | None = None, fps: float = 0.0,
                 open_timeout_s: float = 10.0, read_timeout_s: float = 5.0):
    """cv2.VideoCapture for a resolved spec (not yet checked with isOpened())."""
    import cv2

    if spec.api == "ffmpeg":
        params: list[int] = []
        if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
            params += [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(open_timeout_s * 1000)]
        if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
            params += [cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(read_timeout_s * 1000)]
        cap = cv2.VideoCapture(spec.target, cv2.CAP_FFMPEG, params) if params else cv2.VideoCapture(
            spec.target, cv2.CAP_FFMPEG)
    elif spec.api == "gstreamer":
        if not gstreamer_available():
            raise CameraSourceError(GSTREAMER_HINT)
        cap = cv2.VideoCapture(spec.target, cv2.CAP_GSTREAMER)
    elif spec.api == "usb":
        if sys.platform == "win32":
            # Cheap capture sticks (5.8 GHz receivers, USB thermal cores) open
            # faster and more reliably with DirectShow than Media Foundation.
            cap = cv2.VideoCapture(spec.target, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap.release()
                cap = cv2.VideoCapture(spec.target)
        elif sys.platform.startswith("linux") and hasattr(cv2, "CAP_V4L2"):
            cap = cv2.VideoCapture(spec.target, cv2.CAP_V4L2)
            if not cap.isOpened():
                cap.release()
                cap = cv2.VideoCapture(spec.target)
        else:
            cap = cv2.VideoCapture(spec.target)
        if size:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, size[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, size[1])
        if fps:
            cap.set(cv2.CAP_PROP_FPS, fps)
    else:
        cap = cv2.VideoCapture(spec.target)
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:  # not all backends support it
        pass
    return cap
