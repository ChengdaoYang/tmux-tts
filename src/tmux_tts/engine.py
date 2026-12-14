"""Kokoro engine and SoundCard sink.

Only the daemon imports this module; the CLI must stay free of torch.
Both imports are lazy so that ``import tmux_tts.engine`` is cheap and a
missing audio stack does not prevent synthesis.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np

from .daemon import SAMPLERATE, SynthResult

log = logging.getLogger("tmux_tts.engine")

__all__ = ["KokoroEngine", "SoundcardSink"]


class KokoroEngine:
    """Lazily loaded Kokoro-82M pipeline (CPU)."""

    def __init__(self, lang_code: str = "a", repo_id: str = "hexgrad/Kokoro-82M"):
        self._lang_code = lang_code
        self._repo_id = repo_id
        self._lock = threading.Lock()
        self._pipe: Any = None
        self._error: BaseException | None = None

    def ready(self) -> bool:
        return self._pipe is not None

    def load(self) -> None:
        with self._lock:
            if self._pipe is not None:
                return
            if self._error is not None:
                raise self._error
            try:
                from kokoro import KPipeline

                self._pipe = KPipeline(
                    lang_code=self._lang_code,
                    device="cpu",
                    repo_id=self._repo_id,
                )
                log.info("Kokoro pipeline loaded")
            except BaseException as exc:  # noqa: BLE001 - re-raised to callers
                self._error = exc
                raise

    def synth(self, text: str, voice: str, speed: float) -> SynthResult:
        if self._pipe is None:
            self.load()
        assert self._pipe is not None
        audio_parts: list[np.ndarray] = []
        tokens: list[tuple[str, float, float]] = []
        offset = 0.0
        for result in self._pipe(text, voice=voice or "af_heart", speed=float(speed)):
            raw = result.audio
            if hasattr(raw, "detach"):
                raw = raw.detach().cpu().numpy()
            audio = np.ascontiguousarray(raw, dtype=np.float32).reshape(-1)
            audio_parts.append(audio)
            for tok in getattr(result, "tokens", None) or []:
                start = getattr(tok, "start_ts", None)
                end = getattr(tok, "end_ts", None)
                if start is None or end is None:
                    continue
                tokens.append(
                    (str(getattr(tok, "text", "") or ""), offset + float(start), offset + float(end))
                )
            offset += len(audio) / SAMPLERATE
        if audio_parts:
            audio_out = np.concatenate(audio_parts).astype(np.float32, copy=False)
        else:
            audio_out = np.zeros(0, dtype=np.float32)
        return SynthResult(audio=audio_out, tokens=tokens or None)


class SoundcardSink:
    """Plays 24 kHz mono blocks through PulseAudio (WSLg)."""

    def __init__(self) -> None:
        self._player: Any = None
        self._speaker: Any = None

    def open(self, samplerate: int, blocksize: int) -> None:
        import soundcard as sc

        speaker = sc.default_speaker()
        if speaker is None:
            raise RuntimeError("no audio output device")
        self._speaker = speaker
        # A small blocksize keeps the PulseAudio buffer short, so pause/stop
        # and the word highlight stay close to the audio.
        player = speaker.player(
            samplerate=samplerate, channels=1, blocksize=max(256, blocksize)
        )
        player.__enter__()
        self._player = player

    def write(self, block: np.ndarray) -> None:
        if self._player is None:
            raise RuntimeError("sink is not open")
        self._player.play(np.ascontiguousarray(block, dtype=np.float32))

    def close(self) -> None:
        player, self._player = self._player, None
        if player is None:
            return
        try:
            player.__exit__(None, None, None)
        except Exception:  # pragma: no cover - device already gone
            log.exception("closing the PulseAudio stream failed")
