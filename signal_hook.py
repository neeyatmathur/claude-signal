#!/usr/bin/env python3
"""Hook entrypoint for the "signal" traffic-light indicator.

Works with both Claude Code (~/.claude/settings.json) and Cursor (~/.cursor/hooks.json).
Reads the hook JSON payload from stdin and writes a per-session state file that the
floating UI (signal_app.py) watches.

Usage:
    /usr/bin/python3 signal_hook.py <state>

where <state> is one of: idle | amber | red | green | ready | notify | end

Design notes:
- Dependency-free (stdlib only) so it runs under the system /usr/bin/python3
  with zero setup — hooks must never need a venv.
- Never raises: any failure is swallowed and we always exit 0, so a broken
  indicator can never disrupt an agent session.
- Writes are atomic (temp file + os.replace) so the UI never reads a
  half-written file.
"""

import json
import os
import re
import subprocess
import sys
import time

# State files live outside the project repo, user-global and untracked.
STATE_DIR = os.path.expanduser("~/.claude/signal/sessions")

# Cursor lifecycle events (camelCase) vs Claude (PascalCase).
_CURSOR_EVENTS = {
    "sessionstart",
    "sessionend",
    "beforesubmitprompt",
    "pretooluse",
    "posttooluse",
    "posttoolusefailure",
    "beforeshellexecution",
    "aftershellexecution",
    "beforemcpexecution",
    "aftermcpexecution",
    "subagentstart",
    "subagentstop",
    "stop",
    "precompact",
    "afteragentresponse",
    "afteragentthought",
}


def main() -> None:
    state = sys.argv[1] if len(sys.argv) > 1 else "amber"

    # Read and parse the hook payload from stdin. Be lenient: if anything is
    # missing or malformed, fall back to sensible defaults rather than failing.
    raw = ""
    try:
        raw = sys.stdin.read()
    except Exception:
        pass

    payload = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}

    event = str(payload.get("hook_event_name") or "")
    host = _detect_host(payload, event)
    session_id = _session_id(payload)
    cwd = _cwd(payload)
    label = os.path.basename(cwd.rstrip("/")) or cwd

    # Terminal identity, so the UI can click-to-jump to this session's tab/IDE.
    # The hook itself has no controlling tty (hooks run detached), so we climb
    # the parent process chain to the terminal-attached process and use its tty.
    term_program = os.environ.get("TERM_PROGRAM") or ""
    term_session_id = os.environ.get("TERM_SESSION_ID") or ""
    iterm_session_id = os.environ.get("ITERM_SESSION_ID") or ""
    tty = _terminal_tty()

    state = _normalize_state(state, event, payload, host)

    # On session start, make sure the floating panel is running so the
    # indicator appears automatically — no manual `start.command`.
    if event.lower() in ("sessionstart",) or state == "idle":
        _maybe_launch_app()

    os.makedirs(STATE_DIR, exist_ok=True)
    target = os.path.join(STATE_DIR, _safe_name(host, session_id) + ".json")

    # SessionEnd / aborted stop removes the row entirely.
    if state == "end":
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
        _remove_legacy(session_id, target)
        return

    record = {
        "state": state,
        "cwd": cwd,
        "label": label,
        "session_id": session_id,
        "host": host,
        "event": event,
        "ts": time.time(),
    }
    if term_program:
        record["term_program"] = term_program
    if term_session_id:
        record["term_session_id"] = term_session_id
    if iterm_session_id:
        record["iterm_session_id"] = iterm_session_id
    if tty:
        record["tty"] = tty
    if host == "cursor":
        roots = payload.get("workspace_roots")
        if isinstance(roots, list) and roots:
            record["workspace_roots"] = roots

    tmp = target + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(record, fh)
    os.replace(tmp, target)

    _remove_legacy(session_id, target)


def _detect_host(payload, event):
    """Return 'cursor' or 'claude' based on the hook payload shape."""
    if payload.get("cursor_version"):
        return "cursor"
    if payload.get("conversation_id") and not payload.get("session_id"):
        return "cursor"
    # Event-name fallback only when no Claude session_id is present. Claude
    # events are PascalCase (SessionStart) and Cursor's are camelCase
    # (sessionStart); .lower() collapses that distinction, so without this
    # guard most Claude events would be misclassified as cursor.
    if not payload.get("session_id") and event.lower() in _CURSOR_EVENTS:
        return "cursor"
    return "claude"


def _session_id(payload):
    """Stable per-session id across both hosts."""
    return str(
        payload.get("conversation_id")
        or payload.get("session_id")
        or "unknown"
    )


def _cwd(payload):
    """Best-effort working directory / workspace root."""
    if payload.get("cwd"):
        return str(payload["cwd"])
    roots = payload.get("workspace_roots")
    if isinstance(roots, list) and roots:
        return str(roots[0])
    return os.getcwd()


def _normalize_state(state, event, payload, host):
    """Map host-specific lifecycle events to the shared light states."""
    event_l = event.lower()

    # Claude Notification: permission vs idle prompt.
    if event == "Notification" or state == "notify":
        if host == "cursor":
            failure = str(payload.get("failure_type") or "").lower()
            if failure == "permission_denied":
                return "red"
            return "amber"
        msg = str(payload.get("message") or "").lower()
        needs_permission = any(
            kw in msg
            for kw in ("permission", "approve", "wants to", "allow", "grant", "needs your")
        )
        return "red" if needs_permission else "ready"

    # Cursor stop: completed -> green blink; aborted -> remove session.
    if event_l == "stop" or state == "green":
        status = str(payload.get("status") or "").lower()
        if status == "aborted":
            return "end"
        return "green"

    # Cursor sessionEnd: always remove the row.
    if event_l == "sessionend" or state == "end":
        reason = str(payload.get("reason") or "").lower()
        if reason in ("aborted", "user_close", "window_close", "error"):
            return "end"
        if host == "cursor":
            return "end"
        return "end"

    # Cursor permission gates fire right before a prompt may appear.
    if event_l in ("beforeshellexecution", "beforemcpexecution"):
        return "red"

    # Subagent finished — parent may still be running; flash green briefly.
    if event_l == "subagentstop":
        return "green"

    return state


def _safe_name(host, session_id):
    """Make a host+session id safe to use as a filename."""
    prefix = host if host in ("claude", "cursor") else "unknown"
    sid = "".join(c if (c.isalnum() or c in "-_") else "_" for c in session_id)[:96]
    return f"{prefix}_{sid}"


def _remove_legacy(session_id, target):
    """Delete state files from formats that predate the current host-prefix
    scheme, so upgrading users don't accumulate ghost rows.

    Two older layouts existed:
      - "<session_id>.json"          (bare, earliest)
      - "unknown_<session_id>.json"  (pre-dual-host _safe_name)
    Never touch `target` (the file we just wrote/removed for this session).
    """
    sid = "".join(c if (c.isalnum() or c in "-_") else "_" for c in session_id)[:96]
    for name in (sid + ".json", _safe_name("", session_id) + ".json"):
        path = os.path.join(STATE_DIR, name)
        if path == target:
            continue
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _maybe_launch_app():
    """Launch the floating panel if it isn't already running.

    Called on SessionStart so the indicator auto-appears with any agent
    session. Idempotent (pgrep guard) and fully detached (new session, no
    controlling tty) so it survives this hook process exiting. Never raises.

    Opt out by setting SIGNAL_NO_AUTOLAUNCH=1 in the environment.
    """
    if os.environ.get("SIGNAL_NO_AUTOLAUNCH"):
        return
    try:
        repo = os.path.dirname(os.path.abspath(__file__))
        app = os.path.join(repo, "signal_app.py")
        python = os.path.join(repo, ".venv", "bin", "python")
        if not (os.path.exists(app) and os.path.exists(python)):
            return

        # Already running? Don't spawn a second copy.
        found = subprocess.run(
            ["pgrep", "-f", "signal_app.py"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if found.returncode == 0 and found.stdout.strip():
            return

        log = open("/tmp/claude-signal.log", "ab")
        subprocess.Popen(
            [python, app],
            stdout=log,
            stderr=log,
            stdin=subprocess.DEVNULL,
            cwd=repo,
            start_new_session=True,  # detach: survives hook exit, no SIGHUP
        )
    except Exception:
        pass


_TTY_RE = re.compile(r"^ttys[0-9]+$")


def _ps(field, pid):
    """Read a single ps field for a pid, e.g. 'tty=' or 'ppid='."""
    out = subprocess.run(
        ["ps", "-o", field, "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=2,
    )
    return out.stdout.strip()


def _terminal_tty():
    """Climb the parent process chain to find the terminal's tty.

    Hooks run without a controlling terminal, so we walk up from our parent
    until we hit a real ttys device. Returns '/dev/ttysNNN' or None.
    """
    try:
        pid = os.getppid()
        for _ in range(24):
            if pid <= 1:
                break
            tty = _ps("tty=", pid)
            if _TTY_RE.match(tty):
                return "/dev/" + tty
            ppid = _ps("ppid=", pid)
            pid = int(ppid) if ppid.isdigit() else 0
    except Exception:
        pass
    return None


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A hook must never break the session. Stay silent, exit clean.
        pass
    sys.exit(0)
