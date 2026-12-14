"""cli selection highlight staleness check (monkeypatched, no tmux)."""

from tmux_tts import cli
from tmux_tts.screen import Selection, words_from_lines


def _patch(monkeypatch, *, live_line: str, cell1: int = 100):
    calls: list[tuple[str, ...]] = []
    fallback = {
        "pane": "%1",
        "words": [],
        "enter_copy_mode": True,
        "start": -cli.REPLY_TAIL_LINES,
        "end": None,
        "selection": None,
    }
    selection = Selection(line0=10, cell0=0, line1=10, cell1=cell1)
    words = words_from_lines([live_line], first=10)
    monkeypatch.setattr(cli, "selection_bounds", lambda pane: selection)
    monkeypatch.setattr(
        cli, "capture_words", lambda pane, start=None, end=None: words
    )
    monkeypatch.setattr(
        cli, "_tmux", lambda *args, **kwargs: calls.append(args) or ""
    )
    monkeypatch.setattr(cli, "_reply_highlight", lambda pane: fallback)
    return calls, fallback


def test_selection_highlight_matches_the_live_capture(monkeypatch):
    calls, _fallback = _patch(
        monkeypatch, live_line="alpha5 beta5 gamma5", cell1=11
    )
    payload = cli._selection_highlight("%1", "alpha5 beta5")
    assert payload is not None
    assert payload["enter_copy_mode"] is False
    assert [w["key"] for w in payload["words"]] == ["alpha5", "beta5"]
    assert payload["start"] == 10 and payload["end"] == 10
    assert payload["selection"] == [10, 0, 10, 11]
    assert not any("cancel" in call for call in calls)


def test_selection_highlight_restarts_when_the_live_capture_differs(monkeypatch):
    calls, fallback = _patch(monkeypatch, live_line="alpha6 beta6")
    payload = cli._selection_highlight("%1", "alpha5 beta5")
    assert payload is fallback
    assert ("send-keys", "-t", "%1", "-X", "cancel") in calls
