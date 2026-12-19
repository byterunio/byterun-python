"""cancel(): ask ByteRun to interrupt one run, then wait a little for it to end (spec E.3, Dec-26).

Cancel is a request. It interrupts the kernel and never restarts it, never undoes anything, never starts a project and
never runs code. Only the status says whether the run stopped.
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from byterun._api import ResponseLost, retry_after
from byterun._client import _error_from, _json, _request_id_of, _retry_seconds
from byterun.errors import ConnectionFailedError, ProtocolError, RateLimitedError, ServiceError

if TYPE_CHECKING:
    from byterun._client import ByteRun

_EXECUTION_ID = re.compile(r"exe_[a-z2-7]{26}")
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SERVER_KEY_PREFIX = "srv_"  # keys the server makes for itself
_ATTEMPTS = 3
_RETRIED = (429, 502, 503, 504)
_REQUEST_TIMEOUT = 15.0
_POLL_WAIT = 25  # the most one status read asks the server to hold the connection (its cap is 30)
_READ_GRACE = 2.0  # a status read answers a little after the time it was asked to hold
_MAX_PAUSE = 10.0  # the longest a retry of the cancel waits, whatever Retry-After says
_POLL_PAUSE = 0.5  # between reads when the server answered "still running" sooner than asked
_NOT_CONFIRMED = "the cancel is not confirmed; the run may still be going"


@dataclass(frozen=True)
class CancelResult:
    """What ByteRun said about the run after the cancel.

    ``matched`` False means no run of yours was found under that idempotency key: ``status`` is None, a marker was left
    so a later ``exec`` with that key runs nothing, and a run submitted with another API key keeps going. It never
    means a run stopped. ``dispatched`` False means the code never reached the kernel.
    """

    status: str | None  # None when not matched; else RUNNING | CANCELLED | COMPLETED | FAILED | TIMED_OUT | LOST (open set)
    execution_id: str
    dispatched: bool
    matched: bool
    request_id: str | None

    @property
    def finished(self) -> bool:
        """The run is over, however it ended."""
        return self.matched and self.status != "RUNNING"

    @property
    def cancelled(self) -> bool:
        """A run of yours ended because of a cancel."""
        return self.matched and self.status == "CANCELLED"


def check_idempotency_key(key: object) -> None:
    """Raise if ``key`` cannot be an idempotency key. The message never repeats the key."""
    if not isinstance(key, str):
        raise TypeError("idempotency_key must be a string")
    if not _IDEMPOTENCY_KEY.fullmatch(key) or key.startswith(_SERVER_KEY_PREFIX):
        raise ValueError("idempotency_key must be 1 to 64 of A-Z a-z 0-9 . _ - and must not start with srv_")


def cancel(client: ByteRun, project_id: str, execution_id: str | None, idempotency_key: str | None,
           wait: float) -> CancelResult:
    _check_arguments(execution_id, idempotency_key, wait)
    deadline = client._runtime.monotonic() + wait
    if execution_id is not None:
        path, headers = f"/api/projects/{project_id}/exec/{execution_id}/cancel", None
    else:
        path, headers = f"/api/projects/{project_id}/exec/cancel", {"Idempotency-Key": idempotency_key}
    answer = _read_answer(_send(client, path, headers), execution_id or "")
    if answer.matched and answer.status == "RUNNING" and answer.execution_id:
        return _wait_for_end(client, project_id, answer, deadline)
    return answer


def _check_arguments(execution_id: object, idempotency_key: object, wait: object) -> None:
    if (execution_id is None) == (idempotency_key is None):
        raise ValueError("name the run with exactly one of execution_id or idempotency_key")
    if execution_id is not None:
        if not isinstance(execution_id, str):
            raise TypeError("execution_id must be a string")
        if not _EXECUTION_ID.fullmatch(execution_id):
            raise ValueError("execution_id must look like exe_ followed by 26 letters a-z or digits 2-7")
    if idempotency_key is not None:
        check_idempotency_key(idempotency_key)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)):
        raise TypeError("wait must be a number of seconds")
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("wait must be zero or a positive, finite number of seconds")


def _send(client: ByteRun, path: str, headers: dict[str, str] | None) -> httpx.Response:
    """The cancel itself, tried up to three times: repeating a cancel does no harm."""
    rt = client._runtime
    for attempt in range(1, _ATTEMPTS + 1):
        last = attempt == _ATTEMPTS
        pause = 1.0 * attempt
        try:
            response = rt.interruptible(
                lambda: client._once("POST", path, headers=headers, timeout=_REQUEST_TIMEOUT))
        except ConnectionFailedError as failed:
            if last:
                raise _with_warning(failed)
        except ResponseLost as lost:
            if last:
                raise ServiceError(f"no answer from ByteRun ({lost.reason}); {_NOT_CONFIRMED}",
                                   request_id=lost.request_id) from None
        else:
            if response.status_code not in _RETRIED:
                return response
            if last:
                raise _not_confirmed(response)
            if "Retry-After" in response.headers:
                pause = min(retry_after(response, pause), _MAX_PAUSE)
        rt.sleep(pause + rt.jitter())
    raise AssertionError("unreachable")  # pragma: no cover


def _read_answer(response: httpx.Response, named_id: str) -> CancelResult:
    if not _is_about_a_run(response):
        raise _error_from(response)
    body = _json(response)
    if not isinstance(body, dict) or not isinstance(body.get("status"), str):
        raise ProtocolError("ByteRun answered the cancel with something unexpected",
                            status_code=response.status_code, request_id=_request_id_of(response))
    matched = body.get("matched") is not False  # an absent field means a real run
    found_id = body.get("executionId")
    return CancelResult(status=body["status"] if matched else None,
                        execution_id=found_id if isinstance(found_id, str) else named_id,
                        dispatched=body.get("dispatched") is not False, matched=matched,
                        request_id=_request_id_of(response))


def _wait_for_end(client: ByteRun, project_id: str, answer: CancelResult, deadline: float) -> CancelResult:
    """Read the run's status until it is final or ``wait`` runs out. Never sends the cancel again.

    The cancel was delivered, so a failed read is not an error: the answer stays RUNNING.
    """
    rt = client._runtime
    path = f"/api/projects/{project_id}/exec/{answer.execution_id}"
    while (remaining := deadline - rt.monotonic()) > 0:
        asked = max(1, min(_POLL_WAIT, int(remaining)))
        started = rt.monotonic()
        try:
            response = rt.interruptible(lambda: client._once(
                "GET", path, params={"waitSeconds": asked}, timeout=remaining + _READ_GRACE))
        except (ConnectionFailedError, ResponseLost):
            return answer
        status = _status_in(response)
        if status is None:
            return answer
        if status != "RUNNING":
            body = _json(response)
            return dataclasses.replace(answer, status=status, dispatched=answer.dispatched and body.get("dispatched") is not False)
        if rt.monotonic() - started < asked:
            rt.sleep(min(_POLL_PAUSE, max(0.0, deadline - rt.monotonic())))
    return answer


def _status_in(response: httpx.Response) -> str | None:
    """The run's status from a status read, or None if the read did not answer with one."""
    if response.status_code != 202 and not _is_about_a_run(response):
        return None
    body = _json(response)
    status = body.get("status") if isinstance(body, dict) else None
    return status if isinstance(status, str) else None


def _is_about_a_run(response: httpx.Response) -> bool:
    """200 and 202 describe the run; so does 410, which says the run ended long ago and names its status."""
    if response.status_code in (200, 202):
        return True
    body = _json(response)
    return response.status_code == 410 and isinstance(body, dict) and body.get("error") == "EXECUTION_EXPIRED"


def _not_confirmed(response: httpx.Response) -> RateLimitedError | ServiceError:
    common = {"status_code": response.status_code, "request_id": _request_id_of(response)}
    if response.status_code == 429:
        body = _json(response)
        return RateLimitedError(f"ByteRun is limiting requests; {_NOT_CONFIRMED}",
                                retry_after_seconds=_retry_seconds(response, body if isinstance(body, dict) else {}),
                                **common)
    return ServiceError(f"ByteRun answered {response.status_code}; {_NOT_CONFIRMED}", **common)


def _with_warning(error: ConnectionFailedError) -> ConnectionFailedError:
    error.message = f"{error.message}; {_NOT_CONFIRMED}"
    error.args = (error.message,)
    return error
