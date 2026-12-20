#!/usr/bin/env bash
# Cross-platform run script — Unix/macOS counterpart of run.bat.
# Activates .venv automatically when present, then starts the server.
set -e
cd "$(dirname "$0")"

if [ -d .venv ]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

python -B main.py
