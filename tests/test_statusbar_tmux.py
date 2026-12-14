"""statusbar against a real isolated tmux server: the extra status line."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import time

import pytest

from tmux_tts.screen import Tmux
from tmux_tts.statusbar import HINT_FORMAT, StatusBar

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is not installed"
)


class Server:
    def __init__(self) -> None:
        self.name = f"tts-status-{os.getpid()}-{int(time.time() * 1000) % 100000}"

    def run(self, args, timeout: float = 5.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["tmux", "-L", self.name, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def show(self, args) -> str:
        return self.run(["show-options", *args]).stdout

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
        self.socket = self.run(
            ["display-message", "-p", "#{socket_path}"]
        ).stdout.strip()
        assert self.socket, "no socket path"
        self.pane = self.run(
            ["display-message", "-p", "-t", "tts", "#{pane_id}"]
        ).stdout.strip()
        self.session = self.run(
            ["display-message", "-p", "-t", "tts", "#{session_id}"]
        ).stdout.strip()
        assert self.pane and self.session
        self.run(
            ["set-option", "-g", "@tts-hint-format", HINT_FORMAT]
        )
        for name, key in (
            ("@tts-key-toggle", "a"),
            ("@tts-key-back", "b"),
            ("@tts-key-forward", "g"),
            ("@tts-key-faster", "u"),
            ("@tts-key-slower", "v"),
            ("@tts-key-stop", "e"),
        ):
            self.run(["set-option", "-g", name, key])
        self.tmux = Tmux(self.socket)

    def kill(self) -> None:
        self.run(["kill-server"])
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
        yield srv
    finally:
        srv.kill()


def doc(pane: str) -> dict:
    return {"event": "doc", "doc": 1, "pane": pane}


STATE = {
    "event": "state",
    "doc": 1,
    "paused": False,
    "speed": 1.0,
    "index": 0,
    "total": 3,
    "ready": True,
}


def show_opt(server: Server, args) -> str:
    return server.show(args).strip()


def test_show_puts_the_hint_above_the_normal_line(server):
    bar = StatusBar(run=server.tmux.run, linger=0)
    bar.feed(doc(server.pane))
    bar.feed(dict(STATE))
    bar.process_once()

    assert show_opt(server, ["-t", server.session, "-v", "status"]) == "2"
    session_line1 = show_opt(
        server, ["-t", server.session, "-v", "status-format[1]"]
    )
    global_line0 = show_opt(server, ["-g", "-v", "status-format[0]"])
    assert session_line1 == global_line0
    assert (
        show_opt(server, ["-t", server.session, "-v", "status-format[0]"])
        == "#{E:@tts-hint-format}"
    )
    assert show_opt(server, ["-t", server.session, "-v", "@tts-hint"]) == "1"

    rendered = server.run(
        [
            "display-message",
            "-p",
            "-t",
            server.pane,
            "#{E:@tts-hint-format}",
        ]
    ).stdout
    assert "[TTS 1.0x 1/3]" in rendered
    assert "a:pause" in rendered
    assert "b:back" in rendered


def test_hide_restores_the_single_line(server):
    bar = StatusBar(run=server.tmux.run, linger=0)
    bar.feed(doc(server.pane))
    bar.feed(dict(STATE))
    bar.process_once()
    bar.feed({"event": "done", "doc": 1})
    time.sleep(0.01)
    bar.process_once()

    for args in (
        ["-t", server.session, "-v", "status"],
        ["-t", server.session, "-v", "status-format"],
        ["-t", server.session, "-v", "@tts-hint"],
        ["-g", "-v", "@tts-status"],
        ["-g", "-v", "@tts-paused"],
    ):
        assert show_opt(server, args) == "", args


def test_startup_hides_a_stale_line(server):
    # what kill -9 leaves behind
    server.run(["set-option", "-t", server.session, "status", "2"])
    server.run(
        ["set-option", "-t", server.session, "status-format[0]", "STALE"]
    )
    server.run(["set-option", "-t", server.session, "@tts-hint", "1"])
    server.run(["set-option", "-g", "@tts-status", "TTS 1.0x 1/1"])

    bar = StatusBar(run=server.tmux.run, linger=0)
    bar.startup(4242)

    assert show_opt(server, ["-t", server.session, "-v", "status"]) == ""
    assert (
        show_opt(server, ["-t", server.session, "-v", "status-format"]) == ""
    )
    assert show_opt(server, ["-t", server.session, "-v", "@tts-hint"]) == ""
    assert show_opt(server, ["-g", "-v", "@tts-status"]) == ""
    assert show_opt(server, ["-g", "-v", "@tts-owner"]) == "4242"


def test_only_the_owner_can_clean_up(server):
    old = StatusBar(run=server.tmux.run, linger=0)
    old.startup(1111)
    new = StatusBar(run=server.tmux.run, linger=0)
    new.startup(2222)
    new.feed(doc(server.pane))
    new.feed(dict(STATE))
    new.process_once()
    assert show_opt(server, ["-t", server.session, "-v", "status"]) == "2"

    old.close()
    assert show_opt(server, ["-t", server.session, "-v", "status"]) == "2"
    assert show_opt(server, ["-g", "-v", "@tts-status"]) == "TTS 1.0x 1/3"
    assert show_opt(server, ["-g", "-v", "@tts-owner"]) == "2222"

    new.close()
    assert show_opt(server, ["-t", server.session, "-v", "status"]) == ""
    assert show_opt(server, ["-g", "-v", "@tts-status"]) == ""
    assert show_opt(server, ["-g", "-v", "@tts-owner"]) == ""
