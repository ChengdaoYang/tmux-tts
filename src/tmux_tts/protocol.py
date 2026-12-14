"""Unix-socket protocol between the CLI and the daemon.

Stdlib only: this is imported by the fast key-press path.
"""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path
from typing import Any, Iterator

__all__ = [
    "runtime_dir",
    "socket_path",
    "log_path",
    "pid_path",
    "encode",
    "connect",
    "request",
    "available",
    "Subscription",
    "ConnectionError_",
    "ProtocolError",
]

CONNECT_TIMEOUT = 1.0


class ProtocolError(RuntimeError):
    pass


class ConnectionError_(RuntimeError):
    """The daemon is not reachable."""


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(base) / "tmux-tts"


def socket_path() -> Path:
    return runtime_dir() / "daemon.sock"


def log_path() -> Path:
    return runtime_dir() / "daemon.log"


def pid_path() -> Path:
    return runtime_dir() / "daemon.pid"


def encode(msg: dict[str, Any]) -> bytes:
    return (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")


def _readline(sock: socket.socket, buf: bytes) -> tuple[dict[str, Any], bytes]:
    while b"\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError_("daemon closed the connection")
        buf += chunk
    line, buf = buf.split(b"\n", 1)
    line = line.strip()
    if not line:
        return {}, buf
    try:
        msg = json.loads(line)
    except json.JSONDecodeError as exc:  # pragma: no cover - protocol bug
        raise ProtocolError(f"bad daemon reply: {line[:200]!r}") from exc
    if not isinstance(msg, dict):
        raise ProtocolError("daemon reply is not an object")
    return msg, buf


def connect(timeout: float = CONNECT_TIMEOUT) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(socket_path()))
    except OSError as exc:
        sock.close()
        raise ConnectionError_(str(exc)) from exc
    return sock


def request(msg: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    """Send one request, return the reply.  Raises ConnectionError_."""
    sock = connect()
    try:
        sock.settimeout(timeout)
        sock.sendall(encode(msg))
        reply, _ = _readline(sock, b"")
        return reply
    except (OSError, socket.timeout) as exc:
        raise ConnectionError_(str(exc)) from exc
    finally:
        sock.close()


def available(timeout: float = 0.25) -> bool:
    """True if a daemon answers a status ping."""
    try:
        reply = request({"cmd": "status"}, timeout=timeout)
    except ConnectionError_:
        return False
    return bool(reply.get("ok"))


def wait_available(deadline: float = 20.0, interval: float = 0.05) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if available(timeout=0.25):
            return True
        time.sleep(interval)
    return False


class Subscription:
    """Iterator of daemon events over an open subscribe connection."""

    def __init__(self, sock: socket.socket | None = None):
        self._buf = b""
        self._sock = sock or connect()
        self._sock.settimeout(None)
        self._sock.sendall(encode({"cmd": "subscribe"}))

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def fileno(self) -> int:
        return self._sock.fileno()

    def next(self, timeout: float | None = None) -> dict[str, Any] | None:
        """Next event, or None on timeout (only with a timeout set)."""
        if timeout is not None:
            self._sock.settimeout(timeout)
        try:
            ev, self._buf = _readline(self._sock, self._buf)
        except socket.timeout:
            return None
        except ConnectionError_:
            raise
        finally:
            if timeout is not None:
                self._sock.settimeout(None)
        return ev

    def __iter__(self) -> Iterator[dict[str, Any]]:
        while True:
            yield self.next()
