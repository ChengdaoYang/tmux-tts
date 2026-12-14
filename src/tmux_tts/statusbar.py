"""Hint line above the normal status line while speech is active.

The daemon feeds this the same event stream as the highlighter.  Only
``doc``, ``state``, ``sentence``, ``done`` and ``closed`` matter, and word
events are dropped without a wake-up, so a long document never costs one tmux
call per word.

While a document plays, the speaking pane's *session* gets ``status 2``:

- line 0 is ``#{E:@tts-hint-format}`` (``[TTS 1.2x 3/12] a:pause …``),
- line 1 is the session's copy of the global ``status-format[0]``, i.e. the
  user's normal status line, unchanged.

The line disappears ``LINGER`` seconds after ``done``/``closed``; a new
document within that second keeps it up.  Other sessions are never touched.
The worker writes ``@tts-status``/``@tts-paused`` only when they change, and
hides the line in one call.  A daemon that starts later takes ownership
(``@tts-owner``) after hiding a line left behind by a killed daemon; a daemon
that is shutting down only cleans up if it still owns the line, checked
atomically by tmux's ``if-shell``.  All tmux access goes through the injected
``run(args) -> str`` so the logic is testable without a real server.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Sequence

from .screen import Runner, default_run

log = logging.getLogger("tmux_tts.statusbar")

LINGER = 1.0
HINT_FORMAT = "#[reverse] [#{@tts-status}] #[noreverse]  #{@tts-key-toggle}:#{?#{@tts-paused},play,pause}  #{@tts-key-back}:back  #{@tts-key-forward}:next  #{@tts-key-faster}:faster  #{@tts-key-slower}:slower  #{@tts-key-stop}:stop  #{@tts-key-code}:#{?#{==:#{@tts-skip-code},on},read code,skip code}"


@dataclass
class State:
    """The subset of the daemon state shown in the hint."""

    doc: int | None = None
    paused: bool = False
    speed: float = 1.0
    index: int = 0
    total: int = 0
    ready: bool = True


def status_text(state: State | None) -> str:
    """The bracket text for ``state``; empty when no document is active."""
    if state is None or state.doc is None or state.total <= 0:
        return ""
    if not state.ready:
        return "TTS loading"
    index = min(max(state.index, 0), state.total - 1) + 1
    speed = f"{float(state.speed):.1f}x"
    if state.paused:
        return f"TTS paused {speed} {index}/{state.total}"
    return f"TTS {speed} {index}/{state.total}"


# -- tmux command builders (pure) ------------------------------------------


def _unset_session(session: str) -> list[str]:
    return [
        "set-option",
        "-u",
        "-t",
        session,
        "status",
        ";",
        "set-option",
        "-u",
        "-t",
        session,
        "status-format",
        ";",
        "set-option",
        "-u",
        "-t",
        session,
        "@tts-hint",
        ";",
    ]


def show_args(
    text: str,
    paused: bool,
    session: str,
    global_format: str,
) -> list[str]:
    """One call that puts the hint line above the normal status line."""
    args = ["set-option", "-g", "@tts-status", text, ";"]
    if paused:
        args += ["set-option", "-g", "@tts-paused", "1", ";"]
    else:
        args += ["set-option", "-gu", "@tts-paused", ";"]
    args += [
        "set-option",
        "-t",
        session,
        "@tts-hint",
        "1",
        ";",
    ]
    if global_format:
        args += [
            "set-option",
            "-t",
            session,
            "status-format[1]",
            global_format,
            ";",
        ]
    args += [
        "set-option",
        "-t",
        session,
        "status-format[0]",
        "#{E:@tts-hint-format}",
        ";",
        "set-option",
        "-t",
        session,
        "status",
        "2",
    ]
    return args


def update_args(text: str, paused: bool) -> list[str]:
    """The playing/paused values; the line is already up."""
    args = ["set-option", "-g", "@tts-status", text, ";"]
    if paused:
        args += ["set-option", "-g", "@tts-paused", "1"]
    else:
        args += ["set-option", "-gu", "@tts-paused"]
    return args


def hide_args(sessions: Sequence[str]) -> list[str]:
    args: list[str] = []
    for session in sessions:
        args += _unset_session(session)
    args += [
        "set-option",
        "-gu",
        "@tts-status",
        ";",
        "set-option",
        "-gu",
        "@tts-paused",
    ]
    return args


def hide_command(sessions: Sequence[str]) -> str:
    """The same hide as one tmux command string (for ``if-shell``).

    Session ids go in single quotes so tmux does not expand ``$0``.
    """
    parts: list[str] = []
    for session in sessions:
        quoted = "'" + session.replace("'", "'\\''") + "'"
        parts += [
            f"set-option -u -t {quoted} status",
            f"set-option -u -t {quoted} status-format",
            f"set-option -u -t {quoted} @tts-hint",
        ]
    parts += ["set-option -gu @tts-status", "set-option -gu @tts-paused"]
    return " ; ".join(parts)


def startup_args(sessions: Sequence[str], pid: int) -> list[str]:
    args: list[str] = []
    for session in sessions:
        args += _unset_session(session)
    args += [
        "set-option",
        "-gu",
        "@tts-status",
        ";",
        "set-option",
        "-gu",
        "@tts-paused",
        ";",
        "set-option",
        "-g",
        "@tts-owner",
        str(pid),
    ]
    return args


class StatusBar:
    """Worker thread that owns the extra hint line in the speaking session."""

    def __init__(self, run: Runner | None = None, *, linger: float = LINGER):
        self._run = run or default_run
        self._linger = linger
        self._state = State()
        self._finished = False
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._thread: threading.Thread | None = None

        # document / session
        self._doc: int | None = None
        self._doc_pane = ""
        self._session: str | None = None
        self._session_checked = False
        self._shown_session: str | None = None
        self._blocked_doc: int | None = None
        self._logged_blocked: set[str] = set()

        # the values currently written
        self._last: tuple[str, bool] = ("", False)

        # ownership
        self._pid: int | None = None

        # hide deadline
        self._hide_at: float | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="tts-status", daemon=True
        )
        self._thread.start()

    def startup(self, pid: int) -> None:
        """Take ownership: hide a stale line and record our pid."""
        pid = int(pid)
        with self._lock:
            if self._pid is not None:
                return
            self._pid = pid
        sessions = self._sessions_with_hint()
        self._run(startup_args(sessions, pid))

    def close(self) -> None:
        with self._lock:
            self._stop = True
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._thread = None
        self._cleanup_owned()

    def __enter__(self) -> "StatusBar":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- input -------------------------------------------------------------

    def feed(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "word":
            return
        with self._lock:
            if kind == "doc":
                doc = event.get("doc")
                self._state.doc = int(doc) if doc is not None else None
                self._doc = int(doc) if doc is not None else None
                self._doc_pane = str(event.get("pane") or "")
                self._session = None
                self._session_checked = not self._doc_pane
                self._blocked_doc = None
                self._finished = False
                self._hide_at = None
            elif kind == "state":
                doc = event.get("doc")
                if doc is None:
                    self._finished = True
                    self._state = State()
                    if self._shown_session is not None:
                        self._hide_at = time.monotonic() + self._linger
                elif self._finished:
                    pass  # the state the daemon emits right after done
                else:
                    self._state.doc = int(doc)
                    self._state.paused = bool(event.get("paused"))
                    self._state.speed = float(event.get("speed") or 1.0)
                    self._state.index = int(event.get("index") or 0)
                    self._state.total = int(event.get("total") or 0)
                    self._state.ready = bool(event.get("ready", True))
            elif kind == "sentence":
                self._finished = False
                # a sentence is playing, so Kokoro has finished loading
                self._state.ready = True
                doc = event.get("doc")
                if doc is not None:
                    self._state.doc = int(doc)
                self._state.index = int(event.get("i") or 0)
            elif kind in ("done", "closed"):
                self._finished = True
                self._state.paused = False
                if self._shown_session is not None:
                    self._hide_at = time.monotonic() + self._linger
        self._wake.set()

    # -- worker ------------------------------------------------------------

    def process_once(self) -> None:
        """Reconcile the tmux side with the pending state."""
        self._tick()

    def _tick(self) -> None:
        now = time.monotonic()
        with self._lock:
            hide_at = self._hide_at
            if hide_at is not None and now >= hide_at:
                session = self._shown_session
                self._hide_at = None
                self._shown_session = None
                self._last = ("", False)
                self._state.paused = False
                hide = session
            else:
                hide = None
            doc = self._doc
            pane = self._doc_pane
            text = "" if self._finished else status_text(self._state)
            paused = self._state.paused
            session = self._session
            checked = self._session_checked
            shown = self._shown_session
            last = self._last
            blocked = self._blocked_doc == doc and doc is not None
        if hide:
            self._run(hide_args([hide]))
            if session == hide:
                session = None
            return
        if doc is None:
            return
        if not pane:
            if shown:
                self._hide(shown)
            return
        if not checked:
            resolved = self._resolve_session(pane)
            with self._lock:
                if self._doc != doc:
                    return
                self._session = resolved
                self._session_checked = True
                session = resolved
            if not session:
                if shown:
                    self._hide(shown)
                return
        if blocked or not text:
            return
        if shown and session and session != shown:
            self._hide(shown)
            shown = None
        if shown is None:
            if not session:
                return
            if self._blocked(session):
                with self._lock:
                    self._blocked_doc = doc
                return
            global_format = self._run(
                ["show-options", "-gv", "status-format[0]"]
            ).rstrip("\n")
            with self._lock:
                if self._doc != doc or self._state.doc != doc:
                    return
            self._run(show_args(text, paused, session, global_format))
            with self._lock:
                if self._doc == doc:
                    self._shown_session = session
                    self._last = (text, paused)
            return
        if (text, paused) != last:
            self._run(update_args(text, paused))
            with self._lock:
                if self._shown_session == shown and self._doc == doc:
                    self._last = (text, paused)

    def _loop(self) -> None:
        while True:
            with self._lock:
                hide_at = self._hide_at
            timeout = 0.1
            if hide_at is not None:
                timeout = min(timeout, max(0.0, hide_at - time.monotonic()))
            self._wake.wait(timeout)
            self._wake.clear()
            if self._stop:
                return
            try:
                self.process_once()
            except Exception:  # pragma: no cover - defensive
                log.exception("status bar update failed")

    # -- tmux helpers ------------------------------------------------------

    def _resolve_session(self, pane: str) -> str | None:
        out = self._run(
            ["display-message", "-p", "-t", pane, "#{session_id}"]
        )
        return out.strip() or None

    def _hide(self, session: str) -> None:
        self._run(hide_args([session]))
        with self._lock:
            if self._shown_session == session:
                self._shown_session = None
                self._last = ("", False)

    def _blocked(self, session: str) -> bool:
        """True when the session has its own status settings we did not set."""
        hint = self._run(
            ["show-options", "-t", session, "-v", "@tts-hint"]
        ).strip()
        if hint:
            return False  # ours (or a killed daemon's; startup hid it)
        status = self._run(
            ["show-options", "-t", session, "-v", "status"]
        ).strip()
        fmt = self._run(
            ["show-options", "-t", session, "-v", "status-format"]
        ).strip()
        if status or fmt:
            if session not in self._logged_blocked:
                self._logged_blocked.add(session)
                log.warning(
                    "session %s has its own status/status-format; "
                    "not showing the hint line",
                    session,
                )
            return True
        return False

    def _sessions_with_hint(self) -> list[str]:
        out = self._run(
            ["list-sessions", "-F", "#{session_id} #{@tts-hint}"]
        )
        sessions: list[str] = []
        for line in out.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1].strip():
                sessions.append(parts[0])
        return sessions

    def _cleanup_owned(self) -> None:
        pid = self._pid
        if pid is None:
            return
        sessions = self._sessions_with_hint()
        command = hide_command(sessions)
        command = (command + " ; " if command else "") + "set-option -gu @tts-owner"
        self._run(
            [
                "if-shell",
                "-F",
                "#{==:#{@tts-owner}," + str(pid) + "}",
                command,
            ]
        )
