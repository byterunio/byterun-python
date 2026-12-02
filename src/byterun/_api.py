"""A thin HTTP layer over httpx for the calls the CLI makes. It decides nothing about what a status means."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

import byterun
from byterun._runtime import Runtime
from byterun.errors import ConnectionFailedError

_MAX_RETRY_AFTER = 60.0
# Failures before a single byte of the request could have reached the server.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol, httpx.ProxyError)


class ResponseLost(Exception):
    """The request may have reached the server but no usable answer came back. Internal: callers turn it into an error."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Api:
    def __init__(self, base_url: str, runtime: Runtime) -> None:
        self.host = urlsplit(base_url).netloc
        # Redirects are never followed: the UI host answers a key with a 302 to sign-in, which must
        # surface as an error and not be mistaken for a success.
        self._client = httpx.Client(
            base_url=base_url,
            transport=runtime.transport,
            timeout=httpx.Timeout(15.0),
            follow_redirects=False,
            headers={"User-Agent": f"byterun-python/{byterun.__version__}"},
        )

    def request(self, method: str, path: str, *, json: dict | None = None, key: str | None = None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {key}"} if key else None
        try:
            return self._client.request(method, path, json=json, headers=headers)
        except httpx.HTTPError as error:
            # The error text can name the URL; it never carries the key or the body.
            raise ConnectionFailedError(f"cannot reach ByteRun at {self.host} ({type(error).__name__})") from None

    def send(self, method: str, path: str, *, json: dict | None = None, key: str | None = None,
             timeout: float | None = None, request_id: str | None = None) -> httpx.Response:
        """Like request(), but tells apart "never sent" (ConnectionFailedError) from "may have arrived" (ResponseLost)."""
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if request_id:
            headers["X-Request-Id"] = request_id
        extra = {} if timeout is None else {"timeout": httpx.Timeout(timeout, connect=15.0)}
        try:
            return self._client.request(method, path, json=json, headers=headers, **extra)
        except _NOT_SENT:
            raise ConnectionFailedError(f"cannot reach ByteRun at {self.host}") from None
        except httpx.TimeoutException:
            raise ResponseLost("response_timeout") from None
        except httpx.HTTPError:
            raise ResponseLost("connection_lost") from None

    def close(self) -> None:
        self._client.close()


def retry_after(response: httpx.Response, default: float) -> float:
    """Seconds the server asked us to wait, capped at one minute."""
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return min(default, _MAX_RETRY_AFTER)
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER)


def error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    value = body.get("error") if isinstance(body, dict) else None
    return value if isinstance(value, str) else None
