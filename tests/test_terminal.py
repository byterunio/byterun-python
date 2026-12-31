"""sandbox.pty() and `byterun sandbox connect`, over a fake WebSocket."""

import importlib.util
import json
import queue

import pytest

from byterun import ByteRun
from byterun._connect import Console, connect
from byterun._terminal import Closed
from byterun.errors import AuthenticationError, ByteRunError, ConfigurationError, ConnectionFailedError, ServiceError

from conftest import KEY, json_response

SBX = "sbx_" + "a" * 26
RECORD = {"id": SBX, "status": "RUNNING", "template": "base", "size": "small"}


class FakeSocket:
    """Answers recv() from a script: bytes, text, or a Closed to raise."""

    def __init__(self, *script):
        self.script = list(script)
        self.sent = []
        self.closed = False

    def send(self, message):
        self.sent.append(message)

    def recv(self, timeout=None):
        item = self.script.pop(0) if self.script else Closed(1000)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


@pytest.fixture
def opened(harness):
    calls = []

    def open_with(socket):
        def connect_fake(url, headers):
            calls.append((url, headers))
            return socket
        harness.runtime.websocket_connect = connect_fake
        return calls

    harness.api.routes[f"GET /api/sandboxes/{SBX}"] = json_response(200, RECORD)
    return open_with


@pytest.fixture
def sandbox(harness):
    harness.api.routes[f"GET /api/sandboxes/{SBX}"] = json_response(200, RECORD)
    with ByteRun(api_key=KEY, runtime=harness.runtime) as client:
        yield client.sandbox.get(SBX)


def test_a_terminal_opens_over_wss_with_the_key_and_no_origin(opened, sandbox):
    calls = opened(FakeSocket())

    with sandbox.pty(cols=80, rows=24):
        pass

    url, headers = calls[0]
    assert url == f"wss://api.byterun.io/api/sandboxes/{SBX}/pty?cols=80&rows=24"
    assert headers["Authorization"] == f"Bearer {KEY}" and "Origin" not in headers
    with pytest.raises(ValueError):
        sandbox.pty(cols=0)


def test_output_flows_until_the_shell_exits_and_its_code_is_kept(opened, sandbox):
    socket = FakeSocket(b"hello ", "not the protocol", b"world", json.dumps({"exit": {"exitCode": 3}}), Closed(1000))
    opened(socket)

    with sandbox.pty() as term:
        term.send("ls\n")
        term.resize(100, 30)
        output = b"".join(term)

    assert output == b"hello world" and term.exit_code == 3
    assert socket.sent == [b"ls\n", json.dumps({"resize": {"cols": 100, "rows": 30}})]
    assert socket.closed


def test_byterun_ending_the_terminal_for_a_reason_is_that_error(opened, sandbox):
    opened(FakeSocket(b"x", Closed(4401, json.dumps({"error": "API_KEY_REVOKED"}))))

    with sandbox.pty() as term, pytest.raises(AuthenticationError) as revoked:
        list(term)

    assert revoked.value.reason == "revoked"


def test_access_that_could_not_be_checked_is_a_service_error(opened, sandbox):
    opened(FakeSocket(Closed(1011, '{"error":"ACCESS_UNCHECKED"}')))

    with sandbox.pty() as term, pytest.raises(ServiceError):
        term.recv()


@pytest.mark.skipif(importlib.util.find_spec("websockets") is not None, reason="websockets is installed here")
def test_without_the_terminal_extra_the_error_says_how_to_get_it(harness, sandbox):
    harness.runtime.websocket_connect = None

    with pytest.raises(ConfigurationError, match=r"byterun\[terminal\]"):
        sandbox.pty()


class FakeConsole(Console):
    def __init__(self, keys):
        self.keys = queue.Queue()
        for key in keys:
            self.keys.put(key)
        self.written = []
        self.raw_entered = False

    def interactive(self):
        return True

    def size(self):
        return 90, 20

    def read(self):
        return self.keys.get()

    def write(self, data):
        self.written.append(data)

    def raw(self):
        console = self

        class Raw:
            def __enter__(self):
                console.raw_entered = True

            def __exit__(self, *exc):
                return False

        return Raw()


def test_connect_joins_this_terminal_to_the_shell_and_returns_its_exit_code(harness, opened):
    socket = FakeSocket(b"$ ", json.dumps({"exit": {"exitCode": 7}}), Closed(1000))
    calls = opened(socket)
    console = FakeConsole([b""])

    code = connect(harness.runtime, SBX, console=console,
                   client_factory=lambda runtime: ByteRun(api_key=KEY, runtime=runtime))

    assert code == 7
    assert console.written == [b"$ "] and console.raw_entered
    assert calls[0][0].endswith("cols=90&rows=20")
    assert f"connected to {SBX}" in harness.console.text


def test_connect_refuses_without_an_interactive_terminal(harness):
    class Piped(FakeConsole):
        def interactive(self):
            return False

    assert connect(harness.runtime, SBX, console=Piped([])) == 2


# -- review round 1


@pytest.mark.parametrize("closed, error", [
    (Closed(None), "ConnectionFailedError"), (Closed(1006), "ConnectionFailedError"),
    (Closed(1009), "ProtocolError"), (Closed(1001), "ServiceError"), (Closed(1013), "ConnectionFailedError"),
])
def test_a_close_that_is_not_a_normal_end_is_never_read_as_one(opened, sandbox, closed, error):
    opened(FakeSocket(b"x", closed))

    with sandbox.pty() as term, pytest.raises(Exception) as failed:
        list(term)

    assert type(failed.value).__name__ == error


def test_a_path_prefix_in_the_api_url_is_kept():
    from byterun._terminal import _terminal_url

    assert _terminal_url("https://gw.example.com/byterun/", SBX, 80, 24) == \
        f"wss://gw.example.com/byterun/api/sandboxes/{SBX}/pty?cols=80&rows=24"


def test_sending_to_an_ended_terminal_is_a_byterun_error(opened, sandbox):
    class Gone(FakeSocket):
        def send(self, message):
            raise Closed(1000)

    opened(Gone())

    with sandbox.pty() as term:
        with pytest.raises(ConnectionFailedError):
            term.send("ls\n")
        with pytest.raises(ConnectionFailedError):
            term.resize(80, 24)


def test_connect_without_an_exit_code_is_not_a_success(harness, opened):
    opened(FakeSocket(b"$ ", Closed(1000)))

    code = connect(harness.runtime, SBX, console=FakeConsole([b""]),
                   client_factory=lambda runtime: ByteRun(api_key=KEY, runtime=runtime))

    assert code == 1


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="the Windows console")
def test_on_windows_a_character_split_between_pieces_is_written_whole(capsysbinary):
    from byterun._connect import _WindowsConsole

    console = _WindowsConsole()
    console.write("caf".encode() + "é".encode()[:1])
    console.write("é".encode()[1:])

    assert capsysbinary.readouterr().out == "café".encode()


# -- review round 2


def test_a_send_that_meets_the_close_leaves_the_reason_to_the_output_side(opened, sandbox):
    class ClosedUnderfoot(FakeSocket):
        def send(self, message):
            raise Closed(4403, json.dumps({"error": "SANDBOX_ACCESS_DENIED"}))

    opened(ClosedUnderfoot(Closed(4403, json.dumps({"error": "SANDBOX_ACCESS_DENIED"}))))

    with sandbox.pty() as term:
        with pytest.raises(ByteRunError):
            term.send("ls\n")
        with pytest.raises(ByteRunError) as why:
            term.recv()  # still reads the close, rather than a quiet None

    assert why.value.status_code == 403


def test_connect_with_an_id_that_is_not_a_sandbox_id_is_an_error_line(harness):
    code = connect(harness.runtime, "sbx_123", console=FakeConsole([]),
                   client_factory=lambda runtime: ByteRun(api_key=KEY, runtime=runtime))

    assert code == 2 and "error:" in harness.console.text


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="the Windows console")
def test_on_windows_output_newlines_are_passed_as_they_are(capsysbinary):
    from byterun._connect import _WindowsConsole

    _WindowsConsole().write(b"a\nb")

    assert capsysbinary.readouterr().out == b"a\nb"


# -- review round 3


@pytest.mark.parametrize("closed", [Closed(None), Closed(1006)])
def test_a_drop_after_the_shell_exited_is_still_its_exit(opened, sandbox, closed):
    opened(FakeSocket(json.dumps({"exit": {"exitCode": 3}}), closed))

    with sandbox.pty() as term:
        assert term.recv() is None

    assert term.exit_code == 3


def test_a_close_frame_with_no_code_is_a_normal_end(opened, sandbox):
    opened(FakeSocket(b"bye", Closed(1005)))

    with sandbox.pty() as term:
        assert b"".join(term) == b"bye"


def test_windows_keys_are_kept_whole_across_reads_and_ctrl_z_is_a_key():
    from byterun._connect import _WindowsConsole

    console = _WindowsConsole.__new__(_WindowsConsole)
    console._half_pair = ""

    assert console._keys_of("\x1abg\r") == b"\x1abg\r"
    high, low = "\ud83d", "\ude00"
    assert console._keys_of("a" + high) == b"a"
    assert console._keys_of(low + "b") == "\U0001F600b".encode()
