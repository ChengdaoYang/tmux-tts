"""replies: locate the final Claude Code / pi assistant text block."""

import json
import os
from pathlib import Path

from tmux_tts.replies import _pi_session_dir, claude_reply, latest_reply, pi_reply


def _write(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")


def _claude_home(tmp_path: Path, pane_id: str = "%12", pid: int | None = None) -> Path:
    pid = pid if pid is not None else os.getpid()
    home = tmp_path / "home"
    sessions = home / ".claude" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "sessionId": "sess-abc",
                "cwd": "/home/user/proj",
                "tmux": f"0:@1.{pane_id}",
            }
        )
    )
    _write(
        home / ".claude" / "projects" / "-home-user-proj" / "sess-abc.jsonl",
        [
            {"type": "user", "message": {"role": "user", "content": "do the thing"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "let me think"}],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "I will read the file."},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "Read",
                            "input": {"file_path": "/x"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_1"}],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "First closing remark."},
                        {"type": "text", "text": "All done — the final answer."},
                    ],
                },
            },
            {"type": "user", "message": {"role": "user", "content": "thanks"}},
        ],
    )
    return home


def test_claude_last_text_block(tmp_path):
    home = _claude_home(tmp_path)
    out = claude_reply(home, "%12", {os.getpid()})
    assert out == "All done — the final answer."


def test_claude_pane_mismatch(tmp_path):
    home = _claude_home(tmp_path)
    assert claude_reply(home, "%99", {os.getpid()}) is None


def test_claude_dead_pid_is_ignored(tmp_path):
    home = _claude_home(tmp_path, pid=999_999)
    assert claude_reply(home, "%12", {os.getpid()}) is None


def test_claude_pid_outside_pane_tree_is_ignored(tmp_path):
    home = _claude_home(tmp_path, pid=os.getppid())
    assert claude_reply(home, "%12", {os.getpid()}) is None


def test_no_session_returns_none(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    assert latest_reply("%1", home=home, pids={os.getpid()}) is None


def test_pi_last_text_block(tmp_path):
    session_dir = _pi_session_dir(tmp_path / "home", os.getcwd())
    _write(
        session_dir / "2026-12-13T10-00-00_abc.jsonl",
        [
            {"type": "session", "version": 3},
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Checking the tests."},
                        {
                            "type": "toolCall",
                            "id": "call_1",
                            "name": "bash",
                            "arguments": {"command": "pytest"},
                        },
                    ],
                },
            },
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "All tests pass."}],
                },
            },
            {"type": "message", "message": {"role": "user", "content": "nice"}},
        ],
    )
    out = pi_reply(tmp_path / "home", {os.getpid()}, pi_pids=[os.getpid()])
    assert out == "All tests pass."


def test_latest_reply_falls_back_to_pi(tmp_path):
    session_dir = _pi_session_dir(tmp_path, os.getcwd())
    _write(
        session_dir / "s.jsonl",
        [
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "pi says hi"}],
                },
            }
        ],
    )
    assert (
        latest_reply("%1", home=tmp_path, pids={os.getpid()}, pi_pids=[os.getpid()])
        == "pi says hi"
    )


def test_latest_reply_prefers_pane_session(tmp_path):
    session_dir = _pi_session_dir(tmp_path, os.getcwd())
    older = session_dir / "2026-12-13T09-00-00_old.jsonl"
    newer = session_dir / "2026-12-13T10-00-00_new.jsonl"

    def _session(text: str) -> list[dict]:
        return [
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                },
            }
        ]

    _write(older, _session("OLDER"))
    _write(newer, _session("NEWER"))
    os.utime(older, (1_000_000, 1_000_000))
    os.utime(newer, (2_000_000, 2_000_000))

    assert (
        latest_reply(
            "%1",
            home=tmp_path,
            pids={os.getpid()},
            pi_pids=[os.getpid()],
            pi_session=older,
        )
        == "OLDER"
    )
    assert (
        latest_reply("%1", home=tmp_path, pids={os.getpid()}, pi_pids=[os.getpid()])
        == "NEWER"
    )


def test_pi_session_dir_encoding(tmp_path):
    # pi encodes /home/user as --home-user--
    assert _pi_session_dir(tmp_path, "/home/user") == (
        tmp_path / ".pi" / "agent" / "sessions" / "--home-user--"
    )
    assert _pi_session_dir(tmp_path, "/") == (
        tmp_path / ".pi" / "agent" / "sessions" / "----"
    )
