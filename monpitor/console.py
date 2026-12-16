"""Draws the current view on the Pi's HDMI text console (no desktop needed)."""

import asyncio
import fcntl
import logging
import os
import shutil
import struct
import termios
import time
import unicodedata

from monpitor.queuepanel import DONE, HEADER, PENDING, RUNNING, pad, panel_lines
from monpitor.style import QUIET_SECONDS, age_text, ansi, stamped

log = logging.getLogger("monpitor.console")

HOME = "\x1b[H"
CLEAR_EOL = "\x1b[K"
CLEAR_BELOW = "\x1b[J"
HIDE_CURSOR = "\x1b[?25l"
INVERSE = "\x1b[7m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"
YELLOW = "\x1b[1;33m"
# The panel is the log area in reverse: black text on the light grey background
# (colour 47 is the console's light grey, the same colour the log text normally is).
PANEL_BASE = "\x1b[0;30;47m"    # pending
# running: pure black, plus the > marker. No bold (1): the Linux console draws bold black
# as dark grey with the same glyphs, which would look like a done row.
HIGHLIGHT = "\x1b[0;30;47m"
PANEL_DONE = "\x1b[1;30;47m"    # done: dark grey on light grey
PANEL_HEADER = "\x1b[1;4;30;47m"  # project header: bold underlined black on light grey
PANEL_STYLE = {HEADER: PANEL_HEADER, RUNNING: HIGHLIGHT, DONE: PANEL_DONE, PENDING: PANEL_BASE}
MIN_LOG_COLS = 40  # the panel hides itself rather than squeeze the log below this
SEPARATOR = " \u2502 "


def fit(text, width):
    """Cut a line to the screen width, counting wide characters as two."""
    out, used = [], 0
    for ch in text.replace("\t", "    "):
        w = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


class ConsoleRenderer:
    """Redraws the console at most a few times a second."""

    def __init__(self, tty, buffer, panel_width=0, panel_history=10):
        self.tty_path = tty
        self.buffer = buffer
        self.header = ""
        self.note = ""
        self.state = ""
        self.live = False
        self.paused = False
        self.full_clear = True
        self.panel_width = panel_width
        self.panel_history = panel_history
        self.queue = []
        self.dirty = asyncio.Event()
        self.fd = None

    def open(self):
        try:
            self.fd = os.open(self.tty_path, os.O_WRONLY | os.O_NOCTTY)
        except OSError as e:
            log.warning("Console %s not available (%s); writing to stdout", self.tty_path, e)
            self.fd = 1

    def size(self):
        try:
            rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, b"\0" * 8))
            if rows and cols:
                return cols, rows
        except OSError:
            pass
        return tuple(shutil.get_terminal_size((100, 30)))

    def set_view(self, header, note="", live=False):
        self.header, self.note, self.live = header, note, live
        self.touch()

    def set_state(self, state):
        self.state = state
        self.touch()

    def set_queue(self, items):
        self.queue = items
        self.touch()

    def touch(self):
        self.dirty.set()

    def pause(self, paused):
        """Stop drawing while a screen cast owns the display."""
        self.paused = paused
        self.full_clear = True  # wipe whatever the cast left on screen
        self.touch()

    def freshness(self, now=None):
        """("last line 11:27:05, 3m ago", quiet) for a live log, else ("", False)."""
        when = self.buffer.activity
        if not self.live:
            return "", False
        if when is None:
            return "no log lines yet", False
        now = time.time() if now is None else now
        age = now - when
        text = f"last line {time.strftime('%H:%M:%S', time.localtime(when))}, {age_text(age)} ago"
        return text, age >= QUIET_SECONDS

    def side_by_side(self, body, room, pw, cols):
        """Body rows with the queue panel in a fixed-width column on the left."""
        panel = panel_lines(self.queue, room, pw - 1, self.panel_history)
        right = cols - pw - len(SEPARATOR)
        out = []
        for n in range(room):  # the light panel runs the full height of the screen
            p = panel[n] if n < len(panel) else None
            cell = (PANEL_STYLE[p.kind] if p else PANEL_BASE) + " " + pad(p.text if p else "", pw - 1) + RESET
            text = ansi(stamped(body[n]), right) if n < len(body) else ""
            out.append(cell + DIM + SEPARATOR + RESET + text)
        return out

    def draw(self):
        cols, rows = self.size()
        # One column spare: erasing to end of line on a full-width line would eat its last letter.
        cols = max(10, cols - 1)
        top = f" MonPitor  {self.header}"
        clock = time.strftime("now %H:%M:%S ")
        top = fit(top, cols - len(clock)).ljust(cols - len(clock)) + clock
        lines = [INVERSE + top + RESET]
        fresh, quiet = self.freshness()
        info = " · ".join(x for x in (self.note, self.state) if x)
        if fresh:
            fresh_txt = fit(" " + fresh, cols)
            rest = fit("  " + info, cols - len(fresh_txt)) if info else ""
            lines.append((YELLOW if quiet else "") + fresh_txt + RESET + DIM + rest + RESET)
        elif info:
            lines.append(DIM + fit(" " + info, cols) + RESET)
        room = rows - len(lines)
        # Always the newest lines: the bottom of the buffer fills the bottom of the screen.
        body = list(self.buffer.lines)[-room:] if room > 0 else []
        pw = self.panel_width
        if pw and room > 0 and cols - pw - len(SEPARATOR) >= MIN_LOG_COLS:
            lines += self.side_by_side(body, room, pw, cols)
        else:
            lines += [ansi(stamped(l), cols) for l in body]
        # Overwrite in place instead of clearing first, so the screen doesn't flicker.
        start = HOME + ("\x1b[2J" if self.full_clear else "")
        self.full_clear = False
        out = start + HIDE_CURSOR + (CLEAR_EOL + "\n").join(lines) + CLEAR_EOL + CLEAR_BELOW
        os.write(self.fd, out.encode("utf-8", errors="replace"))

    async def run(self):
        self.open()
        q = self.buffer.subscribe()

        async def pump():
            while True:
                await q.get()
                self.dirty.set()

        async def tick():
            while True:  # keeps the clock and "Xm ago" current, and recovers after a cast
                await asyncio.sleep(1)
                self.dirty.set()

        asyncio.create_task(pump())
        asyncio.create_task(tick())
        while True:
            await self.dirty.wait()
            self.dirty.clear()
            if not self.paused:
                try:
                    self.draw()
                except OSError as e:
                    log.warning("Console draw failed: %s", e)
            await asyncio.sleep(0.25)
