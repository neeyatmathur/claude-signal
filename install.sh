#!/usr/bin/env bash
#
# Installer for the "signal" traffic-light indicator.
#
#   1. creates the runtime state dir (~/.claude/signal/sessions)
#   2. builds a venv and installs pyobjc (for the GUI only)
#   3. merges hooks into ~/.claude/settings.json (Claude Code)
#   4. merges hooks into ~/.cursor/hooks.json (Cursor)
#
# Re-runnable: hook merges are idempotent and self-updating.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
CLAUDE_SETTINGS="$HOME/.claude/settings.json"
CURSOR_HOOKS="$HOME/.cursor/hooks.json"
STATE_DIR="$HOME/.claude/signal/sessions"

echo "==> signal installer"
echo "    project: $PROJECT_DIR"

# 1. State directory ---------------------------------------------------------
mkdir -p "$STATE_DIR"
echo "==> state dir ready: $STATE_DIR"

# 2. venv + pyobjc (GUI only; the hook uses system /usr/bin/python3) ---------
if [ ! -d "$PROJECT_DIR/.venv" ]; then
  echo "==> creating venv"
  python3 -m venv "$PROJECT_DIR/.venv"
fi
echo "==> installing pyobjc (this can take a moment)"
"$PROJECT_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$PROJECT_DIR/.venv/bin/pip" install --quiet -r "$PROJECT_DIR/requirements.txt"

# 3. Make scripts executable -------------------------------------------------
chmod +x "$PROJECT_DIR/signal_hook.py" "$PROJECT_DIR/start.command" "$PROJECT_DIR/stop.command" "$PROJECT_DIR/uninstall.sh" 2>/dev/null || true

# 4. Merge hooks -------------------------------------------------------------
PROJECT_DIR="$PROJECT_DIR" \
CLAUDE_SETTINGS="$CLAUDE_SETTINGS" \
CURSOR_HOOKS="$CURSOR_HOOKS" \
/usr/bin/python3 <<'PYEOF'
import json
import os
import shlex
import shutil
import time

project_dir = os.environ["PROJECT_DIR"]
claude_settings = os.environ["CLAUDE_SETTINGS"]
cursor_hooks = os.environ["CURSOR_HOOKS"]
# Quote the path: install dirs with spaces (e.g. "Claude code projects")
# would otherwise split into multiple args and break every hook.
base_cmd = "/usr/bin/python3 {}".format(
    shlex.quote(os.path.join(project_dir, "signal_hook.py"))
)

# --- Claude Code hooks (PascalCase events) ----------------------------------
CLAUDE_EVENTS = {
    "SessionStart":     ("",  "idle"),
    "UserPromptSubmit": ("",  "amber"),
    "PreToolUse":       ("*", "amber"),
    "PostToolUse":      ("*", "amber"),
    "Notification":     ("",  "notify"),
    "Stop":             ("",  "green"),
    "SessionEnd":       ("",  "end"),
}

if os.path.exists(claude_settings):
    with open(claude_settings) as fh:
        settings = json.load(fh)
    backup = "{}.bak.{}".format(claude_settings, int(time.time()))
    shutil.copy2(claude_settings, backup)
    print("==> backed up Claude settings to {}".format(backup))
else:
    os.makedirs(os.path.dirname(claude_settings), exist_ok=True)
    settings = {}

hooks = settings.setdefault("hooks", {})

for event, (matcher, state) in CLAUDE_EVENTS.items():
    arr = hooks.get(event, [])
    if not isinstance(arr, list):
        arr = []

    # Strip any previously-installed signal groups (re-runs update cleanly),
    # while preserving every other hook (e.g. rtk's Bash hook).
    cleaned = []
    for group in arr:
        ghooks = [
            h for h in group.get("hooks", [])
            if "signal_hook.py" not in (h.get("command") or "")
        ]
        if ghooks:
            group["hooks"] = ghooks
            cleaned.append(group)

    cleaned.append({
        "matcher": matcher,
        "hooks": [{"type": "command", "command": "{} {}".format(base_cmd, state)}],
    })
    hooks[event] = cleaned

with open(claude_settings, "w") as fh:
    json.dump(settings, fh, indent=2)
    fh.write("\n")

print("==> Claude hooks merged into {}".format(claude_settings))

# --- Cursor hooks (camelCase events) ----------------------------------------
CURSOR_EVENTS = {
    "sessionStart":         "idle",
    "sessionEnd":           "end",
    "beforeSubmitPrompt":   "amber",
    "preToolUse":           "amber",
    "postToolUse":          "amber",
    "postToolUseFailure":   "notify",
    "stop":                 "green",
    "beforeShellExecution": "red",
    "beforeMCPExecution":   "red",
    "subagentStart":        "amber",
    "subagentStop":         "green",
}

if os.path.exists(cursor_hooks):
    with open(cursor_hooks) as fh:
        cursor = json.load(fh)
    backup = "{}.bak.{}".format(cursor_hooks, int(time.time()))
    shutil.copy2(cursor_hooks, backup)
    print("==> backed up Cursor hooks to {}".format(backup))
else:
    os.makedirs(os.path.dirname(cursor_hooks), exist_ok=True)
    cursor = {"version": 1, "hooks": {}}

cursor.setdefault("version", 1)
chooks = cursor.setdefault("hooks", {})

for event, state in CURSOR_EVENTS.items():
    arr = chooks.get(event, [])
    if not isinstance(arr, list):
        arr = []

    # Keep non-signal hooks; replace any previous signal entries.
    kept = [
        h for h in arr
        if "signal_hook.py" not in (h.get("command") or "")
    ]
    kept.append({"command": "{} {}".format(base_cmd, state)})
    chooks[event] = kept

with open(cursor_hooks, "w") as fh:
    json.dump(cursor, fh, indent=2)
    fh.write("\n")

print("==> Cursor hooks merged into {}".format(cursor_hooks))
PYEOF

echo ""
echo "==> Done. Start the indicator with:"
echo "      open \"$PROJECT_DIR/start.command\"     (or double-click it in Finder)"
echo ""
echo "    Optional alias (add to ~/.zshrc):"
echo "      alias claude-signal='\"$PROJECT_DIR/.venv/bin/python\" \"$PROJECT_DIR/signal_app.py\" >/dev/null 2>&1 &'"
echo ""
echo "    Hooks apply to NEW sessions started after this point:"
echo "      - Claude Code: ~/.claude/settings.json"
echo "      - Cursor:      ~/.cursor/hooks.json"
