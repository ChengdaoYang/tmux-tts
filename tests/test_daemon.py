"""daemon: socket protocol + playback state machine (FakeEngine + NullSink)."""

import asyncio
import os
import threading
import time

import numpy as np
import pytest

from tmux_tts import protocol
from tmux_tts.screen import Tmux
from tmux_tts.daemon import (
    Broadcaster,
    NullSink,
    Player,
    SynthResult,
    start_server,
    word_timings,
)

SAMPLERATE = 24000


class FakeEngine:
    """Silence with deterministic duration: word_seconds per word."""

    def __init__(self, word_seconds: float = 0.1):
        self.word_seconds = word_seconds
        self.calls = []

    def load(self) -> None:
        pass

    def ready(self) -> bool:
        return True

    def synth(self, text: str, voice: str, speed: float) -> SynthResult:
        self.calls.append((text, voice, speed))
        words = max(1, len(text.split()))
        samples = int(SAMPLERATE * self.word_seconds * words / max(speed, 0.1))
        return SynthResult(audio=np.zeros(samples, dtype=np.float32), tokens=None)


class RecordingSink(NullSink):
    def __init__(self):
        self.blocks = 0
        self.samples = 0

    def write(self, block: np.ndarray) -> None:
        self.blocks += 1
        self.samples += len(block)


class DaemonThread:
    def __init__(self, engine, sink):
        self.engine = engine
        self.sink = sink
        self.loop = None
        self.player = None
        self.error = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        loop = asyncio.new_event_loop()
        self.loop = loop
        asyncio.set_event_loop(loop)
        broadcaster = Broadcaster(loop)
        self.player = Player(self.engine, self.sink, broadcaster.publish)
        self.player.start()
        try:
            loop.run_until_complete(start_server(self.player, broadcaster))
        except BaseException as exc:  # pragma: no cover - setup failure
            self.error = exc
            self._ready.set()
            return
        self._ready.set()
        loop.run_forever()

    def start(self):
        self._thread.start()
        assert self._ready.wait(10), "daemon did not start"
        if self.error is not None:
            raise self.error

    def stop(self):
        if self.loop is not None:

            async def finish():
                tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                self.loop.stop()

            try:
                self.loop.call_soon_threadsafe(lambda: self.loop.create_task(finish()))
            except RuntimeError:  # pragma: no cover
                pass
        self._thread.join(5)
        if self.player is not None:
            self.player.shutdown()
        if self.loop is not None:
            self.loop.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    engine = FakeEngine()
    sink = RecordingSink()
    handle = DaemonThread(engine, sink)
    handle.start()
    try:
        yield handle
    finally:
        handle.stop()


def subscribe() -> protocol.Subscription:
    sub = protocol.Subscription()
    hello = sub.next(timeout=2.0)
    assert hello and hello.get("event") == "hello"
    return sub


def collect_until(sub, kind: str, timeout: float = 6.0) -> list[dict]:
    out: list[dict] = []
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ev = sub.next(timeout=max(0.01, end - time.monotonic()))
        if ev is None:
            continue
        out.append(ev)
        if ev.get("event") == kind:
            return out
    raise AssertionError(
        f"no {kind!r} event within {timeout}s, saw {[e.get('event') for e in out]}"
    )


def wait_for(sub, kind: str, timeout: float = 6.0, **fields) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        ev = sub.next(timeout=max(0.01, end - time.monotonic()))
        if ev is None:
            continue
        if ev.get("event") == kind and all(ev.get(k) == v for k, v in fields.items()):
            return ev
    raise AssertionError(f"no {kind!r} event matching {fields} within {timeout}s")


def test_word_timings_prefers_engine_timestamps():
    audio_tokens = [
        ("Hello", 0.325, 0.625),
        ("from", 0.625, 0.8),
        ("Kokoro", 0.8, 1.575),
        (".", 1.575, 1.775),
    ]
    timings = word_timings(
        "Hello from Kokoro.", ["Hello", "from", "Kokoro."], audio_tokens, 1.875
    )
    assert timings[0] == (0.325, 0.625)
    assert timings[1] == (0.625, 0.8)
    assert timings[2][0] == 0.8
    assert timings[2][1] >= 1.575


def test_word_timings_proportional_fallback():
    timings = word_timings("alpha beta gamma", ["alpha", "beta", "gamma"], None, 3.0)
    assert timings[0][0] == 0.0
    assert timings[0][1] == pytest.approx(3.0 * 5 / 14)
    assert timings[2][1] == pytest.approx(3.0)
    starts = [t[0] for t in timings]
    assert starts == sorted(starts)


def test_speak_emits_doc_sentence_words_done(env):
    sub = subscribe()
    try:
        reply = protocol.request(
            {
                "cmd": "speak",
                "text": "One two three. Four five.",
                "voice": "af_heart",
                "speed": 1.0,
            },
            timeout=30,
        )
        assert reply["ok"] and reply["sentences"] == 2
        events = collect_until(sub, "done")
    finally:
        sub.close()

    doc = [e for e in events if e.get("event") == "doc"][-1]
    assert doc["sentences"] == ["One two three.", "Four five."]

    seen: list[tuple] = []
    for ev in events:
        if ev["event"] == "word":
            seen.append(("word", ev["i"], ev["j"]))
        elif ev["event"] == "sentence":
            seen.append(("sentence", ev["i"]))
    words0 = [j for kind, i, j in [s for s in seen if s[0] == "word"] if i == 0]
    words1 = [s for s in seen if s[0] == "word" and s[1] == 1]
    assert words0 == [0, 1, 2]
    assert [s[2] for s in words1] == [0, 1]
    assert seen.index(("sentence", 0)) < seen.index(("word", 0, 0))
    assert seen.index(("sentence", 1)) < seen.index(("word", 1, 0))
    assert events[-1]["event"] == "done"

    # a subscriber that attaches after the end still learns that it is done
    late = subscribe()
    try:
        snapshot = [late.next(timeout=2.0) for _ in range(4)]
    finally:
        late.close()
    assert any(e and e.get("event") == "done" for e in snapshot)


def test_toggle_pauses_word_events(env):
    sub = subscribe()
    try:
        protocol.request(
            {"cmd": "speak", "text": "a b c d e f. g h i j k l.", "voice": "af_heart"}
        )
        wait_for(sub, "word", timeout=5.0)
        assert protocol.request({"cmd": "toggle"})["paused"] is True
        wait_for(sub, "state", paused=True)

        paused_events: list[dict] = []
        end = time.monotonic() + 0.25
        while time.monotonic() < end:
            ev = sub.next(timeout=max(0.01, end - time.monotonic()))
            if ev is None:
                break
            paused_events.append(ev)
        assert not [e for e in paused_events if e.get("event") == "word"]

        assert protocol.request({"cmd": "toggle"})["paused"] is False
        wait_for(sub, "state", paused=False)
        wait_for(sub, "word", timeout=3.0)

        assert protocol.request({"cmd": "stop"})["ok"] is True
        wait_for(sub, "closed", timeout=3.0)
    finally:
        sub.close()


def test_next_and_prev_change_sentence(env):
    sub = subscribe()
    try:
        protocol.request(
            {
                "cmd": "speak",
                "text": "one two three four. five six seven eight. nine ten eleven twelve.",
                "voice": "af_heart",
            }
        )
        wait_for(sub, "sentence", i=0)
        assert protocol.request({"cmd": "next"})["index"] == 1
        wait_for(sub, "sentence", i=1)
        status = protocol.request({"cmd": "status"})
        assert status["index"] == 1

        assert protocol.request({"cmd": "prev"})["index"] == 0
        wait_for(sub, "sentence", i=0)
        assert protocol.request({"cmd": "status"})["index"] == 0
    finally:
        sub.close()


def test_second_speak_replaces_first(env):
    sub = subscribe()
    try:
        first = protocol.request(
            {
                "cmd": "speak",
                "text": "alpha beta gamma delta. epsilon zeta eta theta. iota kappa lambda mu.",
                "voice": "af_heart",
            }
        )
        wait_for(sub, "sentence", i=0)
        second = protocol.request(
            {"cmd": "speak", "text": "Replacement only.", "voice": "af_heart"}
        )
        assert second["doc"] != first["doc"]
        events = collect_until(sub, "done", timeout=6.0)
        doc_events = [e for e in events if e.get("event") == "doc"]
        assert doc_events[0]["doc"] == second["doc"]
        assert doc_events[0]["sentences"] == ["Replacement only."]
        after = events[events.index(doc_events[0]) :]
        assert not [e for e in after if e.get("doc") == first["doc"]]
    finally:
        sub.close()


def test_status_reports_running(env):
    status = protocol.request({"cmd": "status"})
    assert status["ok"] is True
    assert status["ready"] is True
    assert status["speed"] == pytest.approx(1.0)


def test_speed_change_regenerates(env):
    def speeds() -> list[float]:
        return [speed for _, _, speed in env.engine.calls]

    def wait_until(predicate, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    sub = subscribe()
    try:
        protocol.request(
            {"cmd": "speak", "text": "one two three four five six.", "voice": "af_heart"},
            timeout=30,
        )
        wait_for(sub, "sentence", i=0, timeout=10)
        assert protocol.request({"cmd": "faster"}, timeout=10)["speed"] == pytest.approx(1.1)
        assert wait_until(lambda: 1.1 in speeds()), "look-ahead was not regenerated"
        assert protocol.request({"cmd": "slower"}, timeout=10)["speed"] == pytest.approx(1.0)
        assert wait_until(lambda: float(1.0) in speeds())
    finally:
        sub.close()


# --------------------------------------------------------------------------
# in-place highlight wiring


class FakeHighlighter:
    def __init__(self):
        self.binds: list[dict] = []
        self.events: list[dict] = []
        self.closed = False

    def bind(self, doc, pane, words, tokens, **options):
        self.binds.append(
            {"doc": doc, "pane": pane, "words": words, "tokens": tokens, **options}
        )

    def feed(self, event):
        self.events.append(event)

    def close(self):
        self.closed = True


def screen_payload(lines, *, start=0, end=None, enter=False):
    from tmux_tts.screen import words_from_lines

    words = words_from_lines(lines, first=start)
    return {
        "pane": "%1",
        "words": [w.to_dict() for w in words],
        "enter_copy_mode": enter,
        "start": start,
        "end": end,
        "selection": None,
    }


def wait_until(predicate, timeout: float = 6.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_speak_with_highlight_aligns_and_binds():
    hl = FakeHighlighter()
    player = Player(FakeEngine(), NullSink(), lambda event: None, highlighter=hl)
    reply = player.speak(
        "alpha beta.",
        "af_heart",
        1.0,
        screen_payload(["pane-prefix alpha beta"], start=3, end=3, enter=True),
    )
    assert reply["ok"]
    assert len(hl.binds) == 1
    bind = hl.binds[0]
    assert bind["pane"] == "%1"
    assert bind["enter_mode"] is True
    assert bind["tokens"] == [["alpha", "beta."]]
    assert bind["words"][(0, 0)].line == 3
    assert bind["words"][(0, 1)].key == "beta"
    # the bind reaches the highlighter before the first public event
    assert hl.events and hl.events[0]["event"] == "doc"


def test_speak_highlight_below_coverage_is_disabled():
    hl = FakeHighlighter()
    player = Player(FakeEngine(), NullSink(), lambda event: None, highlighter=hl)
    player.speak(
        "alpha beta gamma delta.",
        "af_heart",
        1.0,
        screen_payload(["completely unrelated output"], start=7, end=7),
    )
    assert hl.binds and hl.binds[0]["words"] == {}


def test_speak_without_highlight_does_not_bind():
    hl = FakeHighlighter()
    player = Player(FakeEngine(), NullSink(), lambda event: None, highlighter=hl)
    player.speak("plain text.", "af_heart", 1.0)
    assert hl.binds == []


def test_toggle_after_done_replays_from_sentence_zero():
    events: list[dict] = []
    player = Player(FakeEngine(word_seconds=0.02), NullSink(), events.append)
    player.start()
    try:
        player.speak("One two. Three four.", "af_heart", 1.0)
        assert wait_until(lambda: any(e.get("event") == "done" for e in events))
        assert player.status()["index"] == 1
        del events[:]
        assert player.toggle()["paused"] is False
        assert wait_until(
            lambda: any(e.get("event") == "sentence" for e in events)
        )
        first = next(e for e in events if e.get("event") == "sentence")
        assert first["i"] == 0
    finally:
        player.shutdown()


# --------------------------------------------------------------------------
# status-bar wiring


class FakeStatusBar:
    def __init__(self):
        self.events: list[dict] = []
        self.startups: list[int] = []

    def feed(self, event):
        self.events.append(event)

    def startup(self, pid):
        self.startups.append(pid)


def test_speak_and_stop_feed_the_status_bar():
    status = FakeStatusBar()
    player = Player(
        FakeEngine(word_seconds=0.02),
        NullSink(),
        lambda event: None,
        statusbar=status,
    )
    player.start()
    try:
        assert player.speak("One two. Three four.", "af_heart", 1.0)["ok"]
        assert wait_until(
            lambda: any(e.get("event") == "state" for e in status.events)
        )
        assert wait_until(
            lambda: any(e.get("event") == "sentence" for e in status.events)
        )
        assert player.stop()["ok"]
        assert any(e.get("event") == "closed" for e in status.events)
    finally:
        player.shutdown()


def test_a_request_with_a_socket_learns_it_and_starts_the_status_bar_once():
    status = FakeStatusBar()
    tmux = Tmux()
    player = Player(
        FakeEngine(word_seconds=0.02),
        NullSink(),
        lambda event: None,
        statusbar=status,
        tmux=tmux,
    )
    player.start()
    try:
        for _ in range(2):
            reply = player.dispatch(
                {
                    "cmd": "speak",
                    "text": "One two.",
                    "pane": "%7",
                    "tmux": "/tmp/tts-test.sock",
                }
            )
            assert reply["ok"]
        assert tmux.socket == "/tmp/tts-test.sock"
        assert status.startups == [os.getpid()]
    finally:
        player.shutdown()


def test_a_speak_pane_reaches_the_doc_event_without_a_highlight():
    events: list[dict] = []
    player = Player(FakeEngine(word_seconds=0.02), NullSink(), events.append)
    player.start()
    try:
        reply = player.dispatch(
            {"cmd": "speak", "text": "alpha beta.", "pane": "%7"}
        )
        assert reply["ok"]
        doc = next(e for e in events if e.get("event") == "doc")
        assert doc["pane"] == "%7"
    finally:
        player.shutdown()
