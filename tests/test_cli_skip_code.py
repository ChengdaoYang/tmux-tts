"""cli: @tts-skip-code switches code blocks between read and cue."""

from __future__ import annotations

import argparse

import pytest

from tmux_tts import cli

RAW = "Before.\n\n```python\nx = 1\n```\n\nAfter."


def _install(monkeypatch, skip_value):
    captured: dict = {}

    def fake_opt(name, default=""):
        if name == "@tts-skip-code":
            return skip_value if skip_value is not None else default
        return {"@tts-voice": "af_heart", "@tts-speed": "1.0"}.get(name, default)

    def fake_speak(text, pane, voice, speed, highlight=None):
        captured["text"] = text
        captured["pane"] = pane
        return 0

    monkeypatch.setattr(cli, "_opt", fake_opt)
    monkeypatch.setattr(cli, "_speak", fake_speak)
    monkeypatch.setattr(cli, "_selection_highlight", lambda pane, selected: None)
    monkeypatch.setattr(cli, "_reply_highlight", lambda pane: None)
    return captured


@pytest.mark.parametrize(
    ("skip_value", "expected"),
    [
        ("off", "Before. x = 1. After."),
        (None, "Before. x = 1. After."),
        ("on", "Before. code block skipped. After."),
    ],
)
def test_cmd_speak_reads_or_skips_code(monkeypatch, skip_value, expected):
    captured = _install(monkeypatch, skip_value)
    args = argparse.Namespace(text=RAW, pane="%1", voice=None, speed=None)
    assert cli.cmd_speak(args) == 0
    assert captured["text"] == expected


@pytest.mark.parametrize(
    ("skip_value", "expected"),
    [
        ("off", "Before. x = 1. After."),
        (None, "Before. x = 1. After."),
        ("on", "Before. code block skipped. After."),
    ],
)
def test_cmd_reply_reads_or_skips_code(monkeypatch, skip_value, expected):
    captured = _install(monkeypatch, skip_value)
    monkeypatch.setattr(cli, "latest_reply", lambda pane: RAW)
    args = argparse.Namespace(pane="%1", voice=None, speed=None)
    assert cli.cmd_reply(args) == 0
    assert captured["text"] == expected
