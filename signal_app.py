#!/usr/bin/env python3
"""Floating "traffic light" indicator for Claude Code and Cursor sessions.

Watches the per-session state files written by signal_hook.py and renders a
small always-on-top panel pinned to the top-right of the screen, with one
mini traffic light per active session:

    amber (steady)  -> Agent is working
    red   (blinks)  -> Agent needs permission / your attention
    green (blinks)  -> Agent finished, response is ready

The panel is a non-activating NSPanel, so it never steals focus from whatever
you are doing in other windows/tabs.

Requires pyobjc (see requirements.txt); run via start.command / the venv.
"""

import json
import math
import os
import re
import shutil
import subprocess
import time

import objc
from Cocoa import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSBezierPath,
    NSColor,
    NSEvent,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMakeRect,
    NSMakePoint,
    NSObject,
    NSPanel,
    NSPointInRect,
    NSScreen,
    NSStatusWindowLevel,
    NSString,
    NSTimer,
    NSTrackingActiveAlways,
    NSTrackingArea,
    NSTrackingInVisibleRect,
    NSTrackingMouseEnteredAndExited,
    NSView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
)
from PyObjCTools import AppHelper

STATE_DIR = os.path.expanduser("~/.claude/signal/sessions")
CONFIG_PATH = os.path.expanduser("~/.claude/signal/config.json")
STALE_SECONDS = 6 * 60 * 60  # drop sessions whose state hasn't updated in 6h
CURSOR_STALE_SECONDS = 45 * 60  # prune idle Cursor rows sooner (orphan cleanup)
# A "just finished" green (Stop) settles into a steady "ready" (your turn) after
# this long untouched. Driven here, by file age, so steady-green works even when
# the host doesn't emit the idle "waiting for your input" Notification — the
# Claude Code desktop app, unlike the terminal CLI, does not fire that event.
GREEN_SETTLE_SECONDS = 60

# Layout (points) — each session is drawn as a vertical traffic-light casing.
PAD = 12
HEADER_H = 18
LAMP_D = 14          # lamp diameter
LAMP_GAP = 5         # vertical gap between lamps
HOUSE_PAD = 6        # padding between casing edge and lamps
HOUSE_W = LAMP_D + 2 * HOUSE_PAD
HOUSE_H = 3 * LAMP_D + 2 * LAMP_GAP + 2 * HOUSE_PAD
LABEL_H = 14         # folder label sits directly below each casing
LABEL_PAD = 3
ROW_GAP = 14         # vertical gap between sessions
ROW_H = HOUSE_H + LABEL_PAD + LABEL_H + ROW_GAP
WIDTH = 112

# Horizontal orientation: the casing is rotated so the 3 lamps sit in a row,
# making each session much shorter. Lamps stay in red→amber→green order (now
# left→right). Sessions still stack vertically, label centered below each pill.
HOUSE_W_H = 3 * LAMP_D + 2 * LAMP_GAP + 2 * HOUSE_PAD   # wide pill
HOUSE_H_H = LAMP_D + 2 * HOUSE_PAD                       # short pill
ROW_H_H = HOUSE_H_H + LABEL_PAD + LABEL_H + ROW_GAP
WIDTH_H = 132        # a touch wider to give folder labels room

COLLAPSED_H = HEADER_H + 2 * PAD
SCREEN_MARGIN = 12
BTN_D = 12           # app close / minimize button diameter
ROW_BTN_D = 11       # per-session dismiss (✕) button diameter

# Notch "dynamic island" mode: a black surface flush against the notch that
# merges with it and shows a flowing DNA-like sine wave (bright + faded strands
# with faint rungs). At rest it's a thin wave in the chin under the notch; on
# hover it expands into per-session rows (wave + name). Only used when the main
# display has a notch (see detect_notch); classic top-right panel is fallback.
ISLAND_CHIN = 15      # compact: wave-strip height hanging below the notch
ISLAND_DROP = 9       # extra downward drop when a session needs permission
ISLAND_CORNER = 12    # bottom corner radius of the island body
ISLAND_EXP_W = 300    # expanded width
ISLAND_ROW_H = 34     # expanded per-session row height
ISLAND_TOPGAP = 8     # gap below the notch before the first expanded row
ISLAND_BOT_PAD = 12   # padding below the last expanded row
ISLAND_PADX = 16      # left/right inset for expanded content
ISLAND_WAVE_W = 150   # width of the per-row wave in the expanded view
ISLAND_WAVE_AMP = 4.0 # compact wave amplitude (points)
BOUNCE_AMP = 3.0      # red-state "little bounce" hop height (points)

POLL_INTERVAL = 0.25
BLINK_INTERVAL = 0.5
ANIM_INTERVAL = 0.04  # ~25fps wave animation (only redraws when active/hover)
WAVE_SPEED = 0.12     # phase advance per frame — flows forward, gently

# Colors
def _rgb(r, g, b, a=1.0):
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, a)


RED = _rgb(0.93, 0.21, 0.21)
AMBER = _rgb(1.0, 0.68, 0.0)
GREEN = _rgb(0.22, 0.80, 0.36)
DIM = _rgb(1.0, 1.0, 1.0, 0.10)
BG = _rgb(0.10, 0.10, 0.12, 0.80)
HOUSING = _rgb(0.0, 0.0, 0.0, 0.92)       # the black traffic-light casing
BORDER = _rgb(1.0, 1.0, 1.0, 0.22)         # subtle casing edge
TEXT = _rgb(1.0, 1.0, 1.0, 0.92)
HEADER_TEXT = _rgb(1.0, 1.0, 1.0, 0.45)
ISLAND_BLACK = _rgb(0.0, 0.0, 0.0, 1.0)    # solid, to merge with the notch
IDLE_WAVE = _rgb(0.55, 0.60, 0.75)         # calm neutral wave when nothing runs

# Wave color per state (mirrors the lamp colors; ready settles on green).
WAVE_COLOR = {"red": RED, "amber": AMBER, "green": GREEN, "ready": GREEN, "idle": IDLE_WAVE}

# (state -> which of the three lamps is the active one)
ORDER = ["red", "amber", "green"]
LAMP_COLOR = {"red": RED, "amber": AMBER, "green": GREEN}
# Which lamp each state lights, and whether it's steady (vs blinking).
STATE_LAMP = {"red": "red", "amber": "amber", "green": "green", "ready": "green"}
STEADY_STATES = {"amber", "ready"}  # lit but not blinking; red/green blink
URGENCY = {"red": 0, "amber": 1, "green": 2, "ready": 3, "idle": 4}

# A small cue when a session's status changes, keyed by the state it enters.
# "ready" (a settle of green) and "idle" stay silent — they aren't fresh events.
# If several sessions change in one poll, the most urgent new state wins so we
# play at most one sound. Disable via config {"sound": false} or SIGNAL_NO_SOUND.
SYSTEM_SOUNDS_DIR = "/System/Library/Sounds"
STATE_SOUND = {"red": "Funk", "green": "Glass", "amber": "Pop"}


def load_sessions():
    """Read all live session state files, newest-relevant first."""
    out = []
    now = time.time()
    # User-assigned names override the folder label (see _rename_session). The
    # hook rewrites `label` = folder on every event, so the custom name has to
    # live in config and be re-applied here, or it would get clobbered.
    custom_names = load_config().get("names")
    if not isinstance(custom_names, dict):
        custom_names = {}
    try:
        names = os.listdir(STATE_DIR)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(STATE_DIR, name)
        try:
            with open(path) as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        age = now - float(rec.get("ts", 0))
        host = str(rec.get("host") or "claude")
        state = rec.get("state", "idle")
        stale_limit = STALE_SECONDS
        if host == "cursor" and state in ("idle", "ready"):
            stale_limit = CURSOR_STALE_SECONDS
        if age > stale_limit:
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        # Promote a long-settled "just finished" green to steady "ready".
        if state == "green" and age > GREEN_SETTLE_SECONDS:
            rec["state"] = "ready"
        rec["_file"] = path  # so a per-row close button can remove it
        rec["folder"] = rec.get("label")  # keep the original folder name
        sid = str(rec.get("session_id") or "")
        if custom_names.get(sid):
            rec["label"] = custom_names[sid]
        out.append(rec)
    out.sort(key=lambda r: (URGENCY.get(r.get("state"), 4), r.get("label", "")))
    return out


def _header_text(sessions):
    """Panel header reflecting which hosts are active."""
    hosts = {str(r.get("host") or "claude") for r in sessions}
    if hosts == {"cursor"}:
        return "CURSOR"
    if hosts == {"claude"}:
        return "CLAUDE"
    if len(hosts) > 1:
        return "SIGNAL"
    return "SIGNAL"


def load_config():
    """Read the persisted UI config (orientation, etc). Never raises."""
    try:
        with open(CONFIG_PATH) as fh:
            cfg = json.load(fh)
        if isinstance(cfg, dict):
            return cfg
    except (OSError, ValueError):
        pass
    return {}


def save_config(cfg):
    """Atomically persist the UI config. Errors are swallowed."""
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(cfg, fh)
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass


def detect_notch():
    """Return (x, y, w, h) of the notch on the main display, or None.

    x/y is the bottom-left of the notch rect in screen coordinates; it sits
    flush at the top-center of a built-in notched display. Returns None on
    external monitors / older Macs (no notch), so callers fall back to the
    classic top-right panel. Never raises.
    """
    try:
        s = NSScreen.mainScreen()
        if s is None:
            return None
        insets = s.safeAreaInsets()
        if insets.top <= 0:
            return None  # no notch on this display
        f = s.frame()
        left = s.auxiliaryTopLeftArea()
        right = s.auxiliaryTopRightArea()
        notch_w = f.size.width - left.size.width - right.size.width
        if notch_w <= 0:
            return None
        x = f.origin.x + left.size.width
        h = insets.top
        y = f.origin.y + f.size.height - h
        return (x, y, notch_w, h)
    except Exception:
        return None


def synthetic_notch():
    """A faux notch centered at the top of the main display, for Macs without a
    real one. Height = the menu-bar band, so the island reads as a notch tab.
    Lets signal (wave) mode be the default everywhere. None if no screen."""
    try:
        s = NSScreen.mainScreen()
        if s is None:
            return None
        f = s.frame()
        vf = s.visibleFrame()
        menubar = (f.origin.y + f.size.height) - (vf.origin.y + vf.size.height)
        h = menubar if menubar > 0 else 24.0
        w = 185.0
        x = f.origin.x + (f.size.width - w) / 2.0
        y = f.origin.y + f.size.height - h
        return (x, y, w, h)
    except Exception:
        return None


class SignalView(NSView):
    def initWithFrame_(self, frame):
        self = objc.super(SignalView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.sessions = []
        self.blink_on = True
        self.hover = False
        self.collapsed = False
        self.orientation = "vertical"   # controller overrides from config
        self.controller = None
        # Notch/island mode (set by the controller when a notch is present).
        self.island = False
        self.has_notch = False   # notch exists (enables the mode-toggle button)
        self.expanded = False
        self.notch_w = 0.0
        self.notch_h = 0.0
        return self

    def isOpaque(self):
        return False

    def acceptsFirstMouse_(self, event):
        return True

    # --- hover tracking (reveals the close/minimize buttons) -------------
    def updateTrackingAreas(self):
        for area in list(self.trackingAreas()):
            self.removeTrackingArea_(area)
        opts = (
            NSTrackingMouseEnteredAndExited
            | NSTrackingActiveAlways
            | NSTrackingInVisibleRect
        )
        area = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), opts, self, None
        )
        self.addTrackingArea_(area)

    def mouseEntered_(self, event):
        self.hover = True
        if self.island and self.controller is not None:
            self.controller.recompute_island()  # snappy expand on entry
        self.setNeedsDisplay_(True)

    def mouseExited_(self, event):
        if self.island:
            # Island hover is owned by the controller's mouse-location poll:
            # tracking-area exits fire spuriously while the panel animates its
            # resize, which caused the open/close flicker. Ignore them here.
            return
        self.hover = False
        self.setNeedsDisplay_(True)

    def mouseDown_(self, event):
        loc = self.convertPoint_fromView_(event.locationInWindow(), None)
        if self.island:
            self._handle_island_click(loc)
            return
        close_rect, mini_rect, orient_rect = self._button_rects()
        if NSPointInRect(loc, close_rect):
            NSApplication.sharedApplication().terminate_(None)
            return
        if NSPointInRect(loc, mini_rect):
            if self.controller is not None:
                self.controller.toggle_collapsed()
            return
        if NSPointInRect(loc, orient_rect):
            if self.controller is not None:
                self.controller.toggle_orientation()
            return
        if self.has_notch and NSPointInRect(loc, self._notch_button_rect()):
            if self.controller is not None:
                self.controller.set_mode("notch")
            return
        # Per-session dismiss: remove just that session's light.
        for brect, fpath in self._row_close_rects():
            if fpath and NSPointInRect(loc, brect):
                try:
                    os.remove(fpath)
                except OSError:
                    pass
                if self.controller is not None:
                    self.controller.onPoll_(None)  # refresh immediately
                return
        # Per-session rename: pencil opens a dialog to relabel this light.
        for brect, rrec in self._row_edit_rects():
            if NSPointInRect(loc, brect):
                self._rename_session(rrec)
                return
        # Click on a session's light -> jump to that terminal session.
        for srect, rec in self._session_rects():
            if NSPointInRect(loc, srect):
                self._jump_to_session(rec)
                return
        if self.collapsed and self.controller is not None:
            self.controller.toggle_collapsed()
            return
        # Otherwise let the window handle background dragging.
        objc.super(SignalView, self).mouseDown_(event)

    @objc.python_method
    def _button_rects(self):
        h = self.bounds().size.height
        w = self.bounds().size.width
        y = h - PAD - BTN_D + 1
        close_rect = NSMakeRect(w - PAD - BTN_D, y, BTN_D, BTN_D)
        mini_rect = NSMakeRect(w - PAD - 2 * BTN_D - 6, y, BTN_D, BTN_D)
        orient_rect = NSMakeRect(w - PAD - 3 * BTN_D - 12, y, BTN_D, BTN_D)
        return close_rect, mini_rect, orient_rect

    @objc.python_method
    def _notch_button_rect(self):
        """Classic-mode hover button (4th) to switch into notch/island mode."""
        h = self.bounds().size.height
        w = self.bounds().size.width
        y = h - PAD - BTN_D + 1
        return NSMakeRect(w - PAD - 4 * BTN_D - 18, y, BTN_D, BTN_D)

    @objc.python_method
    def _draw_button(self, rect, kind, d=BTN_D):
        # subtle circular background
        _rgb(1.0, 1.0, 1.0, 0.16).set()
        NSBezierPath.bezierPathWithOvalInRect_(rect).fill()
        if kind == "pencil":
            attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(d - 2),
                NSForegroundColorAttributeName: _rgb(1.0, 1.0, 1.0, 0.85),
            }
            glyph = NSString.stringWithString_("✎")
            sz = glyph.sizeWithAttributes_(attrs)
            px = rect.origin.x + (d - sz.width) / 2.0
            py = rect.origin.y + (d - sz.height) / 2.0
            glyph.drawAtPoint_withAttributes_(NSMakePoint(px, py), attrs)
            return
        if kind == "orient":
            # Three dots arranged in the orientation you'll switch TO.
            target_horizontal = self.orientation == "vertical"
            cx = rect.origin.x + d / 2.0
            cy = rect.origin.y + d / 2.0
            r = 1.3
            _rgb(1.0, 1.0, 1.0, 0.85).set()
            for o in (-3.5, 0.0, 3.5):
                px, py = (cx + o, cy) if target_horizontal else (cx, cy + o)
                dot = NSMakeRect(px - r, py - r, 2 * r, 2 * r)
                NSBezierPath.bezierPathWithOvalInRect_(dot).fill()
            return
        if kind == "lamp":
            # Mini traffic light (3 stacked dots) — switch to the lamp panel.
            cx = rect.origin.x + d / 2.0
            r = 1.4
            _rgb(1.0, 1.0, 1.0, 0.85).set()
            for o in (3.2, 0.0, -3.2):
                dot = NSMakeRect(cx - r, rect.origin.y + d / 2.0 + o - r, 2 * r, 2 * r)
                NSBezierPath.bezierPathWithOvalInRect_(dot).fill()
            return
        if kind == "notch":
            # A little notch tab — switch to the notch island.
            _rgb(1.0, 1.0, 1.0, 0.85).set()
            tab = NSMakeRect(rect.origin.x + 2, rect.origin.y + d / 2.0, d - 4, d / 2.0 - 1)
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(tab, 2.0, 2.0).fill()
            return
        line = NSBezierPath.bezierPath()
        line.setLineWidth_(1.4)
        inset = 3.5
        x0, y0 = rect.origin.x + inset, rect.origin.y + inset
        x1, y1 = rect.origin.x + d - inset, rect.origin.y + d - inset
        mid_y = rect.origin.y + d / 2.0
        if kind == "close":
            line.moveToPoint_(NSMakePoint(x0, y0))
            line.lineToPoint_(NSMakePoint(x1, y1))
            line.moveToPoint_(NSMakePoint(x0, y1))
            line.lineToPoint_(NSMakePoint(x1, y0))
        elif kind == "minus":
            line.moveToPoint_(NSMakePoint(x0, mid_y))
            line.lineToPoint_(NSMakePoint(x1, mid_y))
        else:  # plus (expand)
            mid_x = rect.origin.x + d / 2.0
            line.moveToPoint_(NSMakePoint(x0, mid_y))
            line.lineToPoint_(NSMakePoint(x1, mid_y))
            line.moveToPoint_(NSMakePoint(mid_x, y0))
            line.lineToPoint_(NSMakePoint(mid_x, y1))
        _rgb(1.0, 1.0, 1.0, 0.85).set()
        line.stroke()

    @objc.python_method
    def _row_h(self):
        return ROW_H_H if self.orientation == "horizontal" else ROW_H

    @objc.python_method
    def _casing_rect(self, i):
        """Bounding rect of row i's traffic-light casing, for this orientation."""
        b = self.bounds()
        content_top = b.size.height - PAD - HEADER_H
        house_top = content_top - i * self._row_h()
        if self.orientation == "horizontal":
            house_x = (b.size.width - HOUSE_W_H) / 2.0
            return NSMakeRect(house_x, house_top - HOUSE_H_H, HOUSE_W_H, HOUSE_H_H)
        house_x = (b.size.width - HOUSE_W) / 2.0
        return NSMakeRect(house_x, house_top - HOUSE_H, HOUSE_W, HOUSE_H)

    @objc.python_method
    def _row_close_rects(self):
        """(rect, file_path) for each session's per-row dismiss button."""
        rects = []
        if self.collapsed or not self.sessions:
            return rects
        b = self.bounds()
        for i, rec in enumerate(self.sessions):
            casing = self._casing_rect(i)
            top = casing.origin.y + casing.size.height
            rx = b.size.width - PAD - ROW_BTN_D
            ry = top - ROW_BTN_D
            rects.append((NSMakeRect(rx, ry, ROW_BTN_D, ROW_BTN_D), rec.get("_file")))
        return rects

    @objc.python_method
    def _label_display(self, rec):
        """The label string as drawn (truncated), so hit-tests match the text."""
        label = str(rec.get("label", "?"))
        host = str(rec.get("host") or "claude")
        prefix = "◇ " if host == "cursor" else "● "
        label = prefix + label
        if len(label) > 18:
            label = label[:17] + "…"
        return label

    @objc.python_method
    def _row_edit_rects(self):
        """(rect, record) for each session's per-row rename (pencil) button.

        Sits just past the right end of the (center-aligned) label, vertically
        centered on it. Clamped to stay inside the panel for long labels.
        """
        rects = []
        if self.collapsed or not self.sessions:
            return rects
        attrs = {NSFontAttributeName: NSFont.systemFontOfSize_(11)}
        w = self.bounds().size.width
        for i, rec in enumerate(self.sessions):
            casing = self._casing_rect(i)
            label = self._label_display(rec)
            size = NSString.stringWithString_(label).sizeWithAttributes_(attrs)
            label_right = (w + size.width) / 2.0
            label_cy = casing.origin.y - LABEL_PAD - 10
            bx = min(label_right + 3, w - ROW_BTN_D - 3)
            by = label_cy + (size.height - ROW_BTN_D) / 2.0
            rects.append((NSMakeRect(bx, by, ROW_BTN_D, ROW_BTN_D), rec))
        return rects

    @objc.python_method
    def _rename_session(self, rec):
        """Prompt for a custom label and persist it, keyed by session id.

        Uses an osascript dialog (same approach as click-to-jump) so we don't
        have to make this non-activating panel key just to capture text. An
        empty answer clears the override and reverts to the folder name.
        """
        sid = str(rec.get("session_id") or "")
        if not sid:
            return
        cur = str(rec.get("label") or "")
        esc = cur.replace("\\", "\\\\").replace('"', '\\"')
        script = (
            'display dialog "Rename this session" with title "Signal" '
            'default answer "%s" buttons {"Cancel", "Rename"} '
            'default button "Rename"' % esc
        )
        try:
            out = subprocess.run(
                ["osascript", "-e", script], capture_output=True, text=True
            )
        except OSError:
            return
        if out.returncode != 0:
            return  # cancelled
        marker = "text returned:"
        idx = out.stdout.find(marker)
        new = out.stdout[idx + len(marker):].strip() if idx >= 0 else ""

        cfg = load_config()
        names = cfg.get("names")
        if not isinstance(names, dict):
            names = {}
        if new:
            names[sid] = new
        else:
            names.pop(sid, None)  # empty -> back to folder name
        # Prune names for sessions that no longer exist, so config stays small.
        live = {str(r.get("session_id") or "") for r in load_sessions()}
        live.add(sid)
        names = {k: v for k, v in names.items() if k in live}
        cfg["names"] = names
        save_config(cfg)
        if self.controller is not None:
            self.controller.onPoll_(None)  # refresh immediately

    @objc.python_method
    def _session_rects(self):
        """(casing_rect, record) for each live session, for click-to-jump."""
        if self.collapsed or not self.sessions:
            return []
        return [(self._casing_rect(i), rec) for i, rec in enumerate(self.sessions)]

    @objc.python_method
    def _jump_to_session(self, rec):
        """Focus the terminal tab or IDE running this session (best-effort)."""
        host = str(rec.get("host") or "claude")
        cwd = str(rec.get("cwd") or "").strip()
        term = str(rec.get("term_program") or "")
        tty = self._normalize_tty(str(rec.get("tty") or ""))
        session_id = str(
            rec.get("iterm_session_id")
            or rec.get("term_session_id")
            or ""
        )

        if host == "cursor":
            if self._jump_cursor_ide(cwd):
                return

        if term == "Apple_Terminal" and tty:
            if self._jump_apple_terminal(tty):
                return

        if term in ("iTerm.app", "iTerm2") and session_id:
            if self._jump_iterm(session_id):
                return

        # Cursor and VS Code integrated terminals both report TERM_PROGRAM=vscode.
        if term == "vscode":
            prefer_cursor = host == "cursor" or bool(shutil.which("cursor"))
            if self._jump_vscode_family(cwd, prefer_cursor=prefer_cursor):
                return

        if term == "WarpTerminal" and cwd:
            if self._spawn(["open", "-a", "Warp", cwd]):
                return

        # tty without TERM_PROGRAM (some hosts omit it) — try Apple Terminal.
        if tty and self._jump_apple_terminal(tty):
            return

        # Generic fallbacks — never bare `open <dir>` (that opens Finder).
        if cwd:
            if self._jump_cursor_ide(cwd):
                return
            if self._jump_vscode_ide(cwd):
                return
            if self._jump_terminal_app(cwd):
                return

    @objc.python_method
    def _normalize_tty(self, tty):
        if not tty:
            return ""
        if tty.startswith("/dev/"):
            return tty
        if re.match(r"^ttys[0-9]+$", tty):
            return "/dev/" + tty
        return tty

    @objc.python_method
    def _jump_apple_terminal(self, tty):
        if not re.match(r"^/dev/ttys[0-9]+$", tty):
            return False
        # Find the tab by tty FIRST, then raise only that one window. We
        # deliberately don't `activate` up front: it would fire even when the
        # tty no longer matches any tab, raising Terminal for a dead session.
        # Making the matched window index 1 before activating is what keeps a
        # click focused on that one session instead of every window at once.
        #
        # Iterate windows BY INDEX with a per-window `try`: Terminal's AppleScript
        # window list contains un-scriptable phantom entries (native full-screen
        # windows add one), and `tabs of w` on those raises -1728. A bare
        # `repeat with w in windows` aborts the whole script there, so every tab
        # after the phantom became unreachable and clicking did nothing at all.
        script = (
            "on run argv\n"
            " set theTty to item 1 of argv\n"
            " set found to false\n"
            ' tell application "Terminal"\n'
            "  set winCount to count of windows\n"
            "  repeat with i from 1 to winCount\n"
            "   try\n"
            "    set w to window i\n"
            "    repeat with t in tabs of w\n"
            "     if (tty of t) is theTty then\n"
            "      set selected of t to true\n"
            "      try\n"
            "       set index of w to 1\n"
            "      end try\n"
            "      set found to true\n"
            "      exit repeat\n"
            "     end if\n"
            "    end repeat\n"
            "   end try\n"
            "   if found then exit repeat\n"
            "  end repeat\n"
            # `activate` (not System Events AXRaise) is what switches Spaces to a
            # native full-screen window; AXRaise targeted "window 1" of the AX
            # process, which is not reliably the matched window.
            "  if found then activate\n"
            " end tell\n"
            ' if not found then return "missing"\n'
            ' return "found"\n'
            "end run"
        )
        return self._run_jump_script(script, tty)

    @objc.python_method
    def _jump_iterm(self, session_id):
        if not session_id:
            return False
        # Same principle as Apple Terminal: locate the session first and only
        # bring its own window/tab forward, so a single click never raises every
        # iTerm window at once. The per-window `try` is there for the same reason
        # too — one un-scriptable window must not abort the search for the rest.
        script = (
            "on run argv\n"
            " set sessionId to item 1 of argv\n"
            " set target to missing value\n"
            ' tell application "iTerm"\n'
            "  set winCount to count of windows\n"
            "  repeat with i from 1 to winCount\n"
            "   try\n"
            "    set w to window i\n"
            "    repeat with t in tabs of w\n"
            "     repeat with s in sessions of t\n"
            "      if (id of s) is sessionId then\n"
            "       set target to w\n"
            "       select t\n"
            "       select s\n"
            "       exit repeat\n"
            "      end if\n"
            "     end repeat\n"
            "     if target is not missing value then exit repeat\n"
            "    end repeat\n"
            "   end try\n"
            "   if target is not missing value then exit repeat\n"
            "  end repeat\n"
            "  if target is not missing value then\n"
            "   try\n"
            "    select target\n"
            "   end try\n"
            "   activate\n"
            "  end if\n"
            " end tell\n"
            ' if target is missing value then return "missing"\n'
            ' return "found"\n'
            "end run"
        )
        return self._run_jump_script(script, session_id)

    @objc.python_method
    def _jump_cursor_ide(self, cwd):
        if cwd and shutil.which("cursor"):
            return self._spawn(["cursor", "-r", cwd])
        if cwd:
            return self._spawn(["open", "-a", "Cursor", cwd])
        return self._spawn(["open", "-a", "Cursor"])

    @objc.python_method
    def _jump_vscode_ide(self, cwd):
        if not cwd:
            return False
        if shutil.which("code"):
            return self._spawn(["code", "-r", cwd])
        return self._spawn(["open", "-a", "Visual Studio Code", cwd])

    @objc.python_method
    def _jump_vscode_family(self, cwd, prefer_cursor=True):
        if not cwd:
            return False
        if prefer_cursor:
            if shutil.which("cursor"):
                return self._spawn(["cursor", "-r", cwd])
            if self._spawn(["open", "-a", "Cursor", cwd]):
                return True
        return self._jump_vscode_ide(cwd)

    @objc.python_method
    def _jump_terminal_app(self, cwd):
        """Last-resort: open a real terminal app at the project, not Finder."""
        for app in ("iTerm", "Terminal"):
            if self._spawn(["open", "-a", app, cwd]):
                return True
        return False

    @objc.python_method
    def _run_jump_script(self, script, arg):
        """Run a tab-locating AppleScript and report whether it actually hit.

        Unlike _spawn (fire-and-forget), this waits for the verdict: the script
        prints "found" only when it selected a real tab. `_spawn` returned True
        even when osascript died, so a failed jump reported success and
        suppressed every fallback in _jump_to_session. Runs on the main thread,
        so keep the timeout short.
        """
        try:
            proc = subprocess.run(
                ["osascript", "-e", script, arg],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0 and proc.stdout.strip() == "found"

    @objc.python_method
    def _spawn(self, argv):
        try:
            subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except OSError:
            return False

    @objc.python_method
    def _draw_light(self, rect, state, horizontal=None):
        casing = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            rect, 6.0, 6.0
        )
        HOUSING.set()
        casing.fill()
        BORDER.set()
        casing.setLineWidth_(1.0)
        casing.stroke()

        if horizontal is None:
            horizontal = self.orientation == "horizontal"
        active_lamp = STATE_LAMP.get(state)
        for j, lamp in enumerate(ORDER):  # red, amber, green (top→bottom / L→R)
            if horizontal:
                cx = rect.origin.x + HOUSE_PAD + LAMP_D / 2.0 + j * (LAMP_D + LAMP_GAP)
                cy = rect.origin.y + rect.size.height / 2.0
            else:
                cx = rect.origin.x + HOUSE_PAD + LAMP_D / 2.0
                cy = (
                    rect.origin.y + rect.size.height
                    - HOUSE_PAD - LAMP_D / 2.0 - j * (LAMP_D + LAMP_GAP)
                )
            if lamp == active_lamp:
                lit = True if state in STEADY_STATES else self.blink_on
            else:
                lit = False
            if lit:
                glow_d = LAMP_D + 8
                glow_rect = NSMakeRect(
                    cx - glow_d / 2.0, cy - glow_d / 2.0, glow_d, glow_d
                )
                color = LAMP_COLOR[lamp]
                color.colorWithAlphaComponent_(0.30).set()
                NSBezierPath.bezierPathWithOvalInRect_(glow_rect).fill()
                color.set()
            else:
                DIM.set()
            circle = NSMakeRect(cx - LAMP_D / 2.0, cy - LAMP_D / 2.0, LAMP_D, LAMP_D)
            NSBezierPath.bezierPathWithOvalInRect_(circle).fill()

    # --- notch "dynamic island" mode -------------------------------------
    @objc.python_method
    def _island_body_path(self):
        """Island outline: square top (flush to the screen bezel, so it butts
        against the notch), rounded bottom corners."""
        b = self.bounds()
        w, h = b.size.width, b.size.height
        r = ISLAND_CORNER
        p = NSBezierPath.bezierPath()
        p.moveToPoint_(NSMakePoint(0, h))
        p.lineToPoint_(NSMakePoint(w, h))
        p.appendBezierPathWithArcFromPoint_toPoint_radius_(
            NSMakePoint(w, 0), NSMakePoint(0, 0), r
        )
        p.appendBezierPathWithArcFromPoint_toPoint_radius_(
            NSMakePoint(0, 0), NSMakePoint(0, h), r
        )
        p.closePath()
        return p

    @objc.python_method
    def _phase(self):
        return self.controller.phase if self.controller is not None else 0.0

    @objc.python_method
    def _agg_state(self):
        """Most urgent state across sessions (drives the compact wave color)."""
        best = "idle"
        for rec in self.sessions:
            s = rec.get("state", "idle")
            if URGENCY.get(s, 4) < URGENCY.get(best, 4):
                best = s
        return best

    @objc.python_method
    def _draw_wave(self, rect, color, phase, amp, cycles=2.2, back=True):
        """A flowing DNA-like double helix: two phase-shifted sine strands (a
        bright front + a faded back) with faint connecting rungs. Advancing
        `phase` over time makes it flow."""
        x0 = rect.origin.x
        x1 = x0 + rect.size.width
        cy = rect.origin.y + rect.size.height / 2.0
        k = 2.0 * math.pi * cycles / max(rect.size.width, 1.0)
        step = 2.0

        # Subtract the travelling term so an increasing phase flows the wave
        # forward (left -> right), which reads better than the reverse.
        def strand(off):
            p = NSBezierPath.bezierPath()
            p.setLineWidth_(1.7)
            x = x0
            first = True
            while x <= x1:
                y = cy + amp * math.sin(k * (x - x0) - phase + off)
                pt = NSMakePoint(x, y)
                if first:
                    p.moveToPoint_(pt)
                    first = False
                else:
                    p.lineToPoint_(pt)
                x += step
            return p

        # faint rungs between the two strands (the DNA "ladder")
        rung = NSBezierPath.bezierPath()
        rung.setLineWidth_(1.0)
        x = x0
        while x <= x1:
            y1 = cy + amp * math.sin(k * (x - x0) - phase)
            y2 = cy + amp * math.sin(k * (x - x0) - phase + math.pi)
            rung.moveToPoint_(NSMakePoint(x, y1))
            rung.lineToPoint_(NSMakePoint(x, y2))
            x += step * 4
        color.colorWithAlphaComponent_(0.18).set()
        rung.stroke()

        if back:  # faded/dark back strand
            color.colorWithAlphaComponent_(0.38).set()
            strand(math.pi).stroke()
        color.set()  # bright front strand
        strand(0.0).stroke()

    @objc.python_method
    def _draw_island_compact(self):
        b = self.bounds()
        chin_h = b.size.height - self.notch_h
        st = self._agg_state()
        color = WAVE_COLOR.get(st, IDLE_WAVE)
        active = st in ("red", "amber", "green")
        amp = ISLAND_WAVE_AMP if active else 1.6
        # On permission (red): a small periodic hop (a quick down-and-back arc
        # then a rest), like a gentle Dock bounce but much subtler — a nudge,
        # not a demand.
        bob = 0.0
        if st == "red":
            u = (self._phase() * 0.22) % 1.0     # one bounce every ~1.5s
            if u < 0.4:                           # hop occupies ~40% of cycle
                bob = -BOUNCE_AMP * math.sin(math.pi * (u / 0.4))
        strip = NSMakeRect(8, bob, max(b.size.width - 16, 1), chin_h)
        self._draw_wave(strip, color, self._phase(), amp, cycles=2.2, back=active)

    @objc.python_method
    def _island_rows(self):
        """Per-session layout rects for the expanded island (wave/label/btns)."""
        if not self.sessions:
            return []
        b = self.bounds()
        w = b.size.width
        top = b.size.height - self.notch_h - ISLAND_TOPGAP
        rows = []
        for i, rec in enumerate(self.sessions):
            cy = top - i * ISLAND_ROW_H - ISLAND_ROW_H / 2.0
            wave = NSMakeRect(ISLAND_PADX, cy - (ISLAND_ROW_H - 10) / 2.0,
                              ISLAND_WAVE_W, ISLAND_ROW_H - 10)
            close = NSMakeRect(
                w - ISLAND_PADX - ROW_BTN_D, cy - ROW_BTN_D / 2.0, ROW_BTN_D, ROW_BTN_D
            )
            edit = NSMakeRect(
                w - ISLAND_PADX - 2 * ROW_BTN_D - 6, cy - ROW_BTN_D / 2.0,
                ROW_BTN_D, ROW_BTN_D,
            )
            rows.append({
                "wave": wave, "close": close, "edit": edit,
                "label_x": ISLAND_PADX + ISLAND_WAVE_W + 12, "cy": cy,
                "rec": rec, "i": i,
            })
        return rows

    @objc.python_method
    def _island_mode_rect(self):
        """Small top-right toggle to switch back to the classic lamp panel."""
        b = self.bounds()
        return NSMakeRect(
            b.size.width - ISLAND_PADX - ROW_BTN_D,
            b.size.height - self.notch_h - ROW_BTN_D - 1,
            ROW_BTN_D, ROW_BTN_D,
        )

    @objc.python_method
    def _draw_island_expanded(self):
        label_attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_(12),
            NSForegroundColorAttributeName: TEXT,
        }
        if not self.sessions:
            ph = {
                NSFontAttributeName: NSFont.systemFontOfSize_(12),
                NSForegroundColorAttributeName: HEADER_TEXT,
            }
            cy = (self.bounds().size.height - self.notch_h) / 2.0 - 6
            self._draw_centered("no sessions", cy, ph)
            return
        for r in self._island_rows():
            st = r["rec"].get("state", "idle")
            color = WAVE_COLOR.get(st, IDLE_WAVE)
            active = st in ("red", "amber", "green")
            self._draw_wave(r["wave"], color, self._phase() + r["i"] * 1.3,
                            5.0 if active else 1.8, cycles=2.0, back=active)
            label = self._label_display(r["rec"])
            s = NSString.stringWithString_(label)
            sz = s.sizeWithAttributes_(label_attrs)
            s.drawAtPoint_withAttributes_(
                NSMakePoint(r["label_x"], r["cy"] - sz.height / 2.0), label_attrs
            )
        if self.hover:  # controls only when the mouse is actually on the island
            for r in self._island_rows():
                self._draw_button(r["close"], "close", ROW_BTN_D)
                self._draw_button(r["edit"], "pencil", ROW_BTN_D)
            self._draw_button(self._island_mode_rect(), "lamp", ROW_BTN_D)

    @objc.python_method
    def _draw_island(self):
        ISLAND_BLACK.set()
        self._island_body_path().fill()
        if self.expanded:
            self._draw_island_expanded()
        else:
            self._draw_island_compact()

    @objc.python_method
    def _handle_island_click(self, loc):
        if self.expanded:
            if NSPointInRect(loc, self._island_mode_rect()):
                if self.controller is not None:
                    self.controller.set_mode("lamp")
                return
            for r in self._island_rows():
                if NSPointInRect(loc, r["close"]):
                    f = r["rec"].get("_file")
                    if f:
                        try:
                            os.remove(f)
                        except OSError:
                            pass
                        if self.controller is not None:
                            self.controller.onPoll_(None)
                    return
                if NSPointInRect(loc, r["edit"]):
                    self._rename_session(r["rec"])
                    return
            for r in self._island_rows():  # click a row -> jump to its terminal
                row = NSMakeRect(
                    0, r["cy"] - ISLAND_ROW_H / 2.0, self.bounds().size.width, ISLAND_ROW_H
                )
                if NSPointInRect(loc, row):
                    self._jump_to_session(r["rec"])
                    return

    @objc.python_method
    def _draw_centered(self, text, cy, attrs):
        size = NSString.stringWithString_(text).sizeWithAttributes_(attrs)
        x = (self.bounds().size.width - size.width) / 2.0
        NSString.stringWithString_(text).drawAtPoint_withAttributes_(
            NSMakePoint(x, cy), attrs
        )

    def drawRect_(self, rect):
        if self.island:
            self._draw_island()
            return

        bounds = self.bounds()
        h = bounds.size.height
        w = bounds.size.width

        bg_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            bounds, 12.0, 12.0
        )
        BG.set()
        bg_path.fill()

        header_attrs = {
            NSFontAttributeName: NSFont.boldSystemFontOfSize_(10),
            NSForegroundColorAttributeName: HEADER_TEXT,
        }
        self._draw_centered(_header_text(self.sessions), h - PAD - 12, header_attrs)

        # Hover-revealed window controls in the top-right corner.
        if self.hover:
            close_rect, mini_rect, orient_rect = self._button_rects()
            self._draw_button(close_rect, "close")
            self._draw_button(mini_rect, "plus" if self.collapsed else "minus")
            self._draw_button(orient_rect, "orient")
            if self.has_notch:
                self._draw_button(self._notch_button_rect(), "notch")

        if self.collapsed:
            return

        label_attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_(11),
            NSForegroundColorAttributeName: TEXT,
        }
        placeholder_attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_(11),
            NSForegroundColorAttributeName: HEADER_TEXT,
        }

        placeholder = not self.sessions
        rows = self.sessions if self.sessions else [{"state": "idle", "label": "no sessions"}]

        for i, rec in enumerate(rows):
            state = rec.get("state", "idle")
            rect = self._casing_rect(i)
            self._draw_light(rect, state)

            label = self._label_display(rec)
            label_cy = rect.origin.y - LABEL_PAD - 10
            self._draw_centered(
                label, label_cy, placeholder_attrs if placeholder else label_attrs
            )

        # Per-session dismiss (✕) and rename (✎) buttons, on hover over real
        # sessions — placed on opposite top corners of each casing.
        if self.hover and not placeholder:
            for brect, _f in self._row_close_rects():
                self._draw_button(brect, "close", ROW_BTN_D)
            for brect, _r in self._row_edit_rects():
                self._draw_button(brect, "pencil", ROW_BTN_D)


class NotchPanel(NSPanel):
    """A panel that may sit flush against the very top of the screen.

    AppKit normally constrains windows to stay below the menu bar, which would
    leave a gap under the notch. Returning the requested frame unchanged lets
    the island butt right up against the notch so the two merge seamlessly.
    """

    def constrainFrameRect_toScreen_(self, frameRect, screen):
        return frameRect


class Controller(NSObject):
    def setup(self):
        self.panel = None
        self.view = None
        self.cur_height = -1
        self.visible = False
        self.positioned = False  # becomes True after first top-right placement
        self.blink_on = True
        self.collapsed = False
        # Per-session last-seen state, so onPoll_ can detect status changes and
        # play a short cue. Seeded on the first poll (no sound for sessions that
        # already exist at launch — only for changes after that).
        self.prev_states = {}
        self.sound_enabled = (
            not os.environ.get("SIGNAL_NO_SOUND")
            and bool(load_config().get("sound", True))
        )
        orientation = load_config().get("orientation")
        self.orientation = orientation if orientation in ("vertical", "horizontal") else "vertical"

        # The classic lamp panel is the default on every Mac. The notch
        # "dynamic island" wave is an opt-in the user can switch to (persisted
        # as config "mode") — available on all Macs via a real notch when there
        # is one, otherwise a synthetic notch at the top-center.
        # SIGNAL_NO_NOTCH=1 makes notch mode unavailable entirely.
        if os.environ.get("SIGNAL_NO_NOTCH"):
            self.notch = None
        else:
            self.notch = detect_notch() or synthetic_notch()
        mode = load_config().get("mode")
        if mode not in ("notch", "lamp"):
            mode = "lamp"  # classic lamp panel is the default everywhere
        self.island = mode == "notch" and self.notch is not None
        self.expanded = False
        self._island_cur = None  # cached (w, h) so we only re-frame on change
        self.phase = 0.0         # advancing wave phase (island animation)

        height = self._height_for(1)
        rect = NSMakeRect(0, 0, self._width(), height)
        mask = NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
        # NotchPanel lets us sit flush against the notch (a normal panel would
        # be constrained below the menu bar, leaving a gap under the notch).
        panel = NotchPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, mask, NSBackingStoreBuffered, False
        )
        panel.setLevel_(NSStatusWindowLevel)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setFloatingPanel_(True)
        panel.setBecomesKeyOnlyIfNeeded_(True)
        # The island stays locked to the notch; only the classic panel drags.
        panel.setMovableByWindowBackground_(not self.island)
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorStationary
        )

        view = SignalView.alloc().initWithFrame_(rect)
        view.controller = self
        view.orientation = self.orientation
        view.island = self.island
        view.has_notch = self.notch is not None
        if self.notch is not None:
            view.notch_w = self.notch[2]
            view.notch_h = self.notch[3]
        panel.setContentView_(view)
        self.panel = panel
        self.view = view

        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            POLL_INTERVAL, self, "onPoll:", None, True
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            BLINK_INTERVAL, self, "onBlink:", None, True
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            ANIM_INTERVAL, self, "onAnim:", None, True
        )
        self.onPoll_(None)
        return self

    @objc.python_method
    def _width(self):
        return WIDTH_H if self.orientation == "horizontal" else WIDTH

    @objc.python_method
    def _row_h(self):
        return ROW_H_H if self.orientation == "horizontal" else ROW_H

    @objc.python_method
    def _height_for(self, n):
        return PAD * 2 + HEADER_H + max(n, 1) * self._row_h()

    @objc.python_method
    def _reposition(self, height):
        screen = NSScreen.mainScreen()
        if screen is None:
            return
        width = self._width()
        vf = screen.visibleFrame()
        if self.positioned:
            # Honor wherever the user dragged it: keep the current top-left
            # corner fixed so the panel grows/shrinks downward in place,
            # instead of snapping back to the top-right corner on every
            # session add/remove. Clamp so it can't end up off-screen.
            frame = self.panel.frame()
            top = frame.origin.y + frame.size.height
            x = frame.origin.x
            y = top - height
            x = max(vf.origin.x, min(x, vf.origin.x + vf.size.width - width))
            y = max(vf.origin.y, min(y, vf.origin.y + vf.size.height - height))
        else:
            # First placement: pin to the screen's top-right corner.
            x = vf.origin.x + vf.size.width - width - SCREEN_MARGIN
            y = vf.origin.y + vf.size.height - height - SCREEN_MARGIN
            self.positioned = True
        self.panel.setFrame_display_(NSMakeRect(x, y, width, height), True)

    @objc.python_method
    def _desired_height(self):
        if self.collapsed:
            return COLLAPSED_H
        return self._height_for(len(self.view.sessions))

    @objc.python_method
    def _island_metrics(self, expanded, n):
        """(width, height) of the island for the given state and session count."""
        _nx, _ny, nw, nh = self.notch
        if expanded:
            w = ISLAND_EXP_W
            h = nh + ISLAND_TOPGAP + max(n, 1) * ISLAND_ROW_H + ISLAND_BOT_PAD
        else:
            # Hug the notch exactly; drop a little further when a session is
            # waiting on permission, so the red wave dips into view.
            w = nw
            drop = ISLAND_DROP if any(
                r.get("state") == "red" for r in self.view.sessions
            ) else 0
            h = nh + ISLAND_CHIN + drop
        return w, h

    @objc.python_method
    def _island_reposition(self, w, h, animate):
        """Center the island on the notch, flush to the very top of the screen."""
        screen = NSScreen.mainScreen()
        if screen is None:
            return
        nx, _ny, nw, _nh = self.notch
        f = screen.frame()
        x = nx + nw / 2.0 - w / 2.0
        y = f.origin.y + f.size.height - h  # top edge at the screen top
        self.panel.setFrame_display_animate_(NSMakeRect(x, y, w, h), True, animate)

    @objc.python_method
    def relayout(self):
        if self.island:
            w, h = self._island_metrics(self.expanded, len(self.view.sessions))
            if (w, h) != self._island_cur:
                # Animate the grow/shrink for the dynamic-island feel; the first
                # placement snaps (no prior frame to animate from).
                self._island_reposition(w, h, animate=self._island_cur is not None)
                self._island_cur = (w, h)
            return
        # Keep the top edge anchored so it grows downward, not from the corner.
        height = self._desired_height()
        if height != self.cur_height:
            self._reposition(height)
            self.cur_height = height

    @objc.python_method
    def recompute_island(self):
        """Expand only when hovered; a permission (red) gently drops the chin
        but does NOT auto-expand into rows (stays a calm signal, not a popup)."""
        if not self.island or self.view is None:
            return
        self.expanded = bool(self.view.hover)
        self.view.expanded = self.expanded
        self.relayout()
        self.view.setNeedsDisplay_(True)

    @objc.python_method
    def set_mode(self, mode):
        """Switch between the notch island and the classic lamp panel, in place."""
        mode = "notch" if (mode == "notch" and self.notch is not None) else "lamp"
        self.island = mode == "notch"
        self.view.island = self.island
        cfg = load_config()
        cfg["mode"] = mode
        save_config(cfg)
        self.panel.setMovableByWindowBackground_(not self.island)
        self._island_cur = None
        self.cur_height = -1
        if not self.island:
            self.positioned = False  # re-pin the classic panel to top-right
        if self.island:
            self.recompute_island()
        else:
            self.relayout()
        self.view.setNeedsDisplay_(True)

    @objc.python_method
    def _update_island_hover(self):
        """Own island hover via the actual mouse position vs the panel frame.

        This gives natural hysteresis (you only collapse once you leave the
        larger *expanded* frame), so it can't oscillate at the edges the way
        tracking-area enter/exit events did during the resize animation.
        """
        if not self.island or self.view is None:
            return
        inside = NSPointInRect(NSEvent.mouseLocation(), self.panel.frame())
        if inside != self.view.hover:
            self.view.hover = inside
            self.recompute_island()

    def onAnim_(self, _timer):
        # Flow the wave only when something is happening or the island is
        # hovered; stay perfectly still when idle (ambient, not distracting).
        if not self.island or self.view is None:
            return
        self._update_island_hover()
        active = self.view.hover or any(
            r.get("state") in ("red", "amber", "green") for r in self.view.sessions
        )
        if active:
            self.phase += WAVE_SPEED
            if self.phase > 1e6:
                self.phase = 0.0
            self.view.setNeedsDisplay_(True)

    @objc.python_method
    def toggle_collapsed(self):
        self.collapsed = not self.collapsed
        self.view.collapsed = self.collapsed
        self.relayout()
        self.view.setNeedsDisplay_(True)

    @objc.python_method
    def toggle_orientation(self):
        self.orientation = "horizontal" if self.orientation == "vertical" else "vertical"
        self.view.orientation = self.orientation
        cfg = load_config()
        cfg["orientation"] = self.orientation
        save_config(cfg)
        self.cur_height = -1  # width changes too, so force a reposition
        self.relayout()
        self.view.setNeedsDisplay_(True)

    @objc.python_method
    def _play_status_sounds(self, sessions):
        """Play a short cue when any session's state changes.

        Compares each live session's state against what it was on the previous
        poll. First sighting (no prior state) is silent, so launching the app
        with sessions already running doesn't fire a burst. If several change at
        once, the most urgent new state wins — at most one sound per poll.
        """
        best = None
        new_prev = {}
        for rec in sessions:
            sid = str(rec.get("session_id") or "")
            if not sid:
                continue
            state = rec.get("state")
            new_prev[sid] = state
            prev = self.prev_states.get(sid)
            if prev is not None and state != prev and state in STATE_SOUND:
                if best is None or URGENCY.get(state, 9) < URGENCY.get(best, 9):
                    best = state
        self.prev_states = new_prev
        if best is not None and self.sound_enabled:
            self._play_sound(STATE_SOUND[best])

    @objc.python_method
    def _play_sound(self, name):
        """Fire-and-forget system sound via afplay (respects system volume)."""
        path = os.path.join(SYSTEM_SOUNDS_DIR, name + ".aiff")
        try:
            subprocess.Popen(
                ["afplay", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError:
            pass

    def onPoll_(self, _timer):
        # Always stay visible: when there are no sessions we still show a
        # single dim "no sessions" row so the indicator never looks dead.
        self.view.sessions = load_sessions()
        self._play_status_sounds(self.view.sessions)
        if self.island:
            self.recompute_island()  # attention may have changed; also relayouts
        else:
            self.relayout()
        if not self.visible:
            self.panel.orderFrontRegardless()
            self.visible = True
        self.view.setNeedsDisplay_(True)

    def onBlink_(self, _timer):
        self.blink_on = not self.blink_on
        if self.view is not None:
            self.view.blink_on = self.blink_on
            if self.visible:
                self.view.setNeedsDisplay_(True)


_CONTROLLER = None  # module-level reference so the controller/timers survive


def main():
    global _CONTROLLER
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    _CONTROLLER = Controller.alloc().init()
    _CONTROLLER.setup()
    AppHelper.runEventLoop()


if __name__ == "__main__":
    main()
