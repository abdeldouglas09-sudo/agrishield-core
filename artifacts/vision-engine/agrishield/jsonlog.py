"""Structured JSON-lines logs, one file per concern, for debugging after a flight.

    data/logs/vision.jsonl     frames analysed, optical vs thermal, confidences, thermal checks
    data/logs/decision.jsonl   state transitions with the reason, the knowledge rules that
                               fired, and the command each step produced
    data/logs/mavlink.jsonl    commands sent to the autopilot, refusals, guard rejections,
                               link drops / recoveries, slow command round trips
    data/logs/errors.jsonl     every WARNING / ERROR log record, with the full stack trace

Every line is one JSON object with at least `ts` (unix seconds), `iso`
(UTC) and `channel`, so a person, `jq`, pandas or a diagnostic agent can read
it and go straight to the module that produced it (`module` / `func` / `line`
on errors).

Writing never blocks the caller: records go on a bounded queue and a
background thread writes them. If the queue is full (disk stalled) the
record is dropped and counted; the flight loop is never held up by logging.
Files rotate to .1 past `max_mb`.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

CHANNELS = ("vision", "decision", "mavlink", "errors")

_lock = threading.Lock()
_writer: "_Writer | None" = None


class _Writer:
    def __init__(self, folder: Path, max_mb: float):
        self.folder = folder
        self.max_bytes = int(max_mb * 1024 * 1024)
        self.q: queue.Queue = queue.Queue(maxsize=20_000)
        self.dropped = 0
        self.written = 0
        folder.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="jsonlog", daemon=True)
        self._thread.start()

    def put(self, channel: str, rec: dict) -> None:
        try:
            self.q.put_nowait((channel, rec))
        except queue.Full:
            self.dropped += 1

    def _run(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                return
            batch = [item]
            while len(batch) < 500:
                try:
                    nxt = self.q.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    self._write(batch)
                    return
                batch.append(nxt)
            self._write(batch)

    def _write(self, batch) -> None:
        by: dict[str, list[str]] = {}
        for channel, rec in batch:
            by.setdefault(channel, []).append(json.dumps(rec, ensure_ascii=False, default=str))
        for channel, lines in by.items():
            path = self.folder / f"{channel}.jsonl"
            try:
                if path.exists() and path.stat().st_size > self.max_bytes:
                    path.replace(path.with_suffix(".jsonl.1"))
                with path.open("a", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
                self.written += len(lines)
            except OSError:
                self.dropped += len(lines)

    def flush(self, timeout: float = 2.0) -> None:
        end = time.time() + timeout
        while not self.q.empty() and time.time() < end:
            time.sleep(0.01)
        time.sleep(0.02)


class _ErrorHandler(logging.Handler):
    """Copies WARNING+ log records (with stack traces) into errors.jsonl."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            rec = {"level": record.levelname, "logger": record.name, "module": record.module,
                   "func": record.funcName, "line": record.lineno, "msg": record.getMessage(),
                   "thread": record.threadName}
            if record.exc_info:
                rec["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
                rec["trace"] = "".join(traceback.format_exception(*record.exc_info))
            log_event("errors", "log", **rec)
        except Exception:
            pass


_handler: _ErrorHandler | None = None


def configure(folder: str | Path, max_mb: float = 20.0) -> None:
    """Start writing to `folder` (idempotent; a new folder replaces the old one)."""
    global _writer, _handler
    with _lock:
        if _writer is not None and _writer.folder == Path(folder):
            return
        if _writer is not None:
            _writer.flush()
        _writer = _Writer(Path(folder), max_mb)
        if _handler is None:
            _handler = _ErrorHandler(level=logging.WARNING)
            logging.getLogger().addHandler(_handler)


def log_event(channel: str, event: str, **fields) -> None:
    """Record one structured event. A no-op until configure() is called."""
    w = _writer
    if w is None:
        return
    now = time.time()
    rec = {"ts": round(now, 3), "iso": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"),
           "channel": channel, "event": event, **fields}
    w.put(channel, rec)


def flush(timeout: float = 2.0) -> None:
    if _writer is not None:
        _writer.flush(timeout)


def stats() -> dict:
    w = _writer
    return {"folder": str(w.folder) if w else None, "written": w.written if w else 0,
            "dropped": w.dropped if w else 0}


def read(folder: str | Path, channel: str, limit: int = 200) -> list[dict]:
    """The last `limit` records of one channel (for the API / tests / an agent)."""
    path = Path(folder) / f"{channel}.jsonl"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
