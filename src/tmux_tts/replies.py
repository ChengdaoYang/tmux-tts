"""Find the final assistant reply of the Claude Code / pi session in a pane.

Everything here is stdlib + /proc, so the CLI stays fast.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Iterable

__all__ = [
    "latest_reply",
    "pane_pid",
    "descendant_pids",
    "claude_reply",
    "pi_reply",
    "pane_session",
]


def _tmux(*args: str, timeout: float = 2.0) -> str:
    try:
        out = subprocess.run(
            ["tmux", *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0:
        return ""
    return out.stdout.strip()


def pane_pid(pane_id: str) -> int | None:
    out = _tmux("display-message", "-p", "-t", pane_id, "#{pane_pid}")
    try:
        return int(out)
    except ValueError:
        return None


def _proc_stat(pid: int) -> tuple[str, int] | None:
    """(state, ppid) for a pid, or None."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    cut = raw.rfind(")")
    if cut < 0:
        return None
    fields = raw[cut + 2 :].split()
    if len(fields) < 2:
        return None
    try:
        return fields[0], int(fields[1])
    except ValueError:
        return None


def descendant_pids(root: int) -> set[int]:
    """All pids in the process tree rooted at ``root`` (including it)."""
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        stat = _proc_stat(pid)
        if stat is None:
            continue
        children.setdefault(stat[1], []).append(pid)
    seen: set[int] = set()
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, ()))
    return seen


def _alive(pid: int) -> bool:
    stat = _proc_stat(pid)
    return stat is not None and stat[0] != "Z"


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _iter_jsonl(path: Path) -> Iterable[dict]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def _text_blocks(content) -> list[str]:
    if isinstance(content, str):
        return [content] if content.strip() else []
    if not isinstance(content, list):
        return []
    out = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            if block["text"].strip():
                out.append(block["text"])
    return out


def _claude_session_candidates(home: Path, pane_id: str, pids: set[int]) -> list[Path]:
    sess_dir = home / ".claude" / "sessions"
    found: list[tuple[float, Path]] = []
    if not sess_dir.is_dir():
        return []
    for path in sess_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        field = str(data.get("tmux") or "")
        if not field.endswith("." + pane_id):
            continue
        pid = data.get("pid")
        if pid is None and path.stem.isdigit():
            pid = int(path.stem)
        if isinstance(pid, str) and pid.isdigit():
            pid = int(pid)
        if isinstance(pid, int) and not _alive(pid):
            continue
        if pids and pid not in pids:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        found.append((mtime, path))
    found.sort(reverse=True)
    return [path for _, path in found]


def _claude_transcript(home: Path, session_id: str) -> Path | None:
    projects = home / ".claude" / "projects"
    if not projects.is_dir():
        return None
    hits = sorted(
        projects.glob(f"*/{session_id}.jsonl"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    if not hits:
        hits = sorted(
            projects.glob(f"**/*{session_id}*.jsonl"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
    return hits[0] if hits else None


def claude_reply(home: Path, pane_id: str, pids: set[int]) -> str | None:
    for sess in _claude_session_candidates(home, pane_id, pids):
        try:
            data = json.loads(sess.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        session_id = data.get("sessionId") or data.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            continue
        transcript = _claude_transcript(home, session_id)
        if transcript is None:
            continue
        best: str | None = None
        for entry in _iter_jsonl(transcript):
            if entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            texts = _text_blocks(message.get("content"))
            if texts:
                best = texts[-1]
        if best is not None:
            return best
    return None


def _pi_pids(pids: set[int]) -> list[int]:
    out = []
    for pid in pids:
        args = _cmdline(pid)
        if not args:
            continue
        joined = " ".join(args)
        if "pi-coding-agent" in joined or any(
            os.path.basename(arg) == "pi" or arg.endswith("/bin/pi") for arg in args
        ):
            out.append(pid)
    return out


def _pi_session_dir(home: Path, cwd: str) -> Path:
    # pi encodes the cwd as --<cwd without leading slash, '/' -> '-'>-- ;
    # e.g. /home/user -> --home-user--
    slug = cwd.strip("/").replace("/", "-")
    return home / ".pi" / "agent" / "sessions" / f"--{slug}--"


def _pi_last_text(path: Path) -> str | None:
    best: str | None = None
    for entry in _iter_jsonl(path):
        if entry.get("type") != "message":
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        texts = _text_blocks(message.get("content"))
        if texts:
            best = texts[-1]
    return best


def pane_session(pane_id: str) -> Path | None:
    """The pi session file the pane recorded in ``@pi_session``, if any."""
    value = _tmux("show-options", "-pqv", "-t", pane_id, "@pi_session")
    if not value:
        return None
    path = Path(value)
    return path if path.is_file() else None


def pi_reply(
    home: Path, pids: set[int], *, pi_pids: list[int] | None = None
) -> str | None:
    for pid in (pi_pids if pi_pids is not None else _pi_pids(pids)):
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            continue
        sessions = _pi_session_dir(home, cwd)
        if not sessions.is_dir():
            continue
        files = sorted(
            sessions.glob("*.jsonl"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        for path in files:
            best = _pi_last_text(path)
            if best is not None:
                return best
    return None


def latest_reply(
    pane_id: str,
    *,
    home: Path | None = None,
    pids: set[int] | None = None,
    pi_pids: list[int] | None = None,
    pi_session: Path | None = None,
) -> str | None:
    """Final assistant text of the Claude Code / pi session in ``pane_id``."""
    home = Path(home) if home is not None else Path.home()
    injected = pids is not None
    if pids is None:
        root = pane_pid(pane_id)
        if root is None:
            return None
        pids = descendant_pids(root)
    claude = claude_reply(home, pane_id, pids)
    if claude is not None:
        return claude
    if pi_session is None and not injected:
        pi_session = pane_session(pane_id)
    if pi_session is not None and pi_session.is_file():
        text = _pi_last_text(pi_session)
        if text is not None:
            return text
    return pi_reply(home, pids, pi_pids=pi_pids)
