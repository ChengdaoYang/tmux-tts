"""Screen geometry: capture pane text as positioned words.

Stdlib only (the CLI uses this on the fast path).  A :class:`ScreenWord`
records where a word sits in the pane grid so the daemon can move the
copy-mode selection onto it:

- ``line``      absolute capture line (the value of ``#{selection_start_y}``)
- ``col``       cursor stops from the start of the physical line
- ``chars``     cursor stops in the word (``cursor-right`` units)
- ``cell``      first display cell of the word on the line
- ``last_cell`` display cell of the word's last cursor stop
- ``cells``     display width of the word in cells
- ``key``       lowercase alphanumerics, used by :mod:`tmux_tts.align`

Measured against tmux 3.2a (see ``tests/test_copymode_integration.py``):
``selection_start_y`` is exactly the index of the line in
``capture-pane -S - -E -``; ``cursor-right`` advances one *character* (a
wide CJK character skips two cell columns in one step); and ``start-of-line``
jumps to the start of a wrapped logical line, so movement starts at column 0
with ``top-line`` + ``cursor-down`` instead.
"""

from __future__ import annotations

import re
import subprocess
import threading
import unicodedata
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

__all__ = [
    "ScreenWord",
    "Tmux",
    "default_run",
    "Runner",
    "Selection",
    "PaneState",
    "char_width",
    "layout",
    "words_from_lines",
    "capture_words",
    "capture_line",
    "selection_bounds",
    "pane_state",
    "filter_selection",
    "same_words",
]

Runner = Callable[[Sequence[str]], str]

_WORD_RE = re.compile(r"\S+")
_ZERO_WIDTH = {"\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"}


def char_width(ch: str) -> int:
    """Display cells for one codepoint (0 for combining / zero width)."""
    if ch in _ZERO_WIDTH:
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf") or unicodedata.combining(ch):
        return 0
    if cat in ("Cc", "Cs"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


@dataclass(frozen=True)
class _Layout:
    """Per character index: cursor stops and cells before it."""

    stops: list[int]  # len = chars + 1
    cells: list[int]  # len = chars + 1

    @classmethod
    def of(cls, line: str) -> "_Layout":
        stops = [0] * (len(line) + 1)
        cells = [0] * (len(line) + 1)
        for i, ch in enumerate(line):
            w = char_width(ch)
            stops[i + 1] = stops[i] + (1 if w else 0)
            cells[i + 1] = cells[i] + w
        return cls(stops, cells)


def layout(line: str) -> _Layout:
    return _Layout.of(line)


@dataclass(frozen=True)
class ScreenWord:
    line: int
    col: int
    chars: int
    cell: int
    last_cell: int
    cells: int
    key: str

    def to_dict(self) -> dict[str, object]:
        return {
            "line": self.line,
            "col": self.col,
            "chars": self.chars,
            "cell": self.cell,
            "last_cell": self.last_cell,
            "cells": self.cells,
            "key": self.key,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ScreenWord":
        return cls(
            line=int(data["line"]),
            col=int(data["col"]),
            chars=int(data["chars"]),
            cell=int(data.get("cell", data["col"])),
            last_cell=int(data.get("last_cell", data.get("cell", data["col"]))),
            cells=int(data.get("cells", data["chars"])),
            key=str(data.get("key") or ""),
        )


@dataclass(frozen=True)
class PaneState:
    in_mode: bool
    history: int
    rows: int


@dataclass(frozen=True)
class Selection:
    """Normalized copy-mode selection in absolute lines / cell columns."""

    line0: int
    cell0: int
    line1: int
    cell1: int

    def contains(self, word: ScreenWord) -> bool:
        if word.line < self.line0 or word.line > self.line1:
            return False
        if word.line == self.line0 and word.cell < self.cell0:
            return False
        if word.line == self.line1 and word.last_cell > self.cell1:
            return False
        return True

    def to_list(self) -> list[int]:
        return [self.line0, self.cell0, self.line1, self.cell1]

    @classmethod
    def from_list(cls, data: Sequence[int] | None) -> "Selection | None":
        if not data or len(data) != 4:
            return None
        return cls(*(int(v) for v in data))


def _key(raw: str) -> str:
    return "".join(ch for ch in raw.lower() if ch.isalnum())


def words_from_lines(lines: Iterable[str], first: int = 0) -> list[ScreenWord]:
    """Split physical lines into positioned words (pure, testable)."""
    out: list[ScreenWord] = []
    for offset, line in enumerate(lines):
        if not line:
            continue
        cur = _Layout.of(line)
        for match in _WORD_RE.finditer(line):
            a, b = match.span()
            chars = cur.stops[b] - cur.stops[a]
            if chars <= 0:
                continue
            last_cell = cur.cells[a]
            for k in range(b - 1, a - 1, -1):
                if cur.cells[k + 1] > cur.cells[k]:
                    last_cell = cur.cells[k]
                    break
            out.append(
                ScreenWord(
                    line=first + offset,
                    col=cur.stops[a],
                    chars=chars,
                    cell=cur.cells[a],
                    last_cell=last_cell,
                    cells=cur.cells[b] - cur.cells[a],
                    key=_key(match.group()),
                )
            )
    return out


# --------------------------------------------------------------------------
# tmux


class Tmux:
    """Run tmux commands, optionally bound to one server socket.

    The daemon shares one instance between the highlighter and the status
    bar.  The socket is learned from the first request that carries it, so a
    daemon started without ``$TMUX`` can still talk to the right server.
    """

    def __init__(self, socket: str | None = None):
        self._socket = socket or None
        self._lock = threading.Lock()

    @property
    def socket(self) -> str | None:
        return self._socket

    def learn(self, socket: str | None) -> bool:
        """Bind to ``socket`` the first time it is known; True if this call did."""
        socket = socket or None
        if not socket:
            return False
        with self._lock:
            if self._socket is not None:
                return False
            self._socket = socket
            return True

    def run(self, args: Sequence[str]) -> str:
        with self._lock:
            sock = self._socket
        cmd = ["tmux"]
        if sock:
            cmd.extend(["-S", sock])
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=3.0
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout


_DEFAULT_TMUX = Tmux()


def default_run(args: Sequence[str]) -> str:
    return _DEFAULT_TMUX.run(args)


def _ints(text: str) -> list[int]:
    out = []
    for part in text.split():
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return out


def pane_state(pane: str, run: Runner | None = None) -> PaneState | None:
    """``#{pane_in_mode} #{history_size} #{pane_height}`` for a pane."""
    run = run or default_run
    out = run(
        [
            "display-message",
            "-p",
            "-t",
            pane,
            "#{pane_in_mode} #{history_size} #{pane_height}",
        ]
    )
    values = _ints(out)
    if len(values) < 3:
        return None
    return PaneState(in_mode=bool(values[0]), history=values[1], rows=values[2])


def selection_bounds(pane: str, run: Runner | None = None) -> Selection | None:
    """The active copy-mode selection, normalized, or None."""
    run = run or default_run
    out = run(
        [
            "display-message",
            "-p",
            "-t",
            pane,
            "#{pane_in_mode} #{selection_present} "
            "#{selection_start_x} #{selection_start_y} "
            "#{selection_end_x} #{selection_end_y}",
        ]
    )
    values = _ints(out)
    if len(values) < 6 or not values[0] or not values[1]:
        return None
    _, _, x0, y0, x1, y1 = values[:6]
    if (y1, x1) < (y0, x0):
        x0, y0, x1, y1 = x1, y1, x0, y0
    return Selection(line0=y0, cell0=x0, line1=y1, cell1=x1)


def capture_words(
    pane: str,
    start: int | None = None,
    end: int | None = None,
    run: Runner | None = None,
) -> list[ScreenWord]:
    """Physical pane lines as :class:`ScreenWord` objects.

    ``start`` / ``end`` are absolute capture line indexes (the same numbers as
    ``#{selection_start_y}``, i.e. indexes into ``capture-pane -S - -E -``).
    A negative ``start`` is relative to the end (``-1000`` = the last 1000
    lines); ``None`` means the oldest line / the newest line.

    tmux numbers ``-S`` / ``-E`` from the top of the *visible* pane (``0``),
    which is the absolute line ``history_size``; history lines are negative.
    """
    run = run or default_run
    info = pane_state(pane, run)
    history = info.history if info else 0
    total = (info.history + info.rows) if info else 0
    if start is None:
        first = 0
        start_arg = "-"
    else:
        first = start if start >= 0 else max(0, total + start)
        if info is None:
            start_arg = "-"
        else:
            start_arg = str(first - history)
    if end is None:
        end_arg = "-"
    elif info is None:
        end_arg = "-"
    else:
        last = end if end >= 0 else max(0, total + end)
        end_arg = str(last - history)
    out = run(
        ["capture-pane", "-p", "-t", pane, "-S", start_arg, "-E", end_arg]
    )
    return words_from_lines(out.splitlines(), first=first)


def capture_line(pane: str, line: int, run: Runner | None = None) -> str:
    """The text of one absolute capture line (empty if the pane is gone)."""
    run = run or default_run
    info = pane_state(pane, run)
    if info is None:
        return ""
    spec = str(line - info.history)
    out = run(
        ["capture-pane", "-p", "-t", pane, "-S", spec, "-E", spec]
    )
    lines = out.splitlines()
    return lines[0] if lines else ""


def filter_selection(
    words: Iterable[ScreenWord], sel: Selection | None
) -> list[ScreenWord]:
    if sel is None:
        return list(words)
    return [w for w in words if sel.contains(w)]


def same_words(words: Sequence[ScreenWord], text: str) -> bool:
    """True if ``words`` (a live capture sliced to the selection) show ``text``
    (the selection as copy mode copied it).  Keys are compared joined, so a
    word split by a wrap ("wor" + "d12") still matches; ``filter_selection``
    drops partially selected edge words, so up to the first and last
    selected word may be missing."""
    keys = [w.key for w in words_from_lines(text.splitlines()) if w.key]
    live = "".join(w.key for w in words)
    full = "".join(keys)
    if not live or live not in full:
        return False
    return len(full) - len(live) <= (len(keys[0]) + len(keys[-1]) if keys else 0)
