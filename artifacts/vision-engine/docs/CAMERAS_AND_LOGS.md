# Cameras, field resilience and logs

## Any camera, chosen in `.env`

The engine does not know camera brands. Every camera (fixed or on the drone, RGB or thermal) is opened by
`agrishield/camera_sources.py` from two values, normally set in `.env`:

| `CAMERA_BACKEND` | `CAMERA_SOURCE` | Opened with |
|---|---|---|
| `usb` | `0`, `1`, ... (Windows) or `/dev/video2` (Linux) | DirectShow / V4L2: webcams, 5.8 GHz UVC receivers, USB thermal cores |
| `rtsp` | `rtsp://192.168.1.60:554/path` | FFmpeg over TCP: any IP camera |
| `http` | `http://192.168.1.61:8080/video` | FFmpeg: MJPEG / MPEG-TS over HTTP |
| `onvif` | `192.168.1.60:80` | asks the camera for its RTSP URL (ONVIF `GetStreamUri`), then RTSP |
| `csi` | empty (first libcamera camera) or `nvargus:0` | GStreamer: Raspberry Pi camera modules, Jetson CSI |
| `gstreamer` | a pipeline ending in `appsink` | GStreamer, anything it can decode |
| `file` | `samples/sounder-field.mp4` | FFmpeg, loops |
| `tapo_test` | empty: uses `TAPO_IP` / `TAPO_USER` / `TAPO_PASSWORD` / `TAPO_STREAM` | RTSP on port 554 (bench test only) |
| `auto` (default) | guessed from the source | old configs keep working |

`CAMERA_USER` / `CAMERA_PASSWORD` are put into RTSP / HTTP / ONVIF URLs that carry no `user:password` of their
own (URL-encoded, so `@`, `/`, `:` in passwords are fine). The thermal camera has its own pair:
`THERMAL_BACKEND` / `THERMAL_SOURCE`. With both empty, the F450 config keeps its USB receivers
(`OPTICAL_CAMERA` / `THERMAL_CAMERA`).

In `config.yaml` the same fields are `cameras[].backend`, `source`, `username`, `password`, `stream`,
`onvif_profile` (0 main, 1 sub stream), `fps` and `capture_size` (USB / CSI), `freeze_timeout_s`.
`${VAR:-default}` works in any value.

A wrong pair (for example `rtsp` with a bare IP, or `tapo_test` without `TAPO_IP`) stops the engine at start-up
with a message saying what to fix, not later in the field.

**CSI and GStreamer** need an OpenCV built with GStreamer. The pip wheel never has it. On a Raspberry Pi /
Jetson: `sudo apt install python3-opencv gstreamer1.0-libcamera gstreamer1.0-plugins-good`, create the venv with
`python3 -m venv --system-site-packages .venv`, and `pip uninstall opencv-python-headless` inside it. The engine
says so if you pick `csi` without it.

**ONVIF** was tested against a mocked camera only (the SOAP answers of a real one). Tapo cameras speak ONVIF on
port 2020 if you want to try it there: `CAMERA_BACKEND=onvif`, `CAMERA_SOURCE=<ip>:2020`, the Camera account in
`CAMERA_USER` / `CAMERA_PASSWORD`.

### The Tapo is a bench camera, not part of the design

`tapo_test` only builds an RTSP URL from the `TAPO_*` lines. Nothing else in the engine knows the brand (a test
checks it). When the drone's own camera arrives, change `CAMERA_BACKEND`, nothing else.

## What happens when a camera misbehaves

| Problem | What the reader does | What you see |
|---|---|---|
| Wrong password / RTSP off / wrong IP | retries 1, 2, 4 ... 30 s | AI Command: camera OFFLINE with the reason |
| Camera unplugged / Wi-Fi drops | no frame for 10 s: reconnect with back-off | OFFLINE, then back with `reconnects` +1 |
| Stream stays up but the picture is frozen (stuck encoder) | repeated identical pictures are never handed to the detector; after `freeze_timeout_s` (20 s) it reconnects | `FROZEN n s`, then STALE after 5 s, `frozen-stream restarts` +1 |
| Picture older than `safety.camera_stale_s` (5 s) | detections are no longer shown as live | STALE, detection list empty |

"Identical" means bit for bit: a live sensor never repeats exactly (noise, key frames), so a still scene is not
reported as frozen. A camera that keeps sending a *nearly* identical picture (an encoder repeating a smeared
frame) is not caught by this check.

Every connect / disconnect is a `camera_link` line in `data/logs/vision.jsonl`; warnings and errors also go to
`data/logs/errors.jsonl`.

## Where everything is written

All under `storage.data_dir` (default `data/` next to `config.yaml`), git-ignored. The engine prints these paths
when it starts.

```
data/
  events.jsonl                 every alert / dispatch / failsafe event (one JSON per line, rotated at max_log_mb)
  snapshots/<YYYYMMDD>/        one folder per day, pruned after storage.keep_snapshot_days
      <HHMMSS>_<kind>_<camera>_<label>_<id>.jpg     e.g. 065659_sighting_bench-camera_wild-boar_2f1f25f606c4.jpg
  logs/
    vision.jsonl               analysed frames (labels, confidence, boxes), optical->thermal switches, camera_link
    decision.jsonl             state transitions and why, knowledge rules applied
    mavlink.jsonl              every command sent to the autopilot, refusals, guard rejections
    errors.jsonl               every WARNING / ERROR with stack trace
  dataset/                     frames saved for training (sightings, thermal-confirmed, thermal-rejected)
  models/                      detector weights with the vocabulary baked in (works offline)
```

Snapshots are also on the AI Command page (Alerts panel, click to open full size) through
`GET /api/drone/snapshots/<day>/<file>.jpg`.
