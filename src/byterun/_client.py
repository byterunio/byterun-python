"""The client: ByteRun(), project(), and what a Project can do (start, stop, status, exec)."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from byterun import _auth
from byterun._api import Api, ResponseLost, retry_after
from byterun._runtime import Runtime
from byterun.errors import (
    AmbiguousProjectError,
    AuthenticationError,
    ByteRunError,
    ExecutionBusyError,
    ExecutionOutcomeUnknownError,
    InvalidRequestError,
    InvalidSourceFileError,
    NotFoundError,
    PermissionDeniedError,
    PlanLimitExceededError,
    ProjectNotRunningError,
    ProjectStartFailedError,
    ProjectStartTimeoutError,
    ProtocolError,
    RateLimitedError,
    ServiceError,
    ConnectionFailedError,
)

__all__ = ["ByteRun", "Project", "ExecResult", "Output", "ExecError"]

_PROJECT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_EXEC_GRACE_SECONDS = 30.0  # the server stops a run at its timeout, then interrupts; leave room before giving up on the answer
_SAFE_ATTEMPTS = 3
_POLL_START, _POLL_MAX = 2.0, 10.0
_MAX_SOURCE_BYTES = 16 * 1024 * 1024  # exec_file reads the whole file into memory; the server's own limit is far lower

# What the backend calls a state, and what the SDK calls it. Anything else is passed through unchanged.
_STATUS_NAMES = {"PROVISIONING": "STARTING", "RUNNING": "READY"}


@dataclass(frozen=True)
class ExecError:
    code: str
    name: str
    message: str
    traceback: list[str]


@dataclass(frozen=True)
class Output:
    kind: str
    mime: dict[str, str]
    truncated: bool


@dataclass(frozen=True)
class ExecResult:
    """What happened when the code ran. A Python exception or a timeout is a result, not an exception."""

    status: str  # COMPLETED | FAILED | TIMED_OUT (open set)
    stdout: str
    stderr: str
    outputs: list[Output]
    error: ExecError | None
    execution_id: str
    request_id: str | None
    execution_count: int | None
    duration_ms: int | None
    truncation: dict[str, Any]
    kernel_restarted: bool
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "COMPLETED"


_REQUEST_ID_KEY = "byterun_request_id"


def _request_id_of(response: httpx.Response) -> str | None:
    """The id this SDK sent with the request that got this response (falling back to what the server echoed)."""
    return response.extensions.get(_REQUEST_ID_KEY) or response.headers.get("X-Request-Id")


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_from(response: httpx.Response, *, executing: bool = False) -> ByteRunError:
    """Turn a non-2xx answer into the right exception. Never includes headers, the key or the code."""
    status = response.status_code
    body = _json(response)
    body = body if isinstance(body, dict) else {}
    raw = body.get("error") if isinstance(body.get("error"), str) else None
    code = (raw or "").upper()
    message = body.get("message") if isinstance(body.get("message"), str) and body.get("message") else f"ByteRun answered {status}"
    request_id = _request_id_of(response)
    common = {"status_code": status, "request_id": request_id}
    wait = _retry_seconds(response, body)

    if executing and (code == "KERNEL_NOT_READY" or body.get("dispatched") is False):
        # The backend says the code was never sent (spec D30): a definite "did not run", unlike a plain 502.
        return ProjectNotRunningError(message, status="WAITING_FOR_KERNEL", **common)
    if status >= 500 and executing:
        return ExecutionOutcomeUnknownError(
            message, reason="kernel_unavailable" if code == "KERNEL_UNAVAILABLE" else "server_error",
            kernel_restarted=body.get("kernelRestarted") if isinstance(body.get("kernelRestarted"), bool) else None, **common)
    if _json(response) is None and status != 429:  # a firewall page or a proxy error, not ByteRun
        return ProtocolError(f"ByteRun answered {status} with something that is not JSON", **common)
    if status >= 500:
        return ServiceError(message, **common)
    if status == 401:
        return AuthenticationError(message, reason=raw, **common)
    if status == 402:
        return PlanLimitExceededError(message, reason=body.get("reason") or raw, **common)
    if status == 403:
        scope = body.get("missing_scope") or body.get("missingScope")
        return PermissionDeniedError(message, missing_scope=scope if isinstance(scope, str) else None, **common)
    if status == 404:
        return NotFoundError(message, **common)
    if status == 429:
        if code == "EXECUTION_BUSY":
            return ExecutionBusyError(message, retry_after_seconds=wait, **common)
        return RateLimitedError(message, retry_after_seconds=wait, **common)
    if status == 409:
        if code == "PROJECT_NOT_RUNNING":
            return ProjectNotRunningError(message, status=body.get("status"), **common)
        if code == "AMBIGUOUS_PROJECT":
            return AmbiguousProjectError(message, **common)
    if status in (400, 413, 415):
        return InvalidRequestError(message, code=code or None, **common)
    return ByteRunError(message, code=raw or "BYTERUN_ERROR", **common)


def _retry_seconds(response: httpx.Response, body: dict) -> float | None:
    if "Retry-After" in response.headers:
        return retry_after(response, 5.0)
    value = body.get("retryAfterSeconds")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class ByteRun:
    """The entry point. Creating one makes no network call.

    The key comes from ``api_key``, then ``BYTERUN_API_KEY``, then the file ``byterun login`` saved.
    """

    def __init__(self, api_key: str | None = None, *, base_url: str | None = None, runtime: Runtime | None = None) -> None:
        resolved = _auth.resolve(api_key, base_url)
        self._key = resolved.api_key
        self.credential_source = resolved.source
        self._runtime = runtime or Runtime()
        self._api = Api(resolved.api_url, self._runtime)

    def __repr__(self) -> str:  # never the key
        return f"ByteRun(credential_source={self.credential_source!r})"

    def __enter__(self) -> "ByteRun":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Closes the HTTP connections. Stops nothing."""
        self._api.close()

    def project(self, name: str | None = None, *, create: bool = True) -> "Project":
        """The key's default project, or the project called ``name``.

        With a name that does not exist yet and ``create=True`` (and the key's ``project:create`` permission) the
        project is created. Without a name nothing is ever created.
        """
        body: dict[str, Any] = {}
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("name must be a non-empty string")
            body = {"name": name, "create": create}
        data = self._call("POST", "/api/agent/projects/resolve", json=body, safe=True)
        if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not _PROJECT_ID.fullmatch(data["id"]):
            raise ProtocolError("ByteRun answered the project lookup with something unexpected")
        return Project(self, data["id"], str(data.get("name") or ""), str(data.get("slug") or ""), bool(data.get("created")))

    # -- calls

    def _call(self, method: str, path: str, *, json: dict | None = None, safe: bool = False,
              ok: tuple[int, ...] = (200,)) -> Any:
        """One call. ``safe`` means repeating it does no harm, so a lost connection, a 5xx or a rate limit is retried."""
        response = self._send(method, path, json=json, safe=safe)
        if response.status_code not in ok:
            raise _error_from(response)
        data = _json(response)
        return data if data is not None else {}

    def _send(self, method: str, path: str, *, json: dict | None, safe: bool, timeout: float | None = None,
              executing: bool = False) -> httpx.Response:
        attempts = _SAFE_ATTEMPTS if safe else 1
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            request_id = str(uuid.uuid4())  # a fresh id for every attempt; correlation only, never an idempotency key
            try:
                response = self._api.send(method, path, json=json, key=self._key, timeout=timeout, request_id=request_id)
            except ConnectionFailedError as failed:
                if last:
                    failed.request_id = request_id
                    raise
                self._runtime.sleep(1.0 * attempt)
                continue
            except ResponseLost as lost:
                if not safe or last:
                    if executing:
                        raise ExecutionOutcomeUnknownError(
                            "no answer came back; the code may or may not have run", reason=lost.reason,
                            request_id=request_id) from None
                    raise ServiceError(f"no answer from ByteRun ({lost.reason})", request_id=request_id) from None
                self._runtime.sleep(1.0 * attempt)
                continue
            response.extensions[_REQUEST_ID_KEY] = request_id
            echoed = response.headers.get("X-Request-Id")
            if executing and echoed is not None and echoed != request_id:
                # Someone else's answer (a proxy, a mixed-up connection): never read it as this run's result.
                raise ExecutionOutcomeUnknownError(
                    "the answer was for a different request; the code may or may not have run", reason="bad_response",
                    status_code=response.status_code, request_id=request_id)
            if safe and not last and (response.status_code in (429, 502, 503, 504)):
                self._runtime.sleep(retry_after(response, 1.0 * attempt) if "Retry-After" in response.headers else 1.0 * attempt)
                continue
            return response
        raise AssertionError("unreachable")  # pragma: no cover


class Project:
    """A handle on one project. Holds no state; every method asks the server."""

    def __init__(self, client: ByteRun, project_id: str, name: str, slug: str, created: bool) -> None:
        self._client = client
        self.id = project_id
        self.name = name  # as it was when project() was called
        self.slug = slug
        self.created = created

    def __repr__(self) -> str:
        return f"Project(id={self.id!r}, name={self.name!r})"

    def status(self) -> str:
        """One read: STOPPED, STOPPING, STARTING, READY, FAILED, CRASHED (an open set: new ones may appear)."""
        data = self._client._call("GET", f"/api/projects/{self.id}", safe=True)
        state = data.get("status") if isinstance(data, dict) else None
        if not isinstance(state, str):
            raise ProtocolError("ByteRun answered the project status with something unexpected")
        return _STATUS_NAMES.get(state, state)

    def start(self, *, timeout: float = 300, on_status: Callable[[str], None] | None = None) -> str:
        """Start the project if needed and wait until it is READY. Safe to repeat. Spends plan allowance.

        On timeout the start is not cancelled: ProjectStartTimeoutError says so, and calling start() again keeps waiting.
        """
        rt = self._client._runtime
        deadline = rt.monotonic() + timeout
        last = None
        delay = _POLL_START
        restarted = False

        def note(state: str) -> None:
            nonlocal last
            if state != last:
                last = state
                if on_status:
                    on_status(state)

        while True:
            response = self._client._send("POST", f"/api/projects/{self.id}/ensure-running", json=None, safe=True)
            body = _json(response)
            body = body if isinstance(body, dict) else {}
            if response.status_code in (200, 202):
                if body.get("ready") is True or body.get("status") == "RUNNING":
                    note("READY")
                    return "READY"
                note("STARTING")
                state = self._poll_until_settled(deadline, delay, note)
                if state == "READY":
                    return "READY"
                if state in ("FAILED", "CRASHED"):
                    raise ProjectStartFailedError(f"the project ended in state {state} while starting")
                if state == "STOPPED" and not restarted:  # stopped under us once: ask again
                    restarted = True
                    continue
                if state == "TIMEOUT":
                    raise ProjectStartTimeoutError(
                        f"the project was still starting after {timeout:g} seconds; the start continues, call start() again to keep waiting",
                        last_state=last)
                raise ProjectStartFailedError(f"the project is {state}")
            code = str(body.get("error", "")).lower()
            if response.status_code == 409 and code == "project_stopping":
                note("STOPPING")
                if rt.monotonic() >= deadline:
                    raise ProjectStartTimeoutError(f"the project was still stopping after {timeout:g} seconds", last_state=last)
                rt.sleep(retry_after(response, 2.0))
                continue
            raise _error_from(response)

    def _poll_until_settled(self, deadline: float, delay: float, note: Callable[[str], None]) -> str:
        rt = self._client._runtime
        while True:
            if rt.monotonic() >= deadline:
                return "TIMEOUT"
            rt.sleep(delay)
            delay = min(delay * 1.5, _POLL_MAX)
            state = self.status()
            note(state)
            if state != "STARTING":
                return state

    def stop(self) -> str:
        """Ask for the project to stop. Never waits and is never done for you. Needs the start/stop permission."""
        data = self._client._call("POST", f"/api/projects/{self.id}/stop", safe=True)
        state = data.get("status") if isinstance(data, dict) else None
        return _STATUS_NAMES.get(state, state) if isinstance(state, str) else "STOPPING"

    def exec(self, code: str, *, timeout: float = 60, auto_start: bool = True, start_timeout: float = 300,
             on_status: Callable[[str], None] | None = None) -> ExecResult:
        """Run Python in the project's agent kernel. State persists between calls until the project stops.

        ``timeout`` limits the run itself. Sent once and never blindly repeated: if the answer is lost you get
        ExecutionOutcomeUnknownError, which does not tell you whether the code ran. The one exception is a
        project that stopped between start and run: that is a definite "did not run" and is asked once more.
        """
        if not isinstance(code, str):
            raise TypeError("code must be a string")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0 or timeout != timeout or timeout == float("inf"):
            raise ValueError("timeout must be a positive number of seconds")
        if auto_start:
            self.start(timeout=start_timeout, on_status=on_status)
        for attempt in (1, 2):
            response = self._submit(code, timeout)
            if response.status_code == 200:
                return _result(response)
            error = _error_from(response, executing=True)
            if isinstance(error, ProjectNotRunningError) and auto_start and attempt == 1:
                if error.status == "WAITING_FOR_KERNEL":
                    self._client._runtime.sleep(retry_after(response, 5.0))  # the project is up; its kernel is not yet
                else:
                    self.start(timeout=start_timeout, on_status=on_status)
                continue
            raise error
        raise AssertionError("unreachable")  # pragma: no cover

    def exec_file(self, path: str | os.PathLike[str], *, timeout: float = 60, auto_start: bool = True,
                  start_timeout: float = 300, on_status: Callable[[str], None] | None = None) -> ExecResult:
        """Run one local ``.py`` file's text exactly as ``exec(text)`` would.

        Nothing else is uploaded: no imports, no neighbouring files, no directory, and the path is not sent.
        Whatever the file imports or opens must already exist in the project. The path is read as given, relative
        to the current directory, so never pass a path an AI model chose without checking it first.
        Local problems raise before any request is made and before the project is started.
        """
        code = _read_source(path)
        return self.exec(code, timeout=timeout, auto_start=auto_start, start_timeout=start_timeout, on_status=on_status)

    def _submit(self, code: str, timeout: float) -> httpx.Response:
        return self._client._send("POST", f"/api/projects/{self.id}/exec", json={"code": code, "timeoutSeconds": timeout},
                                  safe=False, timeout=timeout + _EXEC_GRACE_SECONDS, executing=True)


def _read_source(path: str | os.PathLike[str]) -> str:
    """The text of a local .py file, read once. Raises FileNotFoundError, IsADirectoryError or InvalidSourceFileError."""
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError("path must be a string or a path")
    file = Path(path)
    if file.is_dir():
        raise IsADirectoryError(f"{file} is a directory, not a .py file")
    if file.suffix.lower() != ".py":
        raise InvalidSourceFileError("exec_file runs .py files; use exec() to run arbitrary text")
    too_big = InvalidSourceFileError(f"the file is larger than {_MAX_SOURCE_BYTES // (1024 * 1024)} MiB")
    if file.stat().st_size > _MAX_SOURCE_BYTES:
        raise too_big
    with file.open("rb") as handle:
        data = handle.read(_MAX_SOURCE_BYTES + 1)  # one read: what is sent is what ran, even if the file grows meanwhile
    if len(data) > _MAX_SOURCE_BYTES:
        raise too_big
    try:
        return data.decode("utf-8-sig")  # a UTF-8 byte order mark is dropped
    except UnicodeDecodeError:
        raise InvalidSourceFileError("the file is not valid UTF-8") from None


def _result(response: httpx.Response) -> ExecResult:
    data = _json(response)
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise ExecutionOutcomeUnknownError("ByteRun answered 200 with a body that is not a result", reason="bad_response",
                                           status_code=response.status_code, request_id=_request_id_of(response))
    error = data.get("error")
    outputs = [Output(str(o.get("kind", "")), dict(o.get("mime") or {}), bool(o.get("truncated")))
               for o in data.get("outputs") or [] if isinstance(o, dict)]
    return ExecResult(
        status=data["status"],
        stdout=str(data.get("stdout") or ""),
        stderr=str(data.get("stderr") or ""),
        outputs=outputs,
        error=ExecError(str(error.get("code", "")), str(error.get("name", "")), str(error.get("value", "")),
                        [str(line) for line in error.get("traceback") or []]) if isinstance(error, dict) else None,
        execution_id=str(data.get("executionId") or ""),
        request_id=_request_id_of(response),
        execution_count=data.get("executionCount") if isinstance(data.get("executionCount"), int) else None,
        duration_ms=data.get("durationMs") if isinstance(data.get("durationMs"), int) else None,
        truncation=dict(data.get("truncation") or {}),
        kernel_restarted=bool(data.get("kernelRestarted")),
        raw=data,
    )
