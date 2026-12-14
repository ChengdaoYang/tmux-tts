"""tmux-tts command line: the fast path from a key press to the daemon.

``speak`` / ``reply`` / ``ctl`` / ``status`` must never import torch, kokoro
or soundcard; only ``daemon`` does, and it does so in a child process.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from . import protocol
from .replies import latest_reply
from .screen import (
    capture_words,
    filter_selection,
    same_words,
    selection_bounds,
)
from .textprep import clean

PROG = "tmux-tts"
REPLY_TAIL_LINES = 1000
HINT_NO_AGENT = (
    "tts: no Claude Code/pi session here — select text in copy mode (prefix [)"
)


# --------------------------------------------------------------------------
# tmux helpers


def _tmux(*args: str, timeout: float = 3.0) -> str:
    try:
        out = subprocess.run(
            ["tmux", *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0:
        return ""
    return out.stdout.rstrip("\n")


def _message(text: str) -> None:
    _tmux("display-message", "-d", "3000", text)


def _opt(name: str, default: str = "") -> str:
    value = _tmux("show-options", "-gqv", name)
    return value or default


def _skip_code() -> bool:
    return _opt("@tts-skip-code", "off").strip().lower() in (
        "on",
        "1",
        "yes",
        "true",
    )


def _current_pane() -> str:
    return _tmux("display-message", "-p", "#{pane_id}")


def _selection_highlight(pane: str, selected: str) -> dict | None:
    """Highlight payload for a live copy-mode selection, or None."""
    if not pane:
        return None
    selection = selection_bounds(pane)
    if selection is None:
        return None
    words = filter_selection(
        capture_words(pane, start=selection.line0, end=selection.line1),
        selection,
    )
    if not words:
        return None
    if not same_words(words, selected):
        # the pane changed since copy mode began: the user's snapshot no
        # longer matches it.  Leave copy mode and highlight like prefix R:
        # the highlighter takes a fresh snapshot and validates it.
        _tmux("send-keys", "-t", pane, "-X", "cancel")
        return _reply_highlight(pane)
    return {
        "pane": pane,
        "words": [word.to_dict() for word in words],
        "enter_copy_mode": False,
        "start": selection.line0,
        "end": selection.line1,
        "selection": selection.to_list(),
    }


def _reply_highlight(pane: str) -> dict | None:
    """Highlight payload for the visible tail of a pane, or None."""
    if not pane:
        return None
    words = capture_words(pane, start=-REPLY_TAIL_LINES)
    if not words:
        return None
    return {
        "pane": pane,
        "words": [word.to_dict() for word in words],
        "enter_copy_mode": True,
        "start": -REPLY_TAIL_LINES,
        "end": None,
        "selection": None,
    }


# --------------------------------------------------------------------------
# daemon


def spawn_daemon() -> None:
    protocol.runtime_dir().mkdir(parents=True, exist_ok=True)
    log = open(protocol.log_path(), "ab", buffering=0)
    try:
        subprocess.Popen(
            [sys.executable, "-m", "tmux_tts.daemon"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log.close()


def ensure_daemon(wait: float = 20.0) -> bool:
    if protocol.available():
        return True
    spawn_daemon()
    if protocol.wait_available(min(wait, 0.5)):
        return True
    _message("tts: loading Kokoro…")
    return protocol.wait_available(max(0.0, wait - 0.5))


# --------------------------------------------------------------------------
# commands


def _speak(
    text: str,
    pane: str,
    voice: str,
    speed: float,
    highlight: dict | None = None,
) -> int:
    if not ensure_daemon():
        _message("tts: daemon did not start (see " + str(protocol.log_path()) + ")")
        return 1
    request: dict = {
        "cmd": "speak",
        "text": text,
        "voice": voice,
        "speed": speed,
        "pane": pane,
    }
    tmux_socket = os.environ.get("TMUX", "").split(",")[0].strip()
    if tmux_socket:
        request["tmux"] = tmux_socket
    if highlight:
        request["highlight"] = highlight
    try:
        reply = protocol.request(request, timeout=10.0)
    except protocol.ConnectionError_ as exc:
        _message(f"tts: daemon error: {exc}")
        return 1
    if not reply.get("ok"):
        _message("tts: " + str(reply.get("error") or "speak failed"))
        return 1
    return 0


def cmd_speak(args: argparse.Namespace) -> int:
    raw = args.text if args.text is not None else sys.stdin.read()
    text = clean(raw, skip_code=_skip_code())
    if not text:
        _message("tts: nothing to speak")
        return 0
    pane = args.pane or _current_pane()
    voice = args.voice or _opt("@tts-voice", "af_heart")
    try:
        speed = float(args.speed or _opt("@tts-speed", "1.0"))
    except ValueError:
        speed = 1.0
    return _speak(text, pane, voice, speed, _selection_highlight(pane, raw))


def cmd_reply(args: argparse.Namespace) -> int:
    pane = args.pane or _current_pane()
    text = latest_reply(pane)
    if not text:
        _message(HINT_NO_AGENT)
        return 1
    cleaned = clean(text, skip_code=_skip_code())
    if not cleaned:
        _message("tts: nothing to speak")
        return 0
    voice = args.voice or _opt("@tts-voice", "af_heart")
    try:
        speed = float(args.speed or _opt("@tts-speed", "1.0"))
    except ValueError:
        speed = 1.0
    return _speak(cleaned, pane, voice, speed, _reply_highlight(pane))


ACTIONS = ("toggle", "prev", "next", "faster", "slower", "stop")


def cmd_ctl(args: argparse.Namespace) -> int:
    action = args.action
    if action not in ACTIONS:
        print(f"{PROG}: unknown action {action!r}", file=sys.stderr)
        return 2
    if action == "stop":
        if protocol.available():
            try:
                protocol.request({"cmd": "stop"}, timeout=2.0)
            except protocol.ConnectionError_:
                pass
        return 0
    if not protocol.available():
        _message("tts: daemon is not running")
        return 1
    try:
        protocol.request({"cmd": action}, timeout=2.0)
    except protocol.ConnectionError_ as exc:
        _message(f"tts: {exc}")
        return 1
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    try:
        reply = protocol.request({"cmd": "status"}, timeout=1.0)
    except protocol.ConnectionError_:
        if args.json:
            print(json.dumps({"ok": False, "running": False}))
        else:
            print("tmux-tts: daemon not running")
        return 1
    if args.json:
        print(json.dumps(reply))
        return 0
    total = reply.get("total") or 0
    idx = reply.get("index") or 0
    position = f"{idx + 1}/{total}" if total else "-/-"
    print(
        "tmux-tts: "
        f"{'playing' if reply.get('playing') else 'idle'}"
        f"{' paused' if reply.get('paused') else ''}"
        f" · sentence {position}"
        f" · speed {float(reply.get('speed') or 1.0):.1f}x"
        f" · kokoro {'ready' if reply.get('ready') else 'loading'}"
    )
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    if args.ensure:
        if protocol.available(timeout=0.2):
            return 0
        spawn_daemon()
        return 0
    from . import daemon

    return daemon.main([])


# --------------------------------------------------------------------------
# entry point


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="Kokoro TTS for tmux")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("speak", help="speak stdin (or --text) with an in-place highlight")
    p.add_argument("--pane", default="", help="origin pane id")
    p.add_argument("--voice", default="")
    p.add_argument("--speed", default="")
    p.add_argument("--text", default=None, help="text instead of stdin")
    p.set_defaults(func=cmd_speak)

    p = sub.add_parser("reply", help="speak the final reply of the pane's AI agent")
    p.add_argument("--pane", default="")
    p.add_argument("--voice", default="")
    p.add_argument("--speed", default="")
    p.set_defaults(func=cmd_reply)

    p = sub.add_parser("ctl", help="control playback")
    p.add_argument("action", choices=ACTIONS)
    p.set_defaults(func=cmd_ctl)

    p = sub.add_parser("daemon", help="run the daemon (or --ensure it is running)")
    p.add_argument("--ensure", action="store_true")
    p.set_defaults(func=cmd_daemon)

    p = sub.add_parser("status", help="daemon status")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
