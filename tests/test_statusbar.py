"""statusbar: hint line, session show/hide, ownership, coalescing."""

from __future__ import annotations

import threading
import time

from tmux_tts.statusbar import (
    StatusBar,
    State,
    hide_args,
    hide_command,
    show_args,
    startup_args,
    status_text,
)


class Fake:
    """Just enough tmux to answer the queries the status bar makes."""

    def __init__(
        self,
        session: str = "$1",
        *,
        sessions: tuple[str, ...] = ("$1",),
        hint: dict[str, str] | None = None,
        global_format: str = "WINDOWLIST",
        session_status: str = "",
        session_format: str = "",
        session_hint: str = "",
    ):
        self.calls: list[list[str]] = []
        self.session = session
        self.sessions = list(sessions)
        self.hint = hint or {}
        self.global_format = global_format
        self.session_status = session_status
        self.session_format = session_format
        self.session_hint = session_hint
        self.if_shell: list[str] | None = None

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        cmd = args[0]
        if cmd == "display-message":
            return self.session + "\n"
        if cmd == "show-options":
            if "-v" in args:
                name = args[args.index("-v") + 1]
            else:
                name = args[-1]
            global_scope = "-g" in args or any(
                a in ("-gv", "-gqv") for a in args
            )
            if global_scope:
                if name == "status-format[0]":
                    return self.global_format + "\n"
                return "\n"
            if name == "status":
                return self.session_status + "\n"
            if name == "status-format":
                return self.session_format + "\n"
            if name == "@tts-hint":
                return self.session_hint + "\n"
            return "\n"
        if cmd == "list-sessions":
            return "".join(
                f"{s} {self.hint.get(s, '')}\n" for s in self.sessions
            )
        if cmd == "if-shell":
            self.if_shell = args
            return ""
        return ""

    # -- helpers -----------------------------------------------------------

    def sets(self) -> list[list[str]]:
        return [c for c in self.calls if c and c[0] == "set-option"]

    def last_set(self) -> list[str]:
        return self.sets()[-1]


def bar(run: Fake | None = None, linger: float = 5.0) -> tuple[Fake, StatusBar]:
    fake = run or Fake()
    return fake, StatusBar(run=fake, linger=linger)


def state_event(**fields) -> dict:
    event = {
        "event": "state",
        "doc": 1,
        "paused": False,
        "speed": 1.0,
        "index": 0,
        "total": 5,
        "ready": True,
    }
    event.update(fields)
    return event


def doc_event(pane: str = "%1", doc: int = 1) -> dict:
    return {"event": "doc", "doc": doc, "pane": pane}


def show(fake: Fake, status: StatusBar, text_index: int = 0, **state) -> None:
    status.feed(doc_event())
    status.feed(state_event(index=text_index, **state))
    status.process_once()


# -- formatting -------------------------------------------------------------


def test_status_text_playing():
    assert status_text(State(doc=1, speed=1.2, index=2, total=12)) == "TTS 1.2x 3/12"


def test_status_text_paused():
    state = State(doc=1, paused=True, speed=1.0, index=0, total=3)
    assert status_text(state) == "TTS paused 1.0x 1/3"


def test_status_text_loading():
    assert status_text(State(doc=1, ready=False, total=5)) == "TTS loading"


def test_status_text_without_document():
    assert status_text(State()) == ""
    assert status_text(None) == ""


# -- the hint line ----------------------------------------------------------


def test_doc_with_a_pane_resolves_the_session_and_shows():
    fake, status = bar()
    show(fake, status, text_index=2)
    assert fake.calls[0][0] == "display-message"
    shown = fake.last_set()
    assert "TTS 1.0x 3/5" in shown
    assert shown[-2:] == ["status", "2"]
    assert ["-t", "$1", "@tts-hint", "1"] == shown[
        shown.index("-t") : shown.index("-t") + 4
    ]


def test_state_index_is_used_immediately_even_while_paused():
    fake, status = bar()
    status.feed(doc_event())
    status.feed(state_event(index=2, paused=True))
    status.process_once()
    assert "TTS paused 1.0x 3/5" in fake.last_set()


def test_playing_unsets_paused_and_paused_sets_it():
    fake, status = bar()
    show(fake, status)
    assert "-gu" in fake.last_set()
    assert "@tts-paused" in fake.last_set()
    fake.calls.clear()
    status.feed(state_event(paused=True, index=1))
    status.process_once()
    update = fake.last_set()
    assert "TTS paused 1.0x 2/5" in update
    assert update[-2:] == ["@tts-paused", "1"]


def test_repeated_identical_state_makes_no_extra_calls():
    fake, status = bar()
    show(fake, status)
    count = len(fake.calls)
    status.feed(state_event())
    status.process_once()
    assert len(fake.calls) == count


def test_word_events_make_no_calls():
    fake, status = bar()
    for j in range(100):
        status.feed({"event": "word", "doc": 1, "i": 0, "j": j})
    status.process_once()
    assert fake.calls == []


def test_no_pane_shows_no_line():
    fake, status = bar()
    status.feed(doc_event(pane=""))
    status.feed(state_event())
    status.process_once()
    assert fake.sets() == []


def test_a_session_with_its_own_status_is_left_alone():
    fake, status = bar(Fake(session_status="2"))
    show(fake, status)
    assert fake.sets() == []


def test_a_new_document_in_another_session_hides_the_old_line():
    fake, status = bar()
    show(fake, status)
    assert "status" in fake.last_set()
    fake.calls.clear()
    fake.session = "$2"
    status.feed(doc_event(doc=2))
    status.feed(state_event(doc=2))
    status.process_once()
    hide = [c for c in fake.calls if c[0] == "set-option" and "-u" in c]
    assert hide, "the old session was not hidden"
    assert any("$1" in c for c in hide)
    show2 = fake.last_set()
    assert "$2" in show2
    assert show2[-2:] == ["status", "2"]


# -- linger -----------------------------------------------------------------


def test_done_hides_after_the_linger():
    fake, status = bar(linger=0)
    show(fake, status)
    fake.calls.clear()
    status.feed({"event": "done", "doc": 1})
    time.sleep(0.01)
    status.process_once()
    hidden = fake.last_set()
    assert hidden == hide_args(["$1"])


def test_a_new_document_within_the_linger_keeps_the_line():
    fake, status = bar(linger=5.0)
    show(fake, status)
    fake.calls.clear()
    status.feed({"event": "done", "doc": 1})
    status.feed(doc_event(doc=2))
    status.feed(state_event(doc=2, index=0))
    status.process_once()
    assert not [c for c in fake.calls if c[0] == "set-option" and "-u" in c]


def test_closed_schedules_the_hide_too():
    fake, status = bar(linger=0)
    show(fake, status)
    fake.calls.clear()
    status.feed({"event": "closed"})
    time.sleep(0.01)
    status.process_once()
    assert fake.last_set() == hide_args(["$1"])


# -- ownership --------------------------------------------------------------


def test_startup_hides_sessions_with_a_hint_and_sets_owner():
    fake, status = bar(
        Fake(sessions=("$1", "$2"), hint={"$1": "1"})
    )
    status.startup(1234)
    call = fake.last_set()
    assert call == startup_args(["$1"], 1234)
    assert "$2" not in call
    assert call[-2:] == ["@tts-owner", "1234"]


def test_close_sends_the_owner_guard():
    fake, status = bar(Fake(sessions=("$1",), hint={"$1": "1"}))
    status.startup(1234)
    status.close()
    assert fake.if_shell is not None
    assert fake.if_shell[:2] == ["if-shell", "-F"]
    assert "#{==:#{@tts-owner},1234}" in fake.if_shell[2]
    command = fake.if_shell[3]
    assert "set-option -u -t '$1' status" in command
    assert "set-option -gu @tts-owner" in command


def test_close_without_startup_does_nothing():
    fake, status = bar()
    status.close()
    assert fake.calls == []


def test_hide_command_quotes_session_ids():
    command = hide_command(["$0"])
    assert "-t '$0'" in command
    assert "status-format" in command
    assert command.endswith("set-option -gu @tts-paused")


# -- locking ----------------------------------------------------------------


def test_concurrent_feeds_do_not_raise_or_corrupt():
    fake, status = bar()
    show(fake, status)

    def feed(kind: str, doc: int) -> None:
        for i in range(500):
            status.feed(
                {
                    "event": kind,
                    "doc": doc,
                    "i": i % 5,
                    "index": i % 5,
                    "paused": bool(i % 2),
                    "speed": 1.0,
                    "total": 5,
                    "ready": True,
                }
            )

    threads = [
        threading.Thread(target=feed, args=("state", 1)),
        threading.Thread(target=feed, args=("sentence", 1)),
        threading.Thread(target=feed, args=("state", 1)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    status.feed(state_event(index=2))
    status.process_once()
    assert "TTS 1.0x 3/5" in fake.last_set()
