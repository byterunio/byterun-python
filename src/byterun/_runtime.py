"""The outside world the CLI touches, in one place so tests can replace it."""

from __future__ import annotations

import random
import socket
import sys
import threading
import time
from datetime import datetime, timezone
import webbrowser
from dataclasses import dataclass, field
from typing import Callable, TextIO, TypeVar

import httpx


T = TypeVar("T")

_INTERRUPT_CHECK = 0.1  # seconds between the main thread's chances to see Ctrl+C while a worker waits


def call_directly(call: Callable[[], T]) -> T:
    return call()


def call_on_a_worker(call: Callable[[], T]) -> T:
    """Make a blocking call on a worker thread and wait for it in short slices, so Ctrl+C stops the wait at once.

    On Windows a console Ctrl+C reaches Python only when the main thread runs Python code, and a blocking socket read
    does not return early for it (be#1065). If the wait is interrupted the call is abandoned: it finishes on its own
    daemon thread and its result is dropped.
    """
    outcome: dict = {}

    def work() -> None:
        try:
            outcome["result"] = call()
        except BaseException as error:  # handed to the waiting thread, which raises it as its own
            outcome["error"] = error

    worker = threading.Thread(target=work, name="byterun-request", daemon=True)
    worker.start()
    while worker.is_alive():
        worker.join(_INTERRUPT_CHECK)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def _interruptible_for_this_platform() -> Callable[[Callable[[], T]], T]:
    # Only Windows needs the worker: elsewhere Ctrl+C already interrupts the read, and Pyodide has no threads.
    return call_on_a_worker if sys.platform == "win32" else call_directly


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
    interruptible: Callable[[Callable[[], T]], T] = field(default_factory=_interruptible_for_this_platform)  # for calls that wait long
    # Opens a WebSocket (url, headers) -> connection; None means the optional ``websockets`` package (byterun[terminal]).
    websocket_connect: Callable[[str, dict], object] | None = None

    def say(self, text: str = "") -> None:
        print(text, file=self.stdout, flush=True)

    def warn(self, text: str) -> None:
        print(text, file=self.stderr, flush=True)
