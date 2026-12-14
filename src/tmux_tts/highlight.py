"""In-place word highlight: move the copy-mode selection over the pane text.

tmux 3.2a cannot style arbitrary pane text; the only reachable highlight is
the copy-mode selection.  :class:`Highlighter` therefore keeps the pane in
copy mode and walks the selection from word to word as the daemon reports its
progress.

Events (fed from the daemon): ``bind``, ``word``, ``done`` and ``closed``;
``sentence`` events are accepted and ignored.  The highlight map is in
copy-mode snapshot coordinates, never the live pane's: it is validated once,
right after this highlighter runs ``copy-mode`` itself (when the live pane
equals the snapshot), and not while the user reads.  Word updates are
coalesced so a slow tmux call never lags behind the audio.  All tmux access
goes through the injected ``run(args) -> str`` so the logic is testable
without a real server.
"""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass
from typing import Any

from .align import MIN_COVERAGE, align, coverage
from .screen import (
    PaneState,
    Runner,
    ScreenWord,
    Selection,
    capture_line,
    capture_words,
    default_run,
    pane_state,
    words_from_lines,
)

log = logging.getLogger("tmux_tts.highlight")

NOT_ON_SCREEN = "tts: text not on screen — reading without highlight"
MESSAGE_SECONDS = 3000
ROW_FRACTION = 3  # put the spoken word about a third of the way down
DRIFT_WINDOW = 80  # lines around the expected position when revalidating at entry

def target_row(rows: int) -> int:
    return max(0, min(rows - 1, rows // ROW_FRACTION))


def _send(
    args: list[str], pane: str, name: str, count: int = 1
) -> None:
    if count <= 0:
        return
    args.append("send-keys")
    if pane:
        args.extend(["-t", pane])
    if count > 1:
        args.extend(["-N", str(count)])
    args.extend(["-X", name])
    args.append(";")


def build_locate(
    word: ScreenWord, hsize: int, rows: int, pane: str = ""
) -> list[str]:
    """tmux argv that scrolls the target line to the target row (pure).

    ``hsize`` is the history size the chain assumes and ``rows`` is
    ``#{pane_height}``.  The chain assumes the target pane is in copy mode;
    ``goto-line`` scrolls from the top of history (0 = oldest line).  After
    ``top-line`` + ``cursor-down`` the cursor's column is unreliable on tmux
    3.2a when the top row is blank (``cursor-down`` reuses the remembered
    ``lastcx``), so the chain ends with ``start-of-line`` and queries the
    cursor by starting a one-cell selection there: the four values
    ``x y scroll_position line`` are printed on stdout, where ``line`` is the
    cursor's absolute copy-mode line (the same numbering as
    ``capture-pane -S - -E -``).  The selection is cleared right after so no
    cell is drawn before ``build_select`` runs.  Copy mode's own history size
    is ``line - y + scroll_position``, which can differ from the pane's
    ``#{history_size}`` after a resize or after new output while in copy mode;
    a caller can then move down ``k = word.line - line`` physical rows to the
    target (``k > 0`` only on a wrapped continuation), locating again with the
    copy-mode history size if the assumed one was wrong.
    """
    if rows <= 0 or hsize < 0:
        return []
    want = target_row(rows)
    oy = hsize - word.line + want
    scroll = max(0, min(oy, hsize))
    row = word.line - (hsize - scroll)
    row = max(0, min(rows - 1, row))

    args: list[str] = []
    _send(args, pane, "clear-selection")
    args.append("send-keys")
    if pane:
        args.extend(["-t", pane])
    args.extend(["-X", "goto-line", str(scroll)])
    args.append(";")
    _send(args, pane, "top-line")
    _send(args, pane, "cursor-down", row)
    _send(args, pane, "start-of-line")
    _send(args, pane, "begin-selection")
    args.append("display-message")
    args.append("-p")
    if pane:
        args.extend(["-t", pane])
    args.append(
        "#{copy_cursor_x} #{copy_cursor_y} #{scroll_position} #{selection_start_y}"
    )
    args.append(";")
    _send(args, pane, "clear-selection")
    if args and args[-1] == ";":
        args.pop()
    return args


def build_select(word: ScreenWord, k: int, pane: str = "") -> list[str]:
    """tmux argv that selects ``word`` ``k`` physical rows below the cursor."""
    args: list[str] = []
    _send(args, pane, "cursor-down", k)
    _send(args, pane, "cursor-right", word.col)
    _send(args, pane, "begin-selection")
    _send(args, pane, "cursor-right", word.chars - 1)
    if args and args[-1] == ";":
        args.pop()
    return args


@dataclass
class Bind:
    """One document's highlight map and how to re-capture it after drift."""

    doc: int
    pane: str
    words: dict[tuple[int, int], ScreenWord]
    tokens: list[list[str]]
    enter_mode: bool = False
    start: int | None = None
    end: int | None = None
    selection: Selection | None = None
    disabled: bool = False
    entered: bool = False
    validate: bool = False
    copy_history: int | None = None


class Highlighter:
    """Worker thread that paints the current word as a copy-mode selection."""

    def __init__(
        self,
        run: Runner | None = None,
        *,
        message: bool = True,
    ):
        self._run = run or default_run
        self._show_message = message
        self._q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._lock = threading.Lock()
        self._pending: tuple[int, int, int] | None = None
        self._wake = threading.Event()
        self._stop = False
        self._bind: Bind | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="tts-highlight", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        with self._lock:
            self._stop = True
            self._pending = None
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._thread = None
        self._finish(self._bind)

    def __enter__(self) -> "Highlighter":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- input -------------------------------------------------------------

    def bind(
        self,
        doc: int,
        pane: str,
        words: dict[tuple[int, int], ScreenWord],
        tokens: list[list[str]],
        *,
        enter_mode: bool = False,
        start: int | None = None,
        end: int | None = None,
        selection: Selection | None = None,
    ) -> None:
        self.feed(
            {
                "event": "bind",
                "bind": Bind(
                    doc=doc,
                    pane=pane,
                    words=words,
                    tokens=tokens,
                    enter_mode=enter_mode,
                    start=start,
                    end=end,
                    selection=selection,
                ),
            }
        )

    def feed(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "word":
            with self._lock:
                self._pending = (
                    int(event.get("doc") or 0),
                    int(event.get("i") or 0),
                    int(event.get("j") or 0),
                )
            self._wake.set()
        elif kind in ("bind", "done", "closed"):
            self._q.put(event)
            self._wake.set()

    def process_once(self) -> None:
        """Handle queued control events, then at most one coalesced word."""
        while True:
            try:
                event = self._q.get_nowait()
            except queue.Empty:
                break
            self._handle(event)
        with self._lock:
            pending = self._pending
            self._pending = None
        if pending is not None:
            self._show_word(*pending)

    # -- worker ------------------------------------------------------------

    def _loop(self) -> None:
        while True:
            self._wake.wait(0.1)
            self._wake.clear()
            if self._stop:
                return
            try:
                self.process_once()
            except Exception:  # pragma: no cover - defensive
                log.exception("highlight update failed")

    def _handle(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "bind":
            bind = event.get("bind")
            if isinstance(bind, Bind):
                self._do_bind(bind)
            return
        if kind in ("done", "closed"):
            bind = self._bind
            if kind == "done" and bind is not None:
                doc = event.get("doc")
                if doc is not None and int(doc) != bind.doc:
                    return  # a late done for a replaced document
            self._finish(bind)

    # -- bind / finish -----------------------------------------------------

    def _do_bind(self, bind: Bind) -> None:
        old = self._bind
        self._bind = bind
        if old is not None and (old.pane != bind.pane or bind.enter_mode):
            self._finish(old)
        if not bind.words:
            bind.disabled = True
            if self._show_message:
                self._notify(bind.pane)
            return

    def _finish(self, bind: Bind | None) -> None:
        if self._bind is bind:
            self._bind = None
        with self._lock:
            self._pending = None
        if bind is None or not bind.pane:
            return
        state = pane_state(bind.pane, self._run)
        if state is not None and state.in_mode:
            self._run(
                [
                    "send-keys",
                    "-t",
                    bind.pane,
                    "-X",
                    "clear-selection",
                    ";",
                    "send-keys",
                    "-t",
                    bind.pane,
                    "-X",
                    "cancel",
                ]
            )

    def _notify(self, pane: str) -> None:
        args = ["display-message", "-d", str(MESSAGE_SECONDS)]
        if pane:
            args.extend(["-t", pane])
        args.append(NOT_ON_SCREEN)
        self._run(args)

    # -- painting ----------------------------------------------------------

    def _state_for(self, bind: Bind) -> PaneState | None:
        state = pane_state(bind.pane, self._run)
        if state is None:
            return None
        if state.in_mode:
            return state
        if not bind.enter_mode or bind.entered:
            return None  # the user left copy mode (q): stop highlighting
        self._run(["copy-mode", "-t", bind.pane])
        bind.entered = True
        bind.validate = True
        state = pane_state(bind.pane, self._run)
        if state is None or not state.in_mode:
            return None
        return state

    def _show_word(self, doc: int, i: int, j: int) -> None:
        bind = self._bind
        if bind is None or bind.disabled or doc != bind.doc:
            return
        word = bind.words.get((i, j))
        if word is None:
            return
        state = self._state_for(bind)
        if state is None:
            bind.disabled = True
            return
        if bind.validate:
            bind.validate = False
            self._revalidate(bind, i)  # live == snapshot only now
            if bind.disabled:
                return
            word = bind.words.get((i, j))  # the map may have shifted
            if word is None:
                return
        hs = (
            bind.copy_history
            if bind.copy_history is not None
            else state.history
        )
        for _ in range(2):
            located = self._run(build_locate(word, hs, state.rows, bind.pane))
            try:
                x, y, sp, line = (int(part) for part in located.split()[:4])
            except (TypeError, ValueError):
                log.debug("highlight: cannot parse locate output %r", located)
                return
            copy_history = line - y + sp
            if copy_history == hs:
                break
            # copy mode's frozen screen has a different history size than the
            # pane (it was resized, or the pane printed since copy mode began)
            hs = copy_history
        bind.copy_history = hs
        k = word.line - line
        if x != 0 or k < 0 or k >= state.rows:
            log.debug(
                "highlight: skip %r (x=%d, k=%d, rows=%d)",
                word.key,
                x,
                k,
                state.rows,
            )
            return
        self._run(build_select(word, k, bind.pane))

    # -- snapshot validation -----------------------------------------------

    def _first_mapped(self, bind: Bind, i: int) -> tuple[int, ScreenWord] | None:
        pairs = [(j, w) for (si, j), w in bind.words.items() if si == i]
        if not pairs:
            return None
        return min(pairs, key=lambda item: item[0])

    def _revalidate(self, bind: Bind, i: int) -> None:
        """Re-check the map against the live pane, once, at copy-mode entry.

        Valid only while the live pane equals the copy-mode snapshot: right
        after this highlighter ran ``copy-mode`` itself.  Never call it while
        the user is reading: the snapshot is frozen and the live pane may
        move or redraw.
        """
        if bind.disabled:
            return
        first = self._first_mapped(bind, i)
        if first is None:
            return
        j, word = first
        if self._line_matches(bind, word):
            return
        window = self._capture_window(bind, word.line)
        if not window:
            self._disable(bind)
            return
        found = self._find_word(window, word)
        if found is not None:
            # history was trimmed: every mapped line moved by the same delta
            self._shift(bind, found.line - word.line)
            return
        tokens = bind.tokens[i][j:] if i < len(bind.tokens) else []
        mapping = align([tokens], window) if tokens else {}
        if coverage([tokens], mapping) < MIN_COVERAGE:
            self._disable(bind)
            return
        for k in range(j, len(bind.tokens[i])):
            bind.words.pop((i, k), None)
        for (_, offset), screen_word in mapping.items():
            bind.words[(i, j + offset)] = screen_word

    def _line_matches(self, bind: Bind, word: ScreenWord) -> bool:
        line = capture_line(bind.pane, word.line, self._run)
        if not line:
            return False
        return any(
            candidate.col == word.col and candidate.key == word.key
            for candidate in words_from_lines([line], first=word.line)
        )

    def _capture_window(self, bind: Bind, line: int) -> list[ScreenWord]:
        """A generous range around ``line`` used to recover after a trim."""
        start = max(0, line - DRIFT_WINDOW)
        return capture_words(
            bind.pane, start=start, end=line + DRIFT_WINDOW, run=self._run
        )

    @staticmethod
    def _find_word(
        window: list[ScreenWord], word: ScreenWord
    ) -> ScreenWord | None:
        same_col = [
            w for w in window if w.key == word.key and w.col == word.col
        ]
        candidates = same_col or [w for w in window if w.key == word.key]
        if not candidates:
            return None
        return min(candidates, key=lambda w: abs(w.line - word.line))

    @staticmethod
    def _shift(bind: Bind, delta: int) -> None:
        if delta == 0:
            return
        for key, word in list(bind.words.items()):
            bind.words[key] = ScreenWord(
                line=word.line + delta,
                col=word.col,
                chars=word.chars,
                cell=word.cell,
                last_cell=word.last_cell,
                cells=word.cells,
                key=word.key,
            )
        if bind.start is not None:
            bind.start += delta
        if bind.end is not None:
            bind.end += delta
        if bind.selection is not None:
            sel = bind.selection
            bind.selection = Selection(
                line0=sel.line0 + delta,
                cell0=sel.cell0,
                line1=sel.line1 + delta,
                cell1=sel.cell1,
            )

    def _disable(self, bind: Bind) -> None:
        bind.disabled = True
        if self._show_message:
            self._notify(bind.pane)
