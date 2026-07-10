# signal — a traffic light for Claude Code and Cursor

**The problem:** when Claude Code or Cursor agents are working, you have to keep
watching the terminal or editor to know if they're still busy, stuck waiting for
permission, or done. That gets worse with several sessions at once.

**signal** shows each session's state as a color in the corner of your screen,
so you can work on something else and just glance over: amber = working, red =
needs you, green = done. You only switch back when a light says it's time.

A small always-on-top indicator pinned to the top-right of your Mac screen that
shows, **per agent session**, what each one is doing right now:

| Light | Meaning |
|-------|---------|
| 🟡 **amber** (steady) | Agent is working / processing |
| 🔴 **red** (blinking) | Agent needs permission |
| 🟢 **green** (blinking) | Agent just finished — response is ready |
| 🟢 **green** (steady) | Idle, waiting for your next input |

Each running session gets its own row, labeled by its project folder (● = Claude,
◇ = Cursor), so when you're juggling several sessions you can glance at the
corner and see which one needs you. The panel never steals focus.

> **Requirements:** macOS · Python 3 (the system `/usr/bin/python3` is fine — `install.sh` builds the venv).

## How it works

Both Claude Code and Cursor [hooks](https://code.claude.com/docs/en/hooks) fire
on lifecycle events. A tiny hook script writes a per-session state file; a
floating PyObjC panel watches those files and draws the lights.

```
Claude / Cursor session ─(hook)→ signal_hook.py → ~/.claude/signal/sessions/<host>_<id>.json
                                                              │ (polled 4×/sec)
                                                              ▼
                                                      signal_app.py (floating panel)
```

| Hook event | Light |
|---|---|
| `SessionStart` / `sessionStart` | dim (idle) |
| `UserPromptSubmit` / `beforeSubmitPrompt`, `PreToolUse` / `preToolUse`, `PostToolUse` / `postToolUse` | amber |
| `Notification` (Claude) / `beforeShellExecution` / `beforeMCPExecution` (Cursor) | red |
| `Stop` / `stop` (completed) | green |
| `Stop` / `stop` (aborted) / `SessionEnd` / `sessionEnd` | row removed |

## Install

```bash
bash install.sh
```

This creates `~/.claude/signal/sessions/`, builds a `.venv` with pyobjc, and
**merges** hooks into both `~/.claude/settings.json` (Claude Code) and
`~/.cursor/hooks.json` (Cursor). Existing hooks such as the `rtk` Bash hook are
preserved; timestamped backups are made first.

Hooks take effect for **new** sessions started afterward (restart Cursor if its
hooks were just installed).

## Run

Once installed, the indicator **starts itself**: the `SessionStart` hook
launches the floating panel automatically the first time you start any Claude
Code session, so there's nothing to run by hand. The launch is detached and
guarded — it never spawns a second copy and never blocks the session.

To opt out of auto-start, set `SIGNAL_NO_AUTOLAUNCH=1` in your environment.

You can also start it manually any time:

```bash
open start.command        # or double-click start.command in Finder
```

The app launches **detached**, so you can safely close the terminal/window it
opened — the indicator keeps running. To quit it, use the hover **✕** button on
the panel, double-click **`stop.command`**, or run `pkill -f signal_app.py`.
(If you quit it mid-session, it reappears on the next session start.)

Optional alias (add to `~/.zshrc`):

```bash
alias claude-signal='~/signal/.venv/bin/python ~/signal/signal_app.py >/dev/null 2>&1 &'
```

The window is draggable (click-and-drag the background) if you want to nudge it.
Hover to reveal, top-right, the app **✕** (quit), **–** (minimize), and a
**⋮⋮ orientation** toggle. Each session row reveals, on hover, a per-row **✕**
(top-right) to dismiss that light and a **✎** pencil (next to the name) to rename it.

### Rename a session

Each session is labeled by its project folder by default. Hover a row and click
the **✎** pencil to give it a custom name (e.g. "Payments API" instead of
`api-gw`) — handy when several sessions share a folder name or the folder name
isn't descriptive. The name is keyed to that session and saved in
`~/.claude/signal/config.json`; clearing the dialog reverts to the folder name.

### Orientation

By default each session is a **vertical** traffic light (lamps stacked). Click
the orientation toggle to switch to a **horizontal** layout — the three lamps sit
in a row, so each session is shorter and more fit in less space. The choice is
saved to `~/.claude/signal/config.json` and restored on the next launch.

### Click to jump to a session

Click a session's light to jump straight to where it's running:

- **Apple Terminal** — selects the exact tab via tty (AppleScript).
- **iTerm2** — focuses the session via `ITERM_SESSION_ID`.
- **Cursor / VS Code integrated terminal** — reuses the IDE window for that
  project (`cursor -r <cwd>` or `code -r <cwd>`).
- **Cursor agent sessions** — opens or focuses Cursor for the workspace.
- **Fallback** — opens iTerm or Terminal at the project path (never Finder).

### Notch mode (dynamic island)

On a notched MacBook, signal can live **in the notch** instead of the top-right
corner — a black surface flush against the notch that shows a flowing,
DNA-like sine wave (a bright strand + a faded strand + faint rungs) instead of
lamps. It's designed to be ambient, not distracting:

- **At rest** it's a thin wave in the chin just below the notch. The wave
  **flows only while a session is active** (colored amber/green/red by the most
  urgent session) and goes still when everything's idle.
- **Needs permission** → the chin drops a little and the wave turns red with a
  small periodic *bounce* — a nudge, not a popup.
- **Hover** → it expands into per-session rows: a flowing wave with the session
  name in front, plus the ✎ rename / ✕ dismiss controls and click-to-jump.

The classic lamp panel is the **default**. Notch mode is opt-in: switch to it
(and back) with the hover toggle — a notch button in the classic panel's hover
controls, or the mini-lamp button on the island. The choice is saved to
`~/.claude/signal/config.json` (`"mode"`). Notch mode works on **any Mac**: it
uses the real notch when there is one, otherwise a synthetic notch at the
top-center of the screen. Set `SIGNAL_NO_NOTCH=1` to disable notch mode entirely.

## Test without a real session

```bash
echo '{"session_id":"t1","cwd":"/Users/me/api-gw","hook_event_name":"Stop"}' \
  | /usr/bin/python3 signal_hook.py green
```

Repeat with `amber` (steady), `red` (blinks), and a second `session_id` to see
stacked rows. Run with `end` to remove a row.

## Uninstall

```bash
bash uninstall.sh
```

This stops the indicator, removes `signal_hook.py` entries from both
`~/.claude/settings.json` and `~/.cursor/hooks.json` (other hooks such as `rtk`
are preserved), deletes `~/.claude/signal` (session state and UI config), and
leaves timestamped `.bak.*` copies of the hook files before editing them.

The project folder itself is not deleted — remove your clone manually if you
no longer need the source. To reinstall later, run `bash install.sh` again.

## Files

- `signal_hook.py` — dependency-free hook entrypoint (system python3)
- `signal_app.py` — floating PyObjC traffic-light UI
- `install.sh` — venv + idempotent hook merge
- `uninstall.sh` — stop app, remove hooks, clear state
- `start.command` — manual launcher
- `stop.command` — quit the indicator
