"""Copy-mode integration against a real, isolated tmux server.

This is the go/no-go probe from the v2 plan kept as a regression test: it
verifies the coordinate system (``#{selection_start_y}`` is the line index of
``capture-pane -S - -E -``) and that :class:`Highlighter`'s command chain puts
a one-word selection exactly on a normal line, a wrapped continuation line,
a CJK line, and a line deep in history.
"""

from __future__ import annotations

import os
import pathlib
import shlex
import shutil
import subprocess
import time

import pytest

from tmux_tts.highlight import Highlighter, target_row
from tmux_tts.screen import ScreenWord, capture_line, layout, words_from_lines

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is not installed"
)

SHORT = "SHORT-AAA " + " ".join(f"w{i:02d}" for i in range(1, 30))
CJK = "CJK 你好世界 测试文本 结束"


class Server:
    def __init__(self) -> None:
        self.name = f"tts-test-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        self.pane = ""

    def run(self, args) -> str:
        proc = subprocess.run(
            ["tmux", "-L", self.name, *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout

    def start(self) -> None:
        self.run(
            [
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "tts",
                "-x",
                "80",
                "-y",
                "24",
                "bash --norc --noprofile",
            ]
        )
        self.pane = self.run(
            ["display-message", "-p", "-t", "tts", "#{pane_id}"]
        ).strip()
        assert self.pane, "no pane"

    def send(self, text: str) -> None:
        self.run(["send-keys", "-t", self.pane, text, "Enter"])

    def capture(self, start: str = "-", end: str = "-") -> str:
        return self.run(
            ["capture-pane", "-p", "-t", self.pane, "-S", start, "-E", end]
        )

    def wait_for(self, needle: str, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle in self.capture():
                return True
            time.sleep(0.05)
        return False

    def display(self, fmt: str) -> str:
        return self.run(["display-message", "-p", "-t", self.pane, fmt]).strip()

    def kill(self) -> None:
        self.run(["kill-server"])
        # tmux 3.2a leaves the socket file behind after kill-server
        tmp = os.environ.get("TMUX_TMPDIR") or f"/tmp/tmux-{os.getuid()}"
        try:
            (pathlib.Path(tmp) / self.name).unlink()
        except OSError:
            pass


@pytest.fixture
def server():
    srv = Server()
    try:
        srv.start()
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        pytest.skip(f"cannot start an isolated tmux server: {exc}")
    try:
        srv.send("echo READY-MARKER")
        assert srv.wait_for("READY-MARKER"), "the pane's shell never started"
        srv.send("for i in $(seq 1 200); do echo line-$i-marker; done")
        assert srv.wait_for("line-200-marker")
        srv.send(
            'for p in $(seq 1 12); do echo; echo; '
            'echo "para$p alpha$p beta$p gamma$p delta$p"; done'
        )
        assert srv.wait_for("delta12")
        srv.send(f"echo; echo; echo '{SHORT}'")
        # the echoed SHORT command wraps into the row 8 above the CJK line;
        # one extra blank keeps the CJK top view row blank
        srv.send(f"echo; echo; echo; echo '{CJK}'")
        srv.send("for i in $(seq 1 60); do echo tail-$i; done")
        assert srv.wait_for("tail-60")
        yield srv
    finally:
        srv.kill()


def _targets(lines: list[str]) -> list[tuple[str, str]]:
    """(key, expected text) for the words we will walk to."""
    words = words_from_lines(lines)
    keys = ["line1marker", "line42marker", "shortaaa", "w19", "你好世界"]
    expected = {
        "line1marker": "line-1-marker",
        "line42marker": "line-42-marker",
        "shortaaa": "SHORT-AAA",
        "w19": "w19",
        "你好世界": "你好世界",
    }
    out = []
    for key in keys:
        hits = [w for w in words if w.key == key]
        assert hits, f"missing screen word {key!r}"
        # the shell echoes the command before printing its output: use the
        # last occurrence (the actual payload line)
        out.append((key, expected[key], hits[-1]))
    return out


def _wait_for_file(path, timeout: float = 3.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size:
            return path.read_text()
        time.sleep(0.02)
    return path.read_text() if path.exists() else ""


def _word_text(line: str, col: int) -> str:
    """The raw token that starts at cursor stop ``col`` on ``line``."""
    lay = layout(line)
    start = next(i for i in range(len(line) + 1) if lay.stops[i] >= col)
    return line[start:].split()[0]


def _blank_top_targets(lines: list[str], rows: int) -> list[tuple[str, ScreenWord]]:
    """Words whose top view row (target line minus target_row) is blank."""
    words = words_from_lines(lines)
    want = target_row(rows)
    keys = [
        "alpha1", "gamma2", "delta3", "alpha5", "gamma7", "delta9",
        "w19", "w20", "w22", "w25", "w27",
        "你好世界", "测试文本", "结束",
    ]
    out = []
    for key in keys:
        hits = [w for w in words if w.key == key]
        if not hits:
            continue
        word = hits[-1]
        top = word.line - want
        if 0 <= top < len(lines) and not lines[top].strip():
            out.append((key, word))
    return out


def _copy_selection(server, path) -> str:
    server.run(
        [
            "send-keys",
            "-t",
            server.pane,
            "-X",
            "copy-pipe-no-clear",
            f"cat > {shlex.quote(str(path))}",
        ]
    )
    return _wait_for_file(path)


def test_highlight_lands_on_each_word(server, tmp_path):
    lines = server.capture().splitlines()
    targets = _targets(lines)
    words = {key: word for key, _, word in targets}
    history = int(server.display("#{history_size}"))
    rows = int(server.display("#{pane_height}"))
    assert rows == 24

    # the coordinate system: selection_start_y is the capture line index
    assert capture_line(server.pane, words["line1marker"].line, server.run) == "line-1-marker"
    deep = words["line1marker"].line
    assert deep < history - 100, "the deep target should be well inside history"

    highlighter = Highlighter(run=server.run, message=False)
    mapping = {(0, j): word for j, (_, _, word) in enumerate(targets)}
    highlighter.bind(
        1,
        server.pane,
        mapping,
        [["x"] * len(targets)],
        enter_mode=True,
        start=0,
        end=None,
        selection=None,
    )
    highlighter.process_once()  # the bind

    try:
        for j, (key, expected, word) in enumerate(targets):
            highlighter.feed({"event": "word", "doc": 1, "i": 0, "j": j})
            highlighter.process_once()

            sy = int(server.display("#{selection_start_y}"))
            in_mode = server.display("#{pane_in_mode}")
            assert in_mode == "1", f"{key}: the pane is not in copy mode"
            assert sy == word.line, (
                f"{key}: selection_start_y={sy} != capture line {word.line}"
            )

            path = tmp_path / f"sel-{key}.txt"
            copied = _copy_selection(server, path)
            assert copied == expected, f"{key}: selected {copied!r}"
    finally:
        highlighter.feed({"event": "done", "doc": 1})
        highlighter.process_once()
        highlighter.close()

    assert server.display("#{pane_in_mode}") == "0", "the pane did not go live"


def test_highlight_with_a_blank_top_row(server, tmp_path):
    """Top row blank: tmux 3.2a keeps stale lastcx through cursor-down."""
    lines = server.capture().splitlines()
    rows = int(server.display("#{pane_height}"))
    targets = _blank_top_targets(lines, rows)
    assert len(targets) >= 4, f"need four blank-top targets, got {targets}"
    assert any(
        key.startswith("w") and key[1:].isdigit() and int(key[1:]) >= 19
        for key, _ in targets
    ), "need a wrapped continuation word"
    assert any(key in ("你好世界", "测试文本", "结束") for key, _ in targets), (
        "need a CJK word"
    )

    for flow in ("fresh", "user-moved"):
        if flow == "user-moved":
            server.run(["send-keys", "-t", server.pane, "-X", "cancel"])
            server.run(["copy-mode", "-t", server.pane])
            server.run(["send-keys", "-t", server.pane, "-X", "top-line"])
            server.run(["send-keys", "-t", server.pane, "-X", "end-of-line"])
            server.run(
                ["send-keys", "-t", server.pane, "-N", "3", "-X", "cursor-down"]
            )
        highlighter = Highlighter(run=server.run, message=False)
        mapping = {(0, j): word for j, (_, word) in enumerate(targets)}
        highlighter.bind(
            1,
            server.pane,
            mapping,
            [["x"] * len(targets)],
            enter_mode=flow == "fresh",
            start=0,
            end=None,
            selection=None,
        )
        highlighter.process_once()
        try:
            for j, (key, word) in enumerate(targets):
                highlighter.feed({"event": "word", "doc": 1, "i": 0, "j": j})
                highlighter.process_once()

                text = _word_text(lines[word.line], word.col)
                path = tmp_path / f"blank-{flow}-{key}.txt"
                copied = _copy_selection(server, path)
                assert copied == text, f"{flow}/{key}: selected {copied!r}"
        finally:
            highlighter.feed({"event": "done", "doc": 1})
            highlighter.process_once()
            highlighter.close()

    assert server.display("#{pane_in_mode}") == "0", "the pane did not go live"


def test_highlight_survives_the_status_line_resize(server, tmp_path):
    """Adding the hint line resizes the pane; the walk must keep up."""
    if shutil.which("script") is None:  # pragma: no cover
        pytest.skip("script(1) is needed to attach a client and resize")
    lines = server.capture().splitlines()
    targets = _targets(lines)
    rows_before = int(server.display("#{pane_height}"))
    highlighter = Highlighter(run=server.run, message=False)
    mapping = {(0, j): word for j, (_, _, word) in enumerate(targets)}
    highlighter.bind(
        1,
        server.pane,
        mapping,
        [["x"] * len(targets)],
        enter_mode=True,
        start=0,
        end=None,
        selection=None,
    )
    highlighter.process_once()
    client = None

    def walk(j: int, key: str, expected: str, tag: str) -> None:
        highlighter.feed({"event": "word", "doc": 1, "i": 0, "j": j})
        highlighter.process_once()
        path = tmp_path / f"resize-{tag}-{key}.txt"
        copied = _copy_selection(server, path)
        assert copied == expected, f"{tag}/{key}: selected {copied!r}"

    try:
        for j, (key, expected, _word) in enumerate(targets[:2]):
            walk(j, key, expected, "before")

        # A detached window does not shrink for a status-line change; attach
        # a client on a real pty first (80x24, like the test session).
        client = subprocess.Popen(
            ["script", "-qfc", f"tmux -L {server.name} attach -t tts", "/dev/null"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not server.run(
            ["list-clients", "-F", "#{client_name}"]
        ).strip():
            time.sleep(0.05)
        assert server.run(["list-clients"]).strip(), "no client attached"

        server.run(["set-option", "-t", "tts", "status", "2"])
        time.sleep(0.4)
        rows_after = int(server.display("#{pane_height}"))
        assert rows_after < rows_before, (
            f"the pane did not shrink ({rows_before} -> {rows_after})"
        )

        for j, (key, expected, _word) in enumerate(targets[2:4], start=2):
            walk(j, key, expected, "after")
    finally:
        try:
            highlighter.feed({"event": "done", "doc": 1})
            highlighter.process_once()
            highlighter.close()
        finally:
            if client is not None:
                client.terminate()
                try:
                    client.wait(timeout=3)
                except subprocess.TimeoutExpired:  # pragma: no cover
                    client.kill()


def test_highlight_survives_the_status_line_resize_mid_screen(server, tmp_path):
    """Resize with the prompt above the last row: copy mode's frozen history
    differs from the pane's after a shrink (tmux 3.2a eat_empty split)."""
    if shutil.which("script") is None:  # pragma: no cover
        pytest.skip("script(1) is needed to attach a client and resize")
    server.send('clear; for i in 1 2 3 4 5 6; do echo "row$i tgt$i x"; done')
    assert server.wait_for("tgt6"), "the rows never printed"
    lines = server.capture().splitlines()
    words = words_from_lines(lines)
    targets = []
    for key in (f"tgt{i}" for i in range(1, 7)):
        hits = [w for w in words if w.key == key]
        assert hits, f"missing screen word {key!r}"
        # the shell echoes the command too; the payload is the last occurrence
        targets.append((key, key, hits[-1]))

    rows_before = int(server.display("#{pane_height}"))
    cursor_y = int(server.display("#{cursor_y}"))
    assert cursor_y < rows_before - 1, (
        f"the cursor must sit above the last row: cursor_y={cursor_y}, "
        f"pane_height={rows_before}"
    )

    highlighter = Highlighter(run=server.run, message=False)
    mapping = {(0, j): word for j, (_, _, word) in enumerate(targets)}
    highlighter.bind(
        1,
        server.pane,
        mapping,
        [["x"] * len(targets)],
        enter_mode=True,
        start=0,
        end=None,
        selection=None,
    )
    highlighter.process_once()
    client = None

    def walk(j: int, key: str, expected: str, tag: str) -> None:
        highlighter.feed({"event": "word", "doc": 1, "i": 0, "j": j})
        highlighter.process_once()
        path = tmp_path / f"mid-{tag}-{j}.txt"
        copied = _copy_selection(server, path)
        assert copied == expected, f"{tag}/{key}: selected {copied!r}"

    try:
        walk(0, *targets[0][:2], "before")

        client = subprocess.Popen(
            ["script", "-qfc", f"tmux -L {server.name} attach -t tts", "/dev/null"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not server.run(
            ["list-clients", "-F", "#{client_name}"]
        ).strip():
            time.sleep(0.05)
        assert server.run(["list-clients"]).strip(), "no client attached"

        server.run(["set-option", "-t", "tts", "status", "2"])
        time.sleep(0.4)
        rows_after = int(server.display("#{pane_height}"))
        assert rows_after < rows_before, (
            f"the pane did not shrink ({rows_before} -> {rows_after})"
        )

        for j, (key, expected, _word) in enumerate(targets[1:], start=1):
            walk(j, key, expected, "after")
    finally:
        try:
            highlighter.feed({"event": "done", "doc": 1})
            highlighter.process_once()
            highlighter.close()
        finally:
            if client is not None:
                client.terminate()
                try:
                    client.wait(timeout=3)
                except subprocess.TimeoutExpired:  # pragma: no cover
                    client.kill()


_TUI_SOURCE = r'''import os, signal, sys, time
LINES = []
for p in range(1, 9):
    LINES += [f"para{p} alpha{p} beta{p} gamma{p}", ""]
def draw(*_):
    rows = os.get_terminal_size(sys.stdout.fileno()).lines
    body = (LINES + ["> input box", "footer status"])[-rows:]
    top = rows - len(body)
    out = ["\x1b[2J"] + [f"\x1b[{top + i + 1};1H{l}" for i, l in enumerate(body)]
    out.append(f"\x1b[{rows - 1};3H")
    sys.stdout.write("".join(out)); sys.stdout.flush()
sys.stdout.write("\x1b[?1049h"); draw()
signal.signal(signal.SIGWINCH, draw)
while True:
    time.sleep(1)
'''


def _attach(server, session: str = "tts"):
    if shutil.which("script") is None:  # pragma: no cover
        pytest.skip("script(1) is needed to attach a client")
    client = subprocess.Popen(
        ["script", "-qfc", f"tmux -L {server.name} attach -t {session}", "/dev/null"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not server.run(
        ["list-clients", "-F", "#{client_name}"]
    ).strip():
        time.sleep(0.05)
    assert server.run(["list-clients"]).strip(), "no client attached"
    return client


def _detach(client) -> None:
    if client is None:
        return
    client.terminate()
    try:
        client.wait(timeout=3)
    except subprocess.TimeoutExpired:  # pragma: no cover
        client.kill()


def _pick_last(server, keys: list[str]) -> list[ScreenWord]:
    words = words_from_lines(server.capture().splitlines())
    out = []
    for key in keys:
        hits = [w for w in words if w.key == key]
        assert hits, f"missing screen word {key!r}"
        out.append(hits[-1])
    return out


def _sentence(highlighter, i: int) -> None:
    highlighter.feed({"event": "sentence", "doc": 1, "i": i})
    highlighter.process_once()


def _walk(server, highlighter, tmp_path, name, i, j, expected) -> None:
    highlighter.feed({"event": "word", "doc": 1, "i": i, "j": j})
    highlighter.process_once()
    path = tmp_path / f"{name}-{i}-{j}.txt"
    copied = _copy_selection(server, path)
    assert copied == expected, f"{name}/sentence{i}/word{j}: selected {copied!r}"


def test_highlight_stays_on_the_frozen_snapshot_after_an_alt_screen_redraw(
    server, tmp_path
):
    """Alt-screen app redraws when the hint line shrinks the pane; the map
    must stay in the copy-mode snapshot's coordinates."""
    app = tmp_path / "tui.py"
    app.write_text(_TUI_SOURCE)
    server.send(f"exec python3 {shlex.quote(str(app))}")
    assert server.wait_for("footer status"), "the app never drew"
    client = None
    highlighter = None
    try:
        client = _attach(server)
        time.sleep(0.3)
        targets = _pick_last(server, ["alpha5", "beta5", "alpha7", "beta7"])
        server.run(["copy-mode", "-t", server.pane])
        highlighter = Highlighter(run=server.run, message=False)
        highlighter.bind(
            1,
            server.pane,
            {
                (0, 0): targets[0],
                (0, 1): targets[1],
                (1, 0): targets[2],
                (1, 1): targets[3],
            },
            [["alpha5", "beta5"], ["alpha7", "beta7"]],
            enter_mode=False,
        )
        highlighter.process_once()

        _sentence(highlighter, 0)
        _walk(server, highlighter, tmp_path, "alt", 0, 0, "alpha5")
        server.run(["set-option", "-t", "tts", "status", "2"])
        time.sleep(0.5)
        _walk(server, highlighter, tmp_path, "alt", 0, 1, "beta5")
        _sentence(highlighter, 1)
        _walk(server, highlighter, tmp_path, "alt", 1, 0, "alpha7")
        _walk(server, highlighter, tmp_path, "alt", 1, 1, "beta7")
    finally:
        if highlighter is not None:
            highlighter.feed({"event": "done", "doc": 1})
            highlighter.process_once()
            highlighter.close()
        _detach(client)


def test_highlight_stays_on_the_frozen_snapshot_after_a_history_trim(
    server, tmp_path
):
    """New output trims the live history while reading; the frozen copy-mode
    snapshot does not move, so the map must not be shifted."""
    server.run(["set-option", "-g", "history-limit", "100"])
    pane = server.run(
        [
            "new-window",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            "tts",
            "bash --norc --noprofile",
        ]
    ).strip()
    assert pane, "no second pane"
    server.pane = pane
    server.send(
        'seq 1 90; for p in 1 2 3 4 5 6; do echo "para$p alpha$p beta$p"; done; seq 1 30'
    )
    assert server.wait_for("para6"), "the payload never printed"
    time.sleep(0.5)
    targets = _pick_last(server, ["alpha2", "beta2", "alpha5", "beta5"])
    server.run(["copy-mode", "-t", server.pane])
    highlighter = Highlighter(run=server.run, message=False)
    try:
        highlighter.bind(
            1,
            server.pane,
            {
                (0, 0): targets[0],
                (0, 1): targets[1],
                (1, 0): targets[2],
                (1, 1): targets[3],
            },
            [["alpha2", "beta2"], ["alpha5", "beta5"]],
            enter_mode=False,
        )
        highlighter.process_once()

        _sentence(highlighter, 0)
        _walk(server, highlighter, tmp_path, "trim", 0, 0, "alpha2")
        _walk(server, highlighter, tmp_path, "trim", 0, 1, "beta2")
        tty = server.display("#{pane_tty}")
        with open(tty, "w") as handle:
            handle.write("".join(f"new-output-{n}\r\n" for n in range(40)))
            handle.flush()
        assert server.wait_for("new-output-39"), "the new output never appeared"
        time.sleep(0.2)
        _sentence(highlighter, 1)
        _walk(server, highlighter, tmp_path, "trim", 1, 0, "alpha5")
        _walk(server, highlighter, tmp_path, "trim", 1, 1, "beta5")
    finally:
        highlighter.feed({"event": "done", "doc": 1})
        highlighter.process_once()
        highlighter.close()


def test_reply_entry_revalidates_after_an_alt_screen_redraw(server, tmp_path):
    """prefix R: capture, then the app redraws before the highlighter enters
    copy mode; validation happens at entry, when live equals the snapshot."""
    app = tmp_path / "tui.py"
    app.write_text(_TUI_SOURCE)
    server.send(f"exec python3 {shlex.quote(str(app))}")
    assert server.wait_for("footer status"), "the app never drew"
    client = None
    highlighter = None
    try:
        client = _attach(server)
        time.sleep(0.3)
        targets = _pick_last(server, ["alpha5", "beta5", "alpha7", "beta7"])
        highlighter = Highlighter(run=server.run, message=False)
        highlighter.bind(
            1,
            server.pane,
            {
                (0, 0): targets[0],
                (0, 1): targets[1],
                (1, 0): targets[2],
                (1, 1): targets[3],
            },
            [["alpha5", "beta5"], ["alpha7", "beta7"]],
            enter_mode=True,
        )
        highlighter.process_once()
        server.run(["set-option", "-t", "tts", "status", "2"])
        time.sleep(0.5)
        _sentence(highlighter, 0)
        _walk(server, highlighter, tmp_path, "reply", 0, 0, "alpha5")
        _walk(server, highlighter, tmp_path, "reply", 0, 1, "beta5")
        _sentence(highlighter, 1)
        _walk(server, highlighter, tmp_path, "reply", 1, 0, "alpha7")
        _walk(server, highlighter, tmp_path, "reply", 1, 1, "beta7")
    finally:
        if highlighter is not None:
            highlighter.feed({"event": "done", "doc": 1})
            highlighter.process_once()
            highlighter.close()
        _detach(client)
