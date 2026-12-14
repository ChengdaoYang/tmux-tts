"""tmux-tts daemon: unix-socket server + playback state machine.

The daemon is the only process that loads Kokoro.  Engine and Sink are
injected so the state machine can be tested with a fake synthesizer and a
silent sink.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import queue
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

import numpy as np

from . import protocol
from .align import MIN_COVERAGE, align, coverage
from .highlight import Highlighter
from .screen import ScreenWord, Selection, Tmux
from .statusbar import StatusBar
from .textprep import split_sentences

log = logging.getLogger("tmux_tts.daemon")

SAMPLERATE = 24000
BLOCK_SECONDS = 0.05
SPEED_MIN = 0.5
SPEED_MAX = 2.0
SPEED_STEP = 0.1
LOOKAHEAD = 2
TMUX_WATCH_SECONDS = 60.0


# --------------------------------------------------------------------------
# seams


@dataclass
class SynthResult:
    """One synthesized sentence: mono float32 audio + optional word timings."""

    audio: np.ndarray
    # (text, start_ts, end_ts) as returned by the engine, or None
    tokens: list[tuple[str, float, float]] | None = None


class Engine(Protocol):
    def load(self) -> None: ...

    def ready(self) -> bool: ...

    def synth(self, text: str, voice: str, speed: float) -> SynthResult: ...


class Sink(Protocol):
    def open(self, samplerate: int, blocksize: int) -> None: ...

    def write(self, block: np.ndarray) -> None: ...

    def close(self) -> None: ...


class NullSink:
    """Discards audio (tests, headless machines)."""

    def open(self, samplerate: int, blocksize: int) -> None:
        pass

    def write(self, block: np.ndarray) -> None:
        pass

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------
# word timing


def word_timings(
    sentence: str,
    tokens: list[str],
    audio_tokens: list[tuple[str, float, float]] | None,
    duration: float,
) -> list[tuple[float, float]]:
    """Per whitespace-token (start, end) seconds within ``duration``.

    Kokoro 0.9.4 reports start_ts/end_ts per (sub)word token; align those to
    the display tokens by character offset, and fall back to proportional
    allocation whenever a token cannot be matched.
    """
    n = len(tokens)
    if n == 0:
        return []
    duration = max(0.0, float(duration))
    spans: list[tuple[int, int, float, float]] = []
    low = sentence.lower()
    if audio_tokens and duration > 0:
        cursor = 0
        for raw_text, start, end in audio_tokens:
            text = (raw_text or "").strip().lower()
            if not text:
                continue
            pos = low.find(text, cursor)
            if pos < 0:
                pos = cursor
            spans.append((pos, pos + len(text), float(start), float(end)))
            cursor = pos + len(text)

    total_chars = sum(max(1, len(tok)) for tok in tokens)
    acc = 0.0
    timings: list[tuple[float, float] | None] = []
    cursor = 0
    for tok in tokens:
        lo = low.find(tok.lower(), cursor) if tok else -1
        if lo < 0:
            lo = cursor
        hi = lo + len(tok)
        cursor = hi
        hits = [s for (a, b, s, e) in spans if a < hi and b > lo]
        ends = [e for (a, b, s, e) in spans if a < hi and b > lo]
        if hits and duration > 0:
            timings.append((min(hits), max(ends)))
        else:
            start = duration * acc / total_chars
            acc += max(1, len(tok))
            timings.append((start, duration * acc / total_chars))

    out: list[tuple[float, float]] = []
    last = 0.0
    for start, end in timings:  # type: ignore[misc]
        start = min(max(start, last), duration)
        end = min(max(end, start), duration) if duration > 0 else start
        out.append((start, end))
        last = start
    return out


# --------------------------------------------------------------------------
# player


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _highlight_payload(
    highlight: Any,
) -> tuple[str, list[ScreenWord], bool, int | None, int | None, Selection | None]:
    """Parse the optional ``highlight`` field of a speak request."""
    if not isinstance(highlight, dict):
        return "", [], False, None, None, None
    pane = str(highlight.get("pane") or "")
    words: list[ScreenWord] = []
    raw = highlight.get("words")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                words.append(ScreenWord.from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
    raw_sel = highlight.get("selection")
    selection = (
        Selection.from_list(raw_sel)
        if isinstance(raw_sel, (list, tuple))
        else None
    )
    return (
        pane,
        words,
        bool(highlight.get("enter_copy_mode")),
        _int_or_none(highlight.get("start")),
        _int_or_none(highlight.get("end")),
        selection,
    )


@dataclass
class Doc:
    id: int
    sentences: list[str]
    tokens: list[list[str]]
    voice: str
    speed: float


class Player:
    """Owns the document, the playback thread and the synthesis worker."""

    def __init__(
        self,
        engine: Engine,
        sink: Sink,
        publish: Callable[[dict[str, Any]], None],
        *,
        highlighter: Any | None = None,
        statusbar: Any | None = None,
        tmux: Tmux | None = None,
        samplerate: int = SAMPLERATE,
        block_seconds: float = BLOCK_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._engine = engine
        self._sink = sink
        self._publish = publish
        self._highlight = highlighter
        self._status = statusbar
        self._tmux = tmux
        self.samplerate = samplerate
        self.block_samples = max(1, int(round(samplerate * block_seconds)))
        self._sleep = sleep
        self._clock = clock

        self._cond = threading.Condition()
        self._doc: Doc | None = None
        self._idx = 0
        self._paused = False
        self._speed = 1.0
        self._gen = 0
        self._next_doc_id = 0
        self._playing = False
        self._done = False
        self._shutdown = False

        self._cache: dict[tuple[int, int], SynthResult] = {}
        self._inflight: set[tuple[int, int]] = set()
        self._requests: queue.Queue[Any] = queue.Queue()

        self._sink_open = False
        self._highlight_state: dict[str, Any] | None = None
        self._play_thread = threading.Thread(
            target=self._run, name="tts-play", daemon=True
        )
        self._synth_thread = threading.Thread(
            target=self._synth_loop, name="tts-synth", daemon=True
        )
        self._started = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._synth_thread.start()
        self._play_thread.start()

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            self._cond.notify_all()
        self._requests.put(None)
        try:
            self._emit({"event": "closed"})
        except Exception:  # pragma: no cover
            pass
        self._play_thread.join(timeout=1.0)
        self._close_sink()
        if self._highlight is not None:
            try:
                self._highlight.close()
            except Exception:  # pragma: no cover
                log.exception("closing the highlighter failed")

    def _emit(self, event: dict[str, Any]) -> None:
        """Fan an event out to subscribers, the highlighter and the status bar."""
        try:
            self._publish(event)
        except Exception:  # pragma: no cover - broadcaster is defensive
            log.exception("publishing %r failed", event.get("event"))
        for name, target in (
            ("highlighter", self._highlight),
            ("status bar", self._status),
        ):
            if target is None:
                continue
            try:
                target.feed(event)
            except Exception:  # pragma: no cover - defensive
                log.exception("feeding the %s failed", name)

    def _close_sink(self) -> None:
        if self._sink_open:
            self._sink_open = False
            try:
                self._sink.close()
            except Exception:  # pragma: no cover - device gone
                log.exception("closing audio sink failed")

    def _ensure_sink(self) -> None:
        if self._sink_open:
            return
        try:
            self._sink.open(self.samplerate, self.block_samples)
        except Exception:
            log.exception("opening the audio sink failed; continuing silently")
            self._sink = NullSink()
            self._sink.open(self.samplerate, self.block_samples)
        self._sink_open = True

    # -- state -------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        doc = self._doc
        return {
            "event": "state",
            "paused": self._paused,
            "speed": round(self._speed, 2),
            "index": self._idx,
            "total": len(doc.sentences) if doc else 0,
            "playing": self._playing,
            "doc": doc.id if doc else None,
            "ready": bool(getattr(self._engine, "ready", lambda: True)()),
        }

    def status(self) -> dict[str, Any]:
        with self._cond:
            out = {"ok": True}
            out.update(self._state())
            out.pop("event", None)
            out["generation"] = self._gen
            return out

    def snapshot(self) -> list[dict[str, Any]]:
        """Events that describe the current state, for a new subscriber."""
        with self._cond:
            doc = self._doc
            if doc is None:
                return [self._state()]
            idx = min(self._idx, len(doc.sentences) - 1)
            events = [
                {
                    "event": "doc",
                    "doc": doc.id,
                    "sentences": list(doc.sentences),
                    "voice": doc.voice,
                    "speed": round(doc.speed, 2),
                },
                {
                    "event": "sentence",
                    "doc": doc.id,
                    "i": idx,
                    "tokens": list(doc.tokens[idx]),
                },
                self._state(),
            ]
            if self._done:
                events.append({"event": "done", "doc": doc.id})
            return events

    # -- commands ----------------------------------------------------------

    def speak(
        self,
        text: str,
        voice: str,
        speed: float,
        highlight: Any | None = None,
        pane: str = "",
    ) -> dict[str, Any]:
        sentences = split_sentences(text)
        if not sentences:
            return {"ok": False, "error": "nothing to speak"}
        speed = min(SPEED_MAX, max(SPEED_MIN, float(speed or 1.0)))
        tokens = [s.split() for s in sentences]
        hl_pane, words, enter_mode, start, end, sel = _highlight_payload(highlight)
        pane = pane or hl_pane
        mapping: dict[tuple[int, int], ScreenWord] = {}
        if words:
            mapping = align(tokens, words)
            if coverage(tokens, mapping) < MIN_COVERAGE:
                mapping = {}
        with self._cond:
            self._gen += 1
            self._next_doc_id += 1
            self._doc = Doc(
                id=self._next_doc_id,
                sentences=sentences,
                tokens=tokens,
                voice=voice or "af_heart",
                speed=speed,
            )
            self._idx = 0
            self._paused = False
            self._speed = speed
            self._done = False
            self._playing = True
            self._cache.clear()
            self._inflight.clear()  # worker results of the old gen are dropped
            self._cond.notify_all()
            doc = self._doc
            state = self._state()
        if pane and self._highlight is not None:
            self._highlight_state = {
                "doc": doc.id,
                "pane": pane,
                "words": mapping,
                "tokens": tokens,
                "enter_mode": enter_mode,
                "start": start,
                "end": end,
                "selection": sel,
            }
            self._bind_highlight(self._highlight_state)
        self._emit(
            {
                "event": "doc",
                "doc": doc.id,
                "sentences": list(doc.sentences),
                "voice": doc.voice,
                "speed": round(doc.speed, 2),
                "pane": pane,
            }
        )
        self._emit(state)
        return {"ok": True, "doc": doc.id, "sentences": len(sentences)}

    def _bind_highlight(self, data: dict[str, Any], *, replay: bool = False) -> None:
        if self._highlight is None:
            return
        try:
            self._highlight.bind(
                int(data["doc"]),
                str(data["pane"]),
                dict(data["words"]),
                data["tokens"],
                enter_mode=True if replay else bool(data.get("enter_mode")),
                start=data.get("start"),
                end=data.get("end"),
                selection=data.get("selection"),
            )
        except Exception:  # pragma: no cover - defensive
            log.exception("binding the highlighter failed")

    def toggle(self) -> dict[str, Any]:
        replay = False
        with self._cond:
            doc = self._doc
            if doc is None:
                return {"ok": False, "error": "no document"}
            if self._done:
                # toggle after the end replays the document from sentence 0
                self._idx = 0
                self._done = False
                self._paused = False
                self._playing = True
                self._gen += 1
                self._cache.clear()
                self._inflight.clear()
                replay = True
            else:
                self._paused = not self._paused
                if not self._paused:
                    self._done = False
            self._cond.notify_all()
            state = self._state()
        if replay and self._highlight_state is not None:
            self._bind_highlight(self._highlight_state, replay=True)
        self._emit(state)
        return {"ok": True, "paused": state["paused"]}

    def skip(self, delta: int) -> dict[str, Any]:
        with self._cond:
            doc = self._doc
            if doc is None:
                return {"ok": False, "error": "no document"}
            target = self._idx + delta
            if target < 0:
                target = 0
            if target >= len(doc.sentences):
                target = len(doc.sentences) - 1
            if target == self._idx and not self._done:
                return {"ok": True, "index": self._idx}
            self._idx = target
            self._done = False
            self._gen += 1
            self._cache.clear()
            self._inflight.clear()
            self._cond.notify_all()
            state = self._state()
        self._emit(state)
        return {"ok": True, "index": state["index"]}

    def next(self) -> dict[str, Any]:
        return self.skip(1)

    def prev(self) -> dict[str, Any]:
        return self.skip(-1)

    def _set_speed(self, value: float) -> dict[str, Any]:
        value = round(min(SPEED_MAX, max(SPEED_MIN, value)), 2)
        with self._cond:
            if self._doc is None:
                return {"ok": False, "error": "no document"}
            if value == round(self._speed, 2):
                return {"ok": True, "speed": value}
            self._speed = value
            self._gen += 1  # discard the look-ahead, regenerate this sentence
            self._cache.clear()
            self._inflight.clear()
            self._cond.notify_all()
            state = self._state()
        self._emit(state)
        return {"ok": True, "speed": value}

    def faster(self) -> dict[str, Any]:
        with self._cond:
            speed = self._speed
        return self._set_speed(speed + SPEED_STEP)

    def slower(self) -> dict[str, Any]:
        with self._cond:
            speed = self._speed
        return self._set_speed(speed - SPEED_STEP)

    def stop(self) -> dict[str, Any]:
        with self._cond:
            self._gen += 1
            self._doc = None
            self._idx = 0
            self._paused = False
            self._done = False
            self._playing = False
            self._highlight_state = None
            self._cache.clear()
            self._inflight.clear()
            self._cond.notify_all()
        self._emit({"event": "closed"})
        return {"ok": True}

    def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        sock = req.get("tmux")
        if sock and self._tmux is not None and self._tmux.learn(str(sock)):
            if self._status is not None:
                try:
                    self._status.startup(os.getpid())
                except Exception:  # pragma: no cover - defensive
                    log.exception("status bar startup failed")
        cmd = req.get("cmd")
        try:
            if cmd == "speak":
                return self.speak(
                    str(req.get("text") or ""),
                    str(req.get("voice") or "af_heart"),
                    float(req.get("speed") or 1.0),
                    req.get("highlight"),
                    pane=str(req.get("pane") or ""),
                )
            if cmd == "toggle":
                return self.toggle()
            if cmd == "next":
                return self.next()
            if cmd == "prev":
                return self.prev()
            if cmd == "faster":
                return self.faster()
            if cmd == "slower":
                return self.slower()
            if cmd == "stop":
                return self.stop()
            if cmd == "status":
                return self.status()
            return {"ok": False, "error": f"unknown command {cmd!r}"}
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("command failed: %s", req)
            return {"ok": False, "error": str(exc)}

    # -- synthesis ---------------------------------------------------------

    def _request(self, gen: int, doc: Doc, idx: int) -> None:
        if idx < 0 or idx >= len(doc.sentences):
            return
        key = (gen, idx)
        if key in self._cache or key in self._inflight:
            return
        self._inflight.add(key)
        # use the live speed, not the one the document started with
        self._requests.put((gen, doc, idx, doc.sentences[idx], doc.voice, self._speed))

    def _lookahead(self, gen: int, doc: Doc, idx: int) -> None:
        for k in range(idx, min(idx + 1 + LOOKAHEAD, len(doc.sentences))):
            self._request(gen, doc, k)

    def _synth_loop(self) -> None:
        while True:
            item = self._requests.get()
            if item is None:
                return
            gen, doc, idx, text, voice, speed = item
            with self._cond:
                if self._shutdown or gen != self._gen:
                    self._inflight.discard((gen, idx))
                    continue
            try:
                result = self._engine.synth(text, voice, speed)
            except Exception as exc:
                log.exception("synthesis failed")
                self._emit({"event": "error", "message": f"synthesis failed: {exc}"})
                result = SynthResult(
                    audio=np.zeros(int(self.samplerate * 0.3), dtype=np.float32),
                    tokens=None,
                )
            with self._cond:
                self._inflight.discard((gen, idx))
                if not self._shutdown and gen == self._gen:
                    self._cache[(gen, idx)] = result
                    self._cond.notify_all()

    def _take(self, gen: int, doc: Doc, idx: int) -> SynthResult | None:
        with self._cond:
            while True:
                if self._shutdown or self._gen != gen or self._doc is not doc:
                    return None
                if self._idx != idx:
                    return None
                cached = self._cache.pop((gen, idx), None)
                if cached is not None:
                    self._lookahead(gen, doc, idx + 1)
                    return cached
                self._request(gen, doc, idx)
                self._cond.wait(0.05)

    # -- playback ----------------------------------------------------------

    def _has_work(self) -> bool:
        doc = self._doc
        return (
            doc is not None
            and not self._done
            and self._idx < len(doc.sentences)
        )

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._shutdown and not self._has_work():
                    self._playing = False
                    self._cond.wait(0.1)
                if self._shutdown:
                    return
                doc, idx, gen = self._doc, self._idx, self._gen
                self._playing = True
            result = self._take(gen, doc, idx)
            if result is None:
                continue
            self._emit(
                {
                    "event": "sentence",
                    "doc": doc.id,
                    "i": idx,
                    "tokens": list(doc.tokens[idx]),
                }
            )
            if not self._play(gen, doc, idx, result):
                continue
            finished_doc: int | None = None
            with self._cond:
                if self._gen == gen and self._doc is doc and self._idx == idx:
                    if idx + 1 < len(doc.sentences):
                        self._idx = idx + 1
                        self._playing = True
                        self._cond.notify_all()
                    else:
                        self._playing = False
                        self._done = True
                        finished_doc = doc.id
            if finished_doc is not None:
                self._emit({"event": "done", "doc": finished_doc})
                with self._cond:
                    state = self._state()
                self._emit(state)
                self._close_sink()

    def _wait_if_paused(self, gen: int, doc: Doc, idx: int) -> str | bool:
        """False when playback must be abandoned."""
        waited = False
        with self._cond:
            while (
                self._paused
                and not self._shutdown
                and self._gen == gen
                and self._doc is doc
                and self._idx == idx
            ):
                waited = True
                self._cond.wait(0.05)
            if self._shutdown or self._gen != gen or self._doc is not doc:
                return False
            if self._idx != idx:
                return False
        return "resumed" if waited else "go"

    def _play(self, gen: int, doc: Doc, idx: int, result: SynthResult) -> bool:
        audio = np.ascontiguousarray(result.audio, dtype=np.float32).reshape(-1)
        n = len(audio)
        if n == 0:
            return True
        tokens = doc.tokens[idx]
        timings = word_timings(
            doc.sentences[idx], tokens, result.tokens, n / self.samplerate
        )
        self._ensure_sink()
        block = self.block_samples
        pos = 0
        next_word = 0
        nwords = len(tokens)
        anchor = self._clock()
        played = 0
        while pos < n:
            gate = self._wait_if_paused(gen, doc, idx)
            if gate is False:
                return False
            if gate == "resumed":
                anchor = self._clock()
                played = 0
            end = min(pos + block, n)
            limit = end / self.samplerate
            while next_word < nwords and timings[next_word][0] <= limit:
                self._emit(
                    {"event": "word", "doc": doc.id, "i": idx, "j": next_word}
                )
                next_word += 1
            self._sink.write(audio[pos:end])
            played += end - pos
            pos = end
            delay = anchor + played / self.samplerate - self._clock()
            if delay > 0:
                self._sleep(delay)
        while next_word < nwords:
            self._emit({"event": "word", "doc": doc.id, "i": idx, "j": next_word})
            next_word += 1
        return True


# --------------------------------------------------------------------------
# server


class Broadcaster:
    CLOSED = object()

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        for q in list(self._subs):
            try:
                self._loop.call_soon_threadsafe(self._put, q, event)
            except RuntimeError:  # loop closed
                self._subs.discard(q)

    @staticmethod
    def _put(q: asyncio.Queue, event: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()  # drop the oldest event (usually a word tick)
            except queue.Empty:  # pragma: no cover
                pass
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:  # pragma: no cover
            pass

    @classmethod
    def close_queue(cls, q: asyncio.Queue) -> None:
        """Tell a streaming subscriber that the connection is gone."""
        try:
            q.put_nowait(cls.CLOSED)
        except asyncio.QueueFull:  # pragma: no cover
            pass


async def _watch_eof(reader: asyncio.StreamReader, q: asyncio.Queue) -> None:
    """Unblock a subscriber when its client disconnects."""
    try:
        while await reader.read(4096):
            pass
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        Broadcaster.close_queue(q)


async def _handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    player: Player,
    broadcaster: Broadcaster,
    loop: asyncio.AbstractEventLoop,
) -> None:
    try:
        line = await reader.readline()
        if not line:
            return
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(req, dict):
            return
        if req.get("cmd") == "subscribe":
            q = broadcaster.subscribe()
            eof = asyncio.create_task(_watch_eof(reader, q))
            try:
                writer.write(protocol.encode({"ok": True, "event": "hello"}))
                for event in player.snapshot():
                    writer.write(protocol.encode(event))
                await writer.drain()
                while True:
                    event = await q.get()
                    if event is Broadcaster.CLOSED:
                        break
                    writer.write(protocol.encode(event))
                    await writer.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                eof.cancel()
                broadcaster.unsubscribe(q)
            return
        # speak() may load spaCy on first use: keep the event loop responsive.
        reply = await loop.run_in_executor(None, player.dispatch, req)
        writer.write(protocol.encode(reply))
        await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    except Exception:  # pragma: no cover - defensive
        log.exception("client handler failed")
    finally:
        try:
            writer.close()
        except Exception:
            pass


class AlreadyRunning(RuntimeError):
    """Another daemon owns the socket."""


async def start_server(
    player: Player,
    broadcaster: Broadcaster,
    path: Path | None = None,
) -> asyncio.AbstractServer:
    path = Path(path or protocol.socket_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:  # pragma: no cover
        pass
    if path.exists():
        if protocol.available(timeout=0.2):
            raise AlreadyRunning(f"another daemon is listening on {path}")
        path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(
        lambda r, w: _handle_client(
            r, w, player, broadcaster, asyncio.get_running_loop()
        ),
        path=str(path),
    )
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover
        pass
    return server


# --------------------------------------------------------------------------
# daemon process


def setup_logging(foreground: bool = False) -> None:
    protocol.runtime_dir().mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.FileHandler(protocol.log_path())]
    if foreground:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def _make_engine() -> Engine:
    from .engine import KokoroEngine

    return KokoroEngine()


def _make_sink() -> Sink:
    try:
        from .engine import SoundcardSink

        return SoundcardSink()
    except Exception:  # pragma: no cover - no pulse in the container
        log.exception("no audio output, falling back to a silent sink")
        return NullSink()


def _tmux_socket() -> str | None:
    tmux = os.environ.get("TMUX")
    if not tmux:
        return None
    return tmux.split(",")[0] or None


async def _watch_tmux(shutdown: Callable[[], None]) -> None:
    sock = _tmux_socket()
    if not sock:
        return
    while True:
        await asyncio.sleep(TMUX_WATCH_SECONDS)
        try:
            proc = await asyncio.create_subprocess_exec(
                "tmux",
                "-S",
                sock,
                "has-session",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            rc = await proc.wait()
        except (OSError, FileNotFoundError):
            continue
        if rc != 0:
            log.info("tmux server is gone, exiting")
            shutdown()
            return


def _clean_runtime_files() -> None:
    """Remove our socket/pid unless another daemon has taken them over."""
    try:
        pid = int(protocol.pid_path().read_text().strip())
    except (OSError, ValueError):
        pid = None
    if not protocol.available(timeout=0.2):
        try:
            protocol.socket_path().unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
    if pid == os.getpid():
        try:
            protocol.pid_path().unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass


async def _serve(foreground: bool = False) -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    broadcaster = Broadcaster(loop)
    engine = _make_engine()
    sink = _make_sink()
    tmux = Tmux(_tmux_socket())
    highlighter = Highlighter(run=tmux.run)
    statusbar = StatusBar(run=tmux.run)
    player = Player(
        engine,
        sink,
        broadcaster.publish,
        highlighter=highlighter,
        statusbar=statusbar,
        tmux=tmux,
    )
    if tmux.socket:
        statusbar.startup(os.getpid())  # drop a hint left by a killed daemon
    highlighter.start()
    statusbar.start()
    player.start()

    def warm() -> None:
        try:
            from .textprep import _nlp

            _nlp()  # sentence splitter is needed by the first speak
        except Exception:
            log.exception("loading the sentence splitter failed")
        try:
            engine.load()
            log.info("kokoro ready")
        except Exception:
            log.exception("loading kokoro failed")
            broadcaster.publish(
                {"event": "error", "message": "loading Kokoro failed (see daemon.log)"}
            )

    threading.Thread(target=warm, name="tts-warm", daemon=True).start()

    server = await start_server(player, broadcaster)
    protocol.pid_path().write_text(str(os.getpid()))
    log.info("daemon listening on %s (pid %d)", protocol.socket_path(), os.getpid())

    def shutdown() -> None:
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown)
        except (NotImplementedError, RuntimeError):  # pragma: no cover
            pass
    asyncio.create_task(_watch_tmux(shutdown))

    try:
        await stop_event.wait()
    finally:
        server.close()
        try:
            await server.wait_closed()
        except Exception:  # pragma: no cover
            pass
        player.shutdown()
        statusbar.close()
        _clean_runtime_files()
        log.info("daemon stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tmux-tts daemon")
    parser.add_argument("--foreground", action="store_true")
    args, _ = parser.parse_known_args(argv)
    setup_logging(foreground=args.foreground)
    try:
        asyncio.run(_serve(foreground=args.foreground))
    except AlreadyRunning as exc:
        log.info("%s", exc)
        return 0
    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        pass
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
