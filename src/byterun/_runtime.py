"""The outside world the CLI touches, in one place so tests can replace it."""

from __future__ import annotations

import random
import socket
import sys
import time
from datetime import datetime, timezone
import webbrowser
from dataclasses import dataclass, field
from typing import Callable, TextIO

import httpx


def _open_url(url: str) -> bool:
    try:
        return bool(webbrowser.open(url))
    except Exception:  # a broken browser launcher must not stop a login
        return False


@dataclass
class Runtime:
    transport: httpx.BaseTransport | None = None
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    jitter: Callable[[], float] = lambda: random.random() * 0.25  # seconds added to a retry delay so clients do not retry in step
    open_url: Callable[[str], bool] = _open_url
    hostname: Callable[[], str] = socket.gethostname
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    stderr: TextIO = field(default_factory=lambda: sys.stderr)

    def say(self, text: str = "") -> None:
        print(text, file=self.stdout, flush=True)

    def warn(self, text: str) -> None:
        print(text, file=self.stderr, flush=True)
