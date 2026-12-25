#!/bin/bash
# Spice Villa's Kitchen — auto-restarting runner (counter-PC friendly).
# If the app ever crashes, it restarts itself after 3 seconds. Ctrl+C stops it.
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
[ -f static/icons/icon-512.png ] || .venv/bin/python generate_icons.py
echo "Spice Villa's Kitchen running at http://localhost:${PORT:-8000}"
while true; do
  .venv/bin/python app.py
  code=$?
  echo "App stopped (exit $code). Restarting in 3 seconds... (Ctrl+C to stop for real)"
  sleep 3
done
