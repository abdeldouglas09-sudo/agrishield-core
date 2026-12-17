"""tools/demo_texas_hog_mission.py: the end-to-end mission the AI Command page shows."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "demo_texas_hog_mission.py"


def load():
    spec = importlib.util.spec_from_file_location("demo_texas_hog_mission", TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod   # dataclasses look their module up
    spec.loader.exec_module(mod)
    return mod


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_farm_has_terrain_the_brain_can_use():
    farm = load().build_farm((31.46, -100.44))
    kinds = {t["kind"] for t in farm["terrain"]}
    assert {"crop", "brush", "creek", "water"} <= kinds and len(farm["boundary"]) == 4


def test_demo_pushes_the_sounder_out_and_serves_the_engine_api(tmp_path, monkeypatch):
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    demo = load()
    port = free_port()
    seen: dict = {}

    def poll():   # what the api-server does at 2 Hz
        end = time.monotonic() + 120
        while time.monotonic() < end and not seen.get("done"):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drone/ai?since=0", timeout=2) as r:
                    ai = json.load(r)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drone", timeout=2) as r:
                    drone = json.load(r)
                if ai.get("active"):
                    seen["ai"] = ai
                    seen["drone"] = drone
                    seen.setdefault("kinds", set()).update(e["kind"] for e in ai["explanations"])
            except OSError:
                pass
            time.sleep(0.3)

    th = threading.Thread(target=poll, daemon=True)
    th.start()
    rc = demo.main(["--speed", "25", "--port", str(port), "--host", "127.0.0.1", "--linger", "0",
                    "--data", str(tmp_path), "--stubborn-s", "40", "--env", ""])
    seen["done"] = True
    th.join(timeout=5)
    assert rc == 0   # pushed_out
    assert {"classify", "target", "push", "tactic"} <= seen["kinds"]
    brain = seen["ai"]["brain"]
    assert brain["target"]["size"] == 8 and len(brain["threats"]) >= 2 and brain["buffers"]
    assert seen["drone"]["telemetry"]["connected"] and seen["drone"]["health"]["resilience"] is not None
    assert seen["drone"]["fleet"] is None and seen["drone"]["enabled"]   # v1: one standalone drone
    decision = (tmp_path / "logs" / "decision.jsonl").read_text()
    assert "escalating" in decision   # habituated hogs forced a tactic switch


def test_demo_refuses_the_real_radio():
    demo = load()
    for spec in ("sim", "mock", "tcp:127.0.0.1:5760", "udpin:0.0.0.0:14550", "udp:localhost:14550"):
        assert demo.is_simulated(spec), spec
    for spec in ("COM5", "/dev/ttyUSB0", "tcp:192.168.1.20:5760", "udpin:10.0.0.5:14550"):
        assert not demo.is_simulated(spec), spec
    assert demo.main(["--drone", "COM5", "--no-serve", "--env", ""]) == 2
