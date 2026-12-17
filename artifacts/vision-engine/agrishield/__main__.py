"""Run AgriShield:  python -m agrishield --config config.yaml"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import sys
import threading

from .config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agrishield", description="Camera -> AI detection -> drone dispatch")
    parser.add_argument("--config", "-c", default="config.yaml", help="path to the YAML config (default: config.yaml)")
    parser.add_argument("--check", action="store_true", help="validate the config, test camera and drone links, then exit")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("agrishield")

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    if args.check:
        from .check import run_check

        return run_check(cfg)

    import uvicorn

    from .app import AgriShield
    from .drone_api import effective_host, security_problems
    from .web import create_web_app

    # Safety review item 1: production fails closed before any link opens.
    problems = security_problems(cfg)
    if problems:
        for p in problems:
            log.error("refusing to start: %s", p)
        return 2
    host = effective_host(cfg)
    if host != cfg.web.host:
        log.warning("AGRISHIELD_ENV=development with no SESSION_SECRET and no web.password: the API is open, "
                    "so it only listens on %s (not %s)", host, cfg.web.host)
        cfg.web.host = host

    # Fail fast (before cameras and the drone link start) if the port is taken.
    try:
        with socket.socket(socket.AF_INET6 if ":" in cfg.web.host else socket.AF_INET) as probe:
            # On Windows SO_REUSEADDR lets a second socket bind a port that is
            # already in use, so the probe would never fail there.
            if sys.platform != "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((cfg.web.host, cfg.web.port))
    except OSError as exc:
        log.error("cannot use port %d (%s). Is AgriShield already running? Change web.port.", cfg.web.port, exc)
        return 1

    shield = AgriShield(cfg)
    shield.start()

    web_app = create_web_app(shield)
    server = uvicorn.Server(uvicorn.Config(web_app, host=cfg.web.host, port=cfg.web.port, log_level="warning",
                                           timeout_graceful_shutdown=3))
    stopping = threading.Event()

    def _shutdown(*_):
        if stopping.is_set():
            return
        stopping.set()
        log.info("shutting down...")
        web_app.state.shutdown.set()
        server.should_exit = True

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    server.install_signal_handlers = lambda: None  # we handle signals ourselves

    log.info("dashboard: http://%s:%d", "localhost" if cfg.web.host in ("0.0.0.0", "::") else cfg.web.host, cfg.web.port)
    try:
        server.run()
    finally:
        shield.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
