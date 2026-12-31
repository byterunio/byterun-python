"""A thin HTTP layer over httpx for the calls the CLI makes. It decides nothing about what a status means."""

from __future__ import annotations

import ssl
from contextlib import contextmanager
from typing import Iterator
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
            raise _unreachable(self.host, error, detail=f" ({type(error).__name__})") from None

    def send(self, method: str, path: str, *, json: dict | None = None, key: str | None = None,
             timeout: float | None = None, headers: dict[str, str] | None = None, params: dict | None = None,
             content=None) -> httpx.Response:
        """Like request(), but tells apart "never sent" (ConnectionFailedError) from "may have arrived" (ResponseLost)."""
        with self._sending():
            return self._client.request(method, path, json=json, params=params, content=content,
                                        headers=_authorized(key, headers), **_limit(timeout))

    @contextmanager
    def stream(self, method: str, path: str, *, key: str | None = None, timeout: float | None = None,
               headers: dict[str, str] | None = None, params: dict | None = None,
               json: dict | None = None) -> Iterator[httpx.Response]:
        """Like send(), with the body left unread. A failure while the caller reads it is ResponseLost too."""
        with self._sending(), self._client.stream(method, path, params=params, json=json,
                                                  headers=_authorized(key, headers), **_limit(timeout)) as response:
            yield response

    @contextmanager
    def _sending(self) -> Iterator[None]:
        try:
            yield
        except _NOT_SENT as error:
            raise _unreachable(self.host, error) from None
        except httpx.TimeoutException:
            raise ResponseLost("response_timeout") from None
        except httpx.HTTPError:
            raise ResponseLost("connection_lost") from None

    def close(self) -> None:
        self._client.close()


def _unreachable(host: str, error: BaseException, detail: str = "") -> ConnectionFailedError:
    if _is_untrusted_certificate(error):
        return ConnectionFailedError(
            f"cannot reach ByteRun at {host}: its TLS certificate is not trusted on this machine. Behind a company "
            "proxy that inspects TLS? Set SSL_CERT_FILE to a file holding your company's root certificate")
    return ConnectionFailedError(f"cannot reach ByteRun at {host}{detail}")


def _is_untrusted_certificate(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        error = error.__cause__ or error.__context__
    return False


def _authorized(key: str | None, headers: dict[str, str] | None) -> dict[str, str] | None:
    return {**(headers or {}), **({"Authorization": f"Bearer {key}"} if key else {})} or None


def _limit(timeout: float | None) -> dict:
    return {} if timeout is None else {"timeout": httpx.Timeout(timeout, connect=15.0)}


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
