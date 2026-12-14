"""be#1065: on Windows a console Ctrl+C reaches Python only when the main thread runs Python code, and a blocking
socket read does not return early for it, so exec's long waits are made on a worker thread the main thread waits on."""

import _thread
import threading
import time

import pytest

from byterun._runtime import Runtime, call_directly, call_on_a_worker

INTERRUPTED_WITHIN = 2.0  # seconds; the wait itself is 0.1 s slices, the rest is a slow CI machine


def test_a_call_on_a_worker_returns_its_result():
    assert call_on_a_worker(lambda: 42) == 42


def test_a_call_on_a_worker_raises_its_error():
    def fails():
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        call_on_a_worker(fails)


def test_ctrl_c_stops_the_wait_while_the_call_is_still_blocked():
    release = threading.Event()
    threading.Timer(0.2, _thread.interrupt_main).start()
    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            call_on_a_worker(lambda: release.wait(30))
        assert time.monotonic() - started < INTERRUPTED_WITHIN
    finally:
        release.set()


@pytest.mark.parametrize("platform, expected", [("win32", call_on_a_worker), ("linux", call_directly),
                                                ("darwin", call_directly), ("emscripten", call_directly)])
def test_only_windows_waits_on_a_worker(monkeypatch, platform, expected):
    monkeypatch.setattr("sys.platform", platform)
    assert Runtime().interruptible is expected
