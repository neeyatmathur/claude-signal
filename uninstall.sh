#!/usr/bin/env bash
#
# Uninstaller for the "signal" traffic-light indicator.
#
#   1. stops the floating panel (signal_app.py) if running
#   2. removes signal hooks from ~/.claude/settings.json (Claude Code)
#   3. removes signal hooks from ~/.cursor/hooks.json (Cursor)
#   4. removes ~/.claude/signal (session state + UI config)
#
# Re-runnable: safe to run even if signal was never installed or is partially
# removed. Other hooks (e.g. rtk) are preserved. Timestamped backups are made
# before editing hook config files.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
CLAUDE_SETTINGS="$HOME/.claude/settings.json"
CURSOR_HOOKS="$HOME/.cursor/hooks.json"
STATE_DIR="$HOME/.claude/signal"

echo "==> signal uninstaller"
echo "    project: $PROJECT_DIR"

# 1. Stop the indicator ------------------------------------------------------
if pgrep -f "signal_app.py" >/dev/null 2>&1; then
  pkill -f "signal_app.py" || true
  echo "==> stopped signal indicator"
else
  echo "==> signal indicator was not running"
fi

# 2. Remove hooks ------------------------------------------------------------
CLAUDE_SETTINGS="$CLAUDE_SETTINGS" \
CURSOR_HOOKS="$CURSOR_HOOKS" \
/usr/bin/python3 <<'PYEOF'
import json
import os
import shutil
import time

claude_settings = os.environ["CLAUDE_SETTINGS"]
cursor_hooks = os.environ["CURSOR_HOOKS"]


def strip_signal_command(cmd):
    return cmd and "signal_hook.py" in cmd


# --- Claude Code hooks (grouped: event -> [{matcher, hooks: [...]}]) --------
if os.path.exists(claude_settings):
    with open(claude_settings) as fh:
        settings = json.load(fh)
    backup = "{}.bak.{}".format(claude_settings, int(time.time()))
    shutil.copy2(claude_settings, backup)
    print("==> backed up Claude settings to {}".format(backup))

    hooks = settings.get("hooks")
    if isinstance(hooks, dict):
        for event in list(hooks.keys()):
            arr = hooks.get(event, [])
            if not isinstance(arr, list):
                continue
            cleaned = []
            for group in arr:
                if not isinstance(group, dict):
                    continue
                ghooks = [
                    h for h in group.get("hooks", [])
                    if not strip_signal_command(h.get("command") or "")
                ]
                if ghooks:
                    group["hooks"] = ghooks
                    cleaned.append(group)
            if cleaned:
                hooks[event] = cleaned
            else:
                del hooks[event]
        if not hooks:
            settings.pop("hooks", None)

    with open(claude_settings, "w") as fh:
        json.dump(settings, fh, indent=2)
        fh.write("\n")
    print("==> removed signal hooks from {}".format(claude_settings))
else:
    print("==> no Claude settings at {} (skipped)".format(claude_settings))

# --- Cursor hooks (flat: event -> [{command: ...}, ...]) --------------------
if os.path.exists(cursor_hooks):
    with open(cursor_hooks) as fh:
        cursor = json.load(fh)
    backup = "{}.bak.{}".format(cursor_hooks, int(time.time()))
    shutil.copy2(cursor_hooks, backup)
    print("==> backed up Cursor hooks to {}".format(backup))

    chooks = cursor.get("hooks")
    if isinstance(chooks, dict):
        for event in list(chooks.keys()):
            arr = chooks.get(event, [])
            if not isinstance(arr, list):
                continue
            kept = [
                h for h in arr
                if isinstance(h, dict)
                and not strip_signal_command(h.get("command") or "")
            ]
            if kept:
                chooks[event] = kept
            else:
                del chooks[event]
        if not chooks:
            cursor.pop("hooks", None)

    with open(cursor_hooks, "w") as fh:
        json.dump(cursor, fh, indent=2)
        fh.write("\n")
    print("==> removed signal hooks from {}".format(cursor_hooks))
else:
    print("==> no Cursor hooks at {} (skipped)".format(cursor_hooks))
PYEOF

# 3. Remove runtime state ----------------------------------------------------
if [ -d "$STATE_DIR" ]; then
  rm -rf "$STATE_DIR"
  echo "==> removed $STATE_DIR"
else
  echo "==> no state dir at $STATE_DIR (skipped)"
fi

echo ""
echo "==> Done. signal is uninstalled."
echo ""
echo "    Hook changes apply to NEW sessions (restart Cursor if it was open)."
echo "    To reinstall: bash \"$PROJECT_DIR/install.sh\""
echo ""
echo "    This script does not delete the project folder:"
echo "      $PROJECT_DIR"
echo "    Remove it yourself if you no longer need the source."
