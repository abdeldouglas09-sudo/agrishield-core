"""Event log (snapshots + JSON lines) and outgoing notifications."""

from __future__ import annotations

import json
import re
import logging
import queue
import shutil
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
import requests

from .config import NotifyConfig

log = logging.getLogger(__name__)


def _slug(text: str, limit: int = 24) -> str:
    """File-name-safe ASCII piece: "Optical (5.8 GHz)" -> "optical-5-8-ghz"."""
    out = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return out[:limit].strip("-")


class EventStore:
    def __init__(self, data_dir: str, keep: int = 500, *, keep_snapshot_days: int = 0, max_log_mb: float = 20.0):
        self.root = Path(data_dir)
        self.snap_dir = self.root / "snapshots"
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.root / "events.jsonl"
        self.keep_snapshot_days = keep_snapshot_days
        self.max_log_bytes = int(max_log_mb * 1024 * 1024)
        self._lock = threading.Lock()
        self._recent: deque[dict] = deque(maxlen=keep)
        self._pruned_day: str | None = None
        self._load_recent()

    def _load_recent(self) -> None:
        if not self.log_path.exists():
            return
        try:
            # Only the tail: the log can be many MB after months of running.
            with self.log_path.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 4 * 1024 * 1024))
                lines = fh.read().decode("utf-8", errors="replace").splitlines()[-self._recent.maxlen:]
            for line in lines:
                try:
                    self._recent.appendleft(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError as exc:
            log.warning("could not read event log: %s", exc)

    def _housekeeping(self) -> None:
        """Rotate the log and drop old snapshot folders (called under the lock)."""
        try:
            if self.max_log_bytes > 0 and self.log_path.exists() and self.log_path.stat().st_size > self.max_log_bytes:
                self.log_path.replace(self.log_path.with_name(self.log_path.name + ".1"))
        except OSError as exc:
            log.warning("could not rotate event log: %s", exc)
        today = datetime.now().strftime("%Y%m%d")
        if self.keep_snapshot_days <= 0 or self._pruned_day == today:
            return
        self._pruned_day = today
        cutoff = (datetime.now() - timedelta(days=self.keep_snapshot_days)).strftime("%Y%m%d")
        for folder in self.snap_dir.iterdir():
            if folder.is_dir() and folder.name.isdigit() and len(folder.name) == 8 and folder.name < cutoff:
                shutil.rmtree(folder, ignore_errors=True)

    def add(self, kind: str, message: str, *, image: np.ndarray | None = None, **data) -> dict:
        event_id = uuid.uuid4().hex[:12]
        ev = {"id": event_id, "time": time.time(), "kind": kind, "message": message, **data, "snapshot": None}
        if image is not None:
            # data/snapshots/<YYYYMMDD>/<HHMMSS>_<kind>_<camera>_<label>_<id>.jpg :
            # one folder per day (pruned by keep_snapshot_days), and a name that
            # says what and where without opening events.jsonl.
            now = datetime.now()
            day = now.strftime("%Y%m%d")
            folder = self.snap_dir / day
            folder.mkdir(exist_ok=True)
            parts = [now.strftime("%H%M%S"), _slug(kind), _slug(str(data.get("camera") or "")),
                     _slug(str(data.get("label") or "")), event_id]
            name = "_".join(p for p in parts if p) + ".jpg"
            if cv2.imwrite(str(folder / name), image, [cv2.IMWRITE_JPEG_QUALITY, 85]):
                ev["snapshot"] = f"{day}/{name}"
        with self._lock:
            self._recent.appendleft(ev)
            self._housekeeping()
            try:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.warning("could not write event log: %s", exc)
        return ev

    def recent(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return list(self._recent)[:limit]

    def snapshot_path(self, rel: str) -> Path | None:
        p = (self.snap_dir / rel).resolve()
        if self.snap_dir.resolve() not in p.parents or not p.is_file():
            return None
        return p


class Notifier:
    """Sends alerts off the main path so a slow network never blocks detection."""

    def __init__(self, cfg: NotifyConfig, store: EventStore):
        self.cfg = cfg
        self.store = store
        self._q: queue.Queue = queue.Queue(maxsize=100)
        self.enabled = bool((cfg.telegram.bot_token and cfg.telegram.chat_id) or cfg.webhook_url)
        if self.enabled:
            threading.Thread(target=self._worker, name="notifier", daemon=True).start()

    def send(self, event: dict) -> None:
        if not self.enabled:
            return
        try:
            self._q.put_nowait(event)
        except queue.Full:
            log.warning("notification queue full, dropping event")

    def _worker(self) -> None:
        while True:
            ev = self._q.get()
            # One bad event (unreadable snapshot, odd payload) must never kill
            # the worker: every later alert would be silently lost.
            try:
                if self.cfg.telegram.bot_token and self.cfg.telegram.chat_id:
                    self._telegram(ev)
                if self.cfg.webhook_url:
                    try:
                        requests.post(self.cfg.webhook_url, json=ev, timeout=10)
                    except requests.RequestException as exc:
                        log.warning("webhook failed: %s", type(exc).__name__)
            except Exception:
                log.exception("notification failed")

    def _telegram(self, ev: dict) -> None:
        base = f"https://api.telegram.org/bot{self.cfg.telegram.bot_token}"
        text = f"🛡️ AgriShield\n{ev['message']}"
        try:
            snap = self.store.snapshot_path(ev["snapshot"]) if ev.get("snapshot") else None
            if snap:
                with snap.open("rb") as fh:
                    requests.post(
                        f"{base}/sendPhoto",
                        data={"chat_id": self.cfg.telegram.chat_id, "caption": text[:1000]},
                        files={"photo": fh},
                        timeout=20,
                    )
            else:
                requests.post(f"{base}/sendMessage", data={"chat_id": self.cfg.telegram.chat_id, "text": text}, timeout=10)
        except requests.RequestException as exc:
            log.warning("telegram failed: %s", type(exc).__name__)
