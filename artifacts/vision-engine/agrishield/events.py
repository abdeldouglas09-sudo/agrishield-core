"""Event log (snapshots + JSON lines) and outgoing notifications."""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import requests

from .config import NotifyConfig

log = logging.getLogger(__name__)


class EventStore:
    def __init__(self, data_dir: str, keep: int = 500):
        self.root = Path(data_dir)
        self.snap_dir = self.root / "snapshots"
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.root / "events.jsonl"
        self._lock = threading.Lock()
        self._recent: deque[dict] = deque(maxlen=keep)
        self._load_recent()

    def _load_recent(self) -> None:
        if not self.log_path.exists():
            return
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()[-self._recent.maxlen :]
            for line in lines:
                try:
                    self._recent.appendleft(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError as exc:
            log.warning("could not read event log: %s", exc)

    def add(self, kind: str, message: str, *, image: np.ndarray | None = None, **data) -> dict:
        event_id = uuid.uuid4().hex[:12]
        ev = {"id": event_id, "time": time.time(), "kind": kind, "message": message, **data, "snapshot": None}
        if image is not None:
            day = datetime.now().strftime("%Y%m%d")
            folder = self.snap_dir / day
            folder.mkdir(exist_ok=True)
            name = f"{datetime.now().strftime('%H%M%S')}_{event_id}.jpg"
            if cv2.imwrite(str(folder / name), image, [cv2.IMWRITE_JPEG_QUALITY, 85]):
                ev["snapshot"] = f"{day}/{name}"
        with self._lock:
            self._recent.appendleft(ev)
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
            if self.cfg.telegram.bot_token and self.cfg.telegram.chat_id:
                self._telegram(ev)
            if self.cfg.webhook_url:
                try:
                    requests.post(self.cfg.webhook_url, json=ev, timeout=10)
                except requests.RequestException as exc:
                    log.warning("webhook failed: %s", exc)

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
