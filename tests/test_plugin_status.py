"""tmux-tts.tmux migration away from the status-right hint."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import time

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="tmux is not installed"
)

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "tmux-tts.tmux"

# the exact prefix the previous plugin prepended to status-right
OLD_HINT = (
    "#{?#{@tts-status},#[reverse][#{@tts-status}]#[noreverse] "
    "#{@tts-key-toggle}:#{?#{@tts-paused},play,pause} "
    "#{@tts-key-back}:back #{@tts-key-forward}:next "
    "#{@tts-key-faster}:faster #{@tts-key-slower}:slower "
    "#{@tts-key-stop}:stop ,}"
)


class Server:
    def __init__(self) -> None:
        self.name = f"tts-plugin-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        self.env = dict(os.environ)
        self.env.pop("TMUX", None)
        self.env["TMUX_TTS_NO_DAEMON"] = "1"

    def run(self, args, timeout: float = 5.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["tmux", "-L", self.name, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self.env,
        )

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
        sock = self.run(
            ["display-message", "-p", "#{socket_path}"]
        ).stdout.strip()
        assert sock, "no socket path"
        # make the plugin's plain `tmux` calls use the isolated server
        self.env["TMUX"] = f"{sock},0,0"

    def source_plugin(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(PLUGIN)],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def show(self, name: str) -> str:
        return self.run(["show-options", "-gv", name]).stdout.rstrip("\n")

    def render(self, fmt: str) -> str:
        return self.run(["display-message", "-p", fmt]).stdout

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
        yield srv
    finally:
        srv.kill()


def test_old_hint_fragment_is_removed(server):
    server.run(["set-option", "-g", "status-right", OLD_HINT + "ORIGINAL"])
    server.run(["set-option", "-g", "status-right-length", "150"])

    first = server.source_plugin()
    assert first.returncode == 0, first.stderr
    assert server.show("status-right") == "ORIGINAL"
    assert server.show("status-right-length") == "40"
    assert "@tts-status" in server.show("@tts-hint-format")
    assert "[#{@tts-status}]" in server.show("@tts-hint-format")
    first_format = server.show("@tts-hint-format")

    second = server.source_plugin()
    assert second.returncode == 0, second.stderr
    assert server.show("status-right") == "ORIGINAL"
    assert server.show("status-right-length") == "40"
    assert server.show("@tts-hint-format") == first_format


def test_a_status_right_without_the_fragment_is_unchanged(server):
    server.run(["set-option", "-g", "status-right", "ORIGINAL"])
    assert server.source_plugin().returncode == 0
    assert server.show("status-right") == "ORIGINAL"


def test_hint_format_renders_the_state_and_keys(server):
    assert server.source_plugin().returncode == 0
    fmt = "#{E:@tts-hint-format}"

    server.run(["set-option", "-g", "@tts-status", "TTS 1.0x 1/3"])
    rendered = server.render(fmt)
    assert "[TTS 1.0x 1/3]" in rendered
    assert "a:pause" in rendered
    assert "b:back" in rendered
    assert "g:next" in rendered
    assert "u:faster" in rendered
    assert "v:slower" in rendered
    assert "e:stop" in rendered

    server.run(["set-option", "-g", "@tts-paused", "1"])
    assert "a:play" in server.render(fmt)
