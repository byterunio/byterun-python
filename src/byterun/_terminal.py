"""A sandbox's interactive terminal over a WebSocket: ``with sandbox.pty() as term: ...``.

Binary frames are terminal bytes both ways. The only text frames are control: ``{"resize": ...}`` from us and
``{"exit": {"exitCode": n}}`` from ByteRun. A refusal after the connection is up closes it with code 4000 + the HTTP
status the call would have had, and the error as its reason.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import urlsplit, urlunsplit

import httpx

import byterun
from byterun.errors import ConfigurationError, ConnectionFailedError, ProtocolError, ServiceError

if TYPE_CHECKING:
    from byterun._client import ByteRun

_SIZE = range(1, 1001)
_MAX_MESSAGE = 1024 * 1024
_OPEN_TIMEOUT = 20.0


class Closed(Exception):
    """The WebSocket closed, with its close code (None if there was none) and reason."""

    def __init__(self, code: int | None, reason: str = "") -> None:
        super().__init__(f"closed {code}")
        self.code = code
        self.reason = reason


class Terminal:
    """An open terminal. ``recv()`` gives output as it comes and None once the terminal has ended; ``exit_code`` is
    then the shell's exit code (None if it ended another way)."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.exit_code: int | None = None
        self._ended = False

    def __enter__(self) -> "Terminal":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[bytes]:
        while (piece := self.recv()) is not None:
            yield piece

    def send(self, data: "bytes | str") -> None:
        """Keystrokes or a paste; text is sent as UTF-8."""
        self._send(data.encode("utf-8") if isinstance(data, str) else bytes(data))

    def resize(self, cols: int, rows: int) -> None:
        _check_size(cols, rows)
        self._send(json.dumps({"resize": {"cols": cols, "rows": rows}}))

    def _send(self, message: "bytes | str") -> None:
        if self._ended:
            raise ConnectionFailedError("the terminal has ended")
        try:
            self._connection.send(message)
        except Closed as closed:
            # The output side is left to read the close itself: it alone tells the caller why the terminal ended.
            _raise_for_close(closed.code, closed.reason)
            raise ConnectionFailedError("the terminal has ended") from None

    def recv(self, timeout: float | None = None) -> bytes | None:
        """The next piece of output; None once the terminal has ended. Raises TimeoutError if ``timeout`` passes, and a
        ByteRun error if ByteRun ended the terminal for a reason (access revoked, the sandbox paused...)."""
        while not self._ended:
            try:
                message = self._connection.recv(timeout)
            except Closed as closed:
                self._ended = True
                if self.exit_code is None:  # once the shell's exit is in, however the connection then ends is the end
                    _raise_for_close(closed.code, closed.reason)
                return None
            if isinstance(message, bytes):
                return message
            self._read_control(message)
        return None

    def _read_control(self, text: str) -> None:
        try:
            exit_code = json.loads(text)["exit"]["exitCode"]
        except (ValueError, KeyError, TypeError):
            return  # not the protocol: dropped, as ByteRun sends nothing else
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            self.exit_code = exit_code

    def close(self) -> None:
        """Hangs up; the shell in the sandbox ends."""
        self._ended = True
        self._connection.close()


def open_terminal(client: "ByteRun", sandbox_id: str, cols: int, rows: int) -> Terminal:
    _check_size(cols, rows)
    url = _terminal_url(client._api_url, sandbox_id, cols, rows)
    # No Origin header: ByteRun refuses terminals to browser pages, and this is not one.
    headers = {"Authorization": f"Bearer {client._key}", "User-Agent": f"byterun-python/{byterun.__version__}"}
    connect = client._runtime.websocket_connect or _websockets_connect
    return Terminal(connect(url, headers))


def _terminal_url(api_url: str, sandbox_id: str, cols: int, rows: int) -> str:
    parts = urlsplit(api_url)
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme)
    if scheme is None:
        raise ConfigurationError(f"cannot open a terminal over {parts.scheme}://")
    path = parts.path.rstrip("/") + f"/api/sandboxes/{sandbox_id}/pty"  # under a path prefix, as REST calls are
    return urlunsplit((scheme, parts.netloc, path, f"cols={cols}&rows={rows}", ""))


def _websockets_connect(url: str, headers: dict) -> Any:
    try:
        from websockets.exceptions import InvalidStatus, WebSocketException
        from websockets.sync.client import connect
    except ImportError:
        raise ConfigurationError("terminals need the websockets package: pip install 'byterun[terminal]'") from None
    try:
        return _WebsocketsConnection(connect(url, additional_headers=headers, user_agent_header=None,
                                             open_timeout=_OPEN_TIMEOUT, max_size=_MAX_MESSAGE, compression=None))
    except InvalidStatus as refused:  # an ordinary HTTP refusal before the upgrade
        from byterun._client import _error_from

        answer = refused.response
        raise _error_from(httpx.Response(answer.status_code, content=answer.body or b"",
                                         headers=dict(answer.headers.raw_items()))) from None
    except (OSError, WebSocketException, TimeoutError) as failed:
        raise ConnectionFailedError(f"could not open the terminal ({type(failed).__name__})") from None


class _WebsocketsConnection:
    """The ``websockets`` connection, its close told as :class:`Closed`."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def send(self, message: "bytes | str") -> None:
        from websockets.exceptions import ConnectionClosed

        try:
            self._connection.send(message)
        except ConnectionClosed as closed:
            raise _closed_of(closed) from None

    def recv(self, timeout: float | None) -> "bytes | str":
        from websockets.exceptions import ConnectionClosed

        try:
            return self._connection.recv(timeout)
        except ConnectionClosed as closed:
            raise _closed_of(closed) from None

    def close(self) -> None:
        self._connection.close()


def _closed_of(closed: Any) -> Closed:
    received = getattr(closed, "rcvd", None)
    return Closed(received.code, received.reason) if received is not None else Closed(None)


def _raise_for_close(code: int | None, reason: str) -> None:
    """Only a normal close (1000) is the terminal ending; 4000 + status is ByteRun's refusal; anything else is a
    failure, never mistaken for a clean end."""
    if code in (1000, 1005):  # 1005: a close frame with no code, still a deliberate close
        return
    if code is None or code == 1006:
        raise ConnectionFailedError("the connection to the terminal was lost")
    if 4000 <= code < 5000:
        from byterun._client import _error_from

        try:
            body = json.loads(reason) if reason else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict) or not isinstance(body.get("error"), str):
            body = {"error": "TERMINAL_CLOSED"}
        body.setdefault("message", f"ByteRun ended the terminal ({body['error']})")
        raise _error_from(httpx.Response(code - 4000, json=body))
    if code == 1011:
        raise ServiceError(f"ByteRun ended the terminal ({reason or 'server error'})")
    if code in (1008, 1002, 1003, 1007):
        raise ProtocolError("ByteRun ended the terminal: a message was not the terminal protocol")
    if code == 1009:
        raise ProtocolError("the terminal sent a message larger than 1 MiB")
    if code == 1001:
        raise ServiceError("ByteRun closed the terminal (it is restarting); connect again")
    raise ConnectionFailedError(f"the terminal closed unexpectedly (code {code})")


def _check_size(cols: int, rows: int) -> None:
    for name, value in (("cols", cols), ("rows", rows)):
        if not isinstance(value, int) or isinstance(value, bool) or value not in _SIZE:
            raise ValueError(f"{name} must be a whole number from 1 to 1000")


__all__ = ["Terminal"]
