#!/usr/bin/env bash
# Launcher for the signal traffic-light indicator.
#
# Detaches the app from this terminal so it keeps running after you close
# the window (double-clicking a .command opens a Terminal window; without
# this the app would die when that window closes).
cd "$(dirname "$0")" || exit 1

if [ ! -x ".venv/bin/python" ]; then
  echo "Missing venv — run: bash install.sh"
  exit 1
fi

if pgrep -f "[s]ignal_app.py" >/dev/null 2>&1; then
  echo "signal indicator is already running (pid $(pgrep -f '[s]ignal_app.py' | head -1))."
  exit 0
fi

nohup .venv/bin/python signal_app.py >>/tmp/claude-signal.log 2>&1 &
pid=$!
disown -h "$pid" 2>/dev/null || disown "$pid" 2>/dev/null || true
sleep 0.5

if kill -0 "$pid" 2>/dev/null; then
  echo "signal indicator started (pid $pid) — you can close this window safely."
  echo "Log: /tmp/claude-signal.log"
else
  echo "signal indicator failed to start — see /tmp/claude-signal.log:"
  tail -20 /tmp/claude-signal.log 2>/dev/null
  exit 1
fi
