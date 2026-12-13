"""The command line on a console that cannot show every character (Windows cp1252 / cp437, output redirected)."""
import io
import signal
import sys

import pytest

from byterun import cli


@pytest.mark.skipif(sys.platform != "win32", reason="Ctrl-Break exists on Windows only")
def test_ctrl_break_stops_the_command_like_ctrl_c(monkeypatch):
    monkeypatch.setattr(signal, "signal", lambda number, handler: installed.update({number: handler}))
    installed = {}
    monkeypatch.setattr(cli, "main", lambda: 0)

    with pytest.raises(SystemExit):
        cli.run()

    with pytest.raises(KeyboardInterrupt):
        installed[signal.SIGBREAK](signal.SIGBREAK, None)


def narrow_stream():
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="\n")


def test_a_name_the_console_cannot_show_is_replaced_not_a_traceback(monkeypatch):
    out, err = narrow_stream(), narrow_stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(cli, "main", lambda: print("Logged in to Café 東京") or print("東京", file=sys.stderr) or 0)

    with pytest.raises(SystemExit) as stop:
        cli.run()

    assert stop.value.code == 0
    out.flush()
    err.flush()
    assert out.buffer.getvalue() == "Logged in to Café ??\n".encode("cp1252")
    assert err.buffer.getvalue() == b"??\n"
