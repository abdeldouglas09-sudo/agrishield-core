#!/usr/bin/env bash
# AgriShield launcher (Linux / macOS / Raspberry Pi).
# First run creates a virtual environment and installs everything.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo ">> creating Python environment (first run only)..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

if [ ! -f config.yaml ]; then
  cp config.example.yaml config.yaml
  echo ">> created config.yaml: edit it (camera IP/user/password, location), then run ./start.sh again"
  exit 1
fi

exec .venv/bin/python -m agrishield --config config.yaml "$@"
