"""The client: ByteRun(), project(), and what a Project can do (start, stop, status, exec)."""

from __future__ import annotations

import enum
import logging
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx

from byterun import _auth
from byterun._api import Api, ResponseLost, retry_after
from byterun._runtime import Runtime
from byterun.errors import (
    AmbiguousProjectError,
    AuthenticationError,
    ByteRunError,
    ConflictError,
    ConnectionExistsError,
    ExecutionBusyError,
    ExecutionExpiredError,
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
    SandboxCapacityError,
    SandboxNotRunningError,
)

__all__ = ["ByteRun", "Project", "ExecResult", "Output", "ExecError", "CancelResult"]

_PROJECT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SUBMIT_WAIT, _POLL_WAIT = 20, 25  # seconds a call may hold the connection for the run (the server's cap is 30)
_HTTP_GRACE = 30.0  # added to a wait for the HTTP timeout, so the server's answer arrives before the client gives up
_DEADLINE_SLACK = 90.0  # on top of the run's own timeout: the overall deadline for submit and poll together
_CANCEL_TIMEOUT = 5.0
_log = logging.getLogger("byterun")
_SAFE_ATTEMPTS = 3
_POLL_START, _POLL_MAX = 2.0, 10.0
_MAX_SOURCE_BYTES = 16 * 1024 * 1024  # exec_file reads the whole file into memory; the server's own limit is far lower

_CATALOG_CODES = ("flavor_not_found", "template_not_found", "SANDBOX_NOT_FOUND", "TEMPLATE_NOT_FOUND")
# Sandbox answers that are a conflict with what is there; nothing changed (the code names which).
_SANDBOX_CONFLICTS = ("SANDBOX_ENDED", "CONTEXT_BUSY", "FILE_EXISTS", "DIRECTORY_NOT_EMPTY")

_DEAD_KEY = {"API_KEY_REVOKED": "revoked", "API_KEY_EXPIRED": "expired"}  # anything else is passed through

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
_SOURCE_KEY = "byterun_credential_source"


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

    if 300 <= status < 400:
        # Redirects are never followed. ByteRun sends an unrecognised or missing credential to its sign-in page.
        return AuthenticationError("ByteRun did not accept the credential (it answered with a redirect to sign-in)",
                                   reason="redirected", credential_source=response.extensions.get(_SOURCE_KEY), **common)

    if status == 503 and code == "SANDBOX_CAPACITY":  # refused before anything was made or run
        return SandboxCapacityError(message, retry_after_seconds=wait, **common)
    if status == 409 and code == "SANDBOX_NOT_RUNNING":  # refused before the sandbox was reached
        return SandboxNotRunningError(message, status=body.get("status") if isinstance(body.get("status"), str) else None,
                                      hint=body.get("hint") if isinstance(body.get("hint"), str) else None, **common)
    if executing and (code == "KERNEL_NOT_READY" or body.get("dispatched") is False):
        # The backend says the code was never sent: a definite "did not run", unlike a plain 502.
        return ProjectNotRunningError(message, status="WAITING_FOR_KERNEL", **common)
    if status >= 500 and executing:
        return ExecutionOutcomeUnknownError(
            message, reason="kernel_unavailable" if code == "KERNEL_UNAVAILABLE" else "server_error",
            kernel_restarted=body.get("kernelRestarted") if isinstance(body.get("kernelRestarted"), bool) else None,
            execution_id=body.get("executionId") if isinstance(body.get("executionId"), str) else None, **common)
    if _json(response) is None and status != 429:  # a firewall page or a proxy error, not ByteRun
        return ProtocolError(f"ByteRun answered {status} with something that is not JSON", **common)
    if status >= 500:
        return ServiceError(message, **common)
    if status == 401:
        return AuthenticationError(message, reason=_DEAD_KEY.get(code, raw),
                                   credential_source=response.extensions.get(_SOURCE_KEY), **common)
    if status == 402:
        # ``limitReason`` names the limit (gpu_not_allowed, allowance_exhausted, ...); ``reason`` only the kind.
        return PlanLimitExceededError(message, reason=body.get("limitReason") or body.get("reason") or raw, **common)
    if status == 403:
        scope = body.get("missing_scope") or body.get("missingScope")
        return PermissionDeniedError(message, missing_scope=scope if isinstance(scope, str) else None, **common)
    if status == 404:
        # An unknown template or flavor keeps its own code, so it is not read as a missing project.
        return NotFoundError(message, code=raw if raw in _CATALOG_CODES else None, **common)
    if status == 410 and code == "EXECUTION_EXPIRED":
        return ExecutionExpiredError(
            message, reason=body.get("reason") if isinstance(body.get("reason"), str) else None,
            execution_id=body.get("executionId") if isinstance(body.get("executionId"), str) else None,
            final_status=body.get("status") if isinstance(body.get("status"), str) else None, **common)
    if status == 409 and code in _SANDBOX_CONFLICTS:
        return ConflictError(message, code=code, **common)
    if status == 429 and code == "SANDBOX_LIMIT_REACHED":
        return PlanLimitExceededError(message, reason=code, **common)
    if status == 409 and code == "DATA_GATEWAY_UNAVAILABLE":
        return InvalidRequestError(message, code=str(body.get("reason") or code), **common)
    if status == 429:
        if code == "EXECUTION_BUSY":
            return ExecutionBusyError(message, retry_after_seconds=wait, **common)
        return RateLimitedError(message, retry_after_seconds=wait, **common)
    if status == 409:
        if code == "PROJECT_NOT_RUNNING":
            return ProjectNotRunningError(message, status=body.get("status"), **common)
        if code == "AMBIGUOUS_PROJECT":
            return AmbiguousProjectError(message, **common)
        if code == "PROJECT_COMPUTE_MISMATCH":
            return ConflictError(message, code=code, **common)
        if code == "CONNECTION_EXISTS":
            return ConnectionExistsError(message, **common)
    if status in (400, 413, 415, 422):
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
        self._api_url = resolved.api_url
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

    @property
    def sandbox(self) -> "Sandboxes":
        """Sandboxes: ``client.sandbox.create(template=...)``, ``client.sandbox.get("sbx_...")``."""
        from byterun._sandbox import Sandboxes

        return Sandboxes(self)

    def whoami(self) -> "Identity":
        """What the key in use is: organization, permissions, projects, expiry, allowance. Asks every time."""
        return _identity.whoami(self)

    def project(self, name: str | None = None, *, create: bool = True, template: str | None = None,
                flavor: str | None = None, template_version: str | None = None) -> "Project":
        """The key's default project, or the project called ``name``.

        With a name that does not exist yet and ``create=True`` (and the key's ``project:create`` permission) the
        project is created. Without a name nothing is ever created.

        ``template`` (the software image), ``flavor`` (the machine size, for example ``"medium"`` or ``"gpu_starter"``)
        and ``template_version`` choose the compute of a project this call creates; ByteRun fills in what you leave out.
        They need a name. An existing project is never changed: if it differs from what you ask for, that is a
        ConflictError with ``code="PROJECT_COMPUTE_MISMATCH"``.
        """
        asked = {key: value for key, value in
                 (("template", template), ("flavor", flavor), ("template_version", template_version)) if value is not None}
        for key, value in asked.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} must be a non-empty string")
        if asked and name is None:
            raise ValueError("pass a project name to choose a template or flavor")
        body: dict[str, Any] = {}
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("name must be a non-empty string")
            body = {"name": name, "create": create, **asked}
        data = self._call("POST", "/api/agent/projects/resolve", json=body, safe=True)
        if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not _PROJECT_ID.fullmatch(data["id"]):
            raise ProtocolError("ByteRun answered the project lookup with something unexpected")
        compute = {key: data[key] if isinstance(data.get(key), str) else None
                   for key in ("template", "flavor", "template_version")}
        if any(compute[key] != value for key, value in asked.items()):
            # A ByteRun that does not know these options ignores them: never hand back a machine that was not asked for.
            raise ProtocolError(f"ByteRun did not confirm the compute asked for; check project {name!r} before using it")
        return Project(self, data["id"], str(data.get("name") or ""), str(data.get("slug") or ""),
                       bool(data.get("created")), **compute)

    # -- calls

    def _call(self, method: str, path: str, *, json: dict | None = None, safe: bool = False,
              ok: tuple[int, ...] = (200,)) -> Any:
        """One call. ``safe`` means repeating it does no harm, so a lost connection, a 5xx or a rate limit is retried."""
        response = self._send(method, path, json=json, safe=safe)
        if response.status_code not in ok:
            raise _error_from(response)
        data = _json(response)
        return data if data is not None else {}

    def _once(self, method: str, path: str, *, json: dict | None = None, headers: dict[str, str] | None = None,
              timeout: float | None = None, executing: bool = False, params: dict | None = None,
              content=None) -> httpx.Response:
        """One request, no retry. A lost connection raises ConnectionFailedError (not sent) or ResponseLost (may have arrived).

        Each call gets a fresh X-Request-Id, for correlation only and never as an idempotency key. With ``executing``,
        an answer that echoes a different id is never read as this run's.
        """
        request_id = str(uuid.uuid4())
        try:
            response = self._api.send(method, path, json=json, key=self._key, timeout=timeout, params=params,
                                      content=content, headers={**(headers or {}), "X-Request-Id": request_id})
        except (ConnectionFailedError, ResponseLost) as failed:
            failed.request_id = request_id
            raise
        response.extensions.update({_REQUEST_ID_KEY: request_id, _SOURCE_KEY: self.credential_source})
        echoed = response.headers.get("X-Request-Id")
        if executing and echoed is not None and echoed != request_id:
            # Someone else's answer (a proxy, a mixed-up connection).
            raise ExecutionOutcomeUnknownError(
                "the answer was for a different request; the code may or may not have run", reason="bad_response",
                status_code=response.status_code, request_id=request_id)
        return response

    @contextmanager
    def _stream(self, method: str, path: str, *, params: dict | None = None,
                timeout: float | None = None, json: dict | None = None) -> Iterator[httpx.Response]:
        """One request whose body the caller reads, with its own request id."""
        request_id = str(uuid.uuid4())
        try:
            with self._api.stream(method, path, key=self._key, params=params, timeout=timeout, json=json,
                                  headers={"X-Request-Id": request_id}) as response:
                response.extensions.update({_REQUEST_ID_KEY: request_id, _SOURCE_KEY: self.credential_source})
                yield response
        except (ConnectionFailedError, ResponseLost) as failed:
            failed.request_id = request_id
            raise

    def _send(self, method: str, path: str, *, json: dict | None, safe: bool) -> httpx.Response:
        attempts = _SAFE_ATTEMPTS if safe else 1
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            try:
                response = self._once(method, path, json=json)
            except ConnectionFailedError:
                if last:
                    raise
                self._runtime.sleep(1.0 * attempt)
                continue
            except ResponseLost as lost:
                if last:
                    raise ServiceError(f"no answer from ByteRun ({lost.reason})", request_id=lost.request_id) from None
                self._runtime.sleep(1.0 * attempt)
                continue
            if safe and not last and (response.status_code in (429, 502, 503, 504)):
                self._runtime.sleep(retry_after(response, 1.0 * attempt) if "Retry-After" in response.headers else 1.0 * attempt)
                continue
            return response
        raise AssertionError("unreachable")  # pragma: no cover


class Project:
    """A handle on one project. Holds no state; every method asks the server."""

    def __init__(self, client: ByteRun, project_id: str, name: str, slug: str, created: bool, *,
                 template: str | None = None, flavor: str | None = None, template_version: str | None = None) -> None:
        self._client = client
        self.id = project_id
        self.name = name  # as it was when project() was called
        self.slug = slug
        self.created = created
        self.template = template  # the compute, as it was when project() was called
        self.flavor = flavor
        self.template_version = template_version

    def __repr__(self) -> str:
        return f"Project(id={self.id!r}, name={self.name!r})"

    def status(self) -> str:
        """One read: STOPPED, STOPPING, STARTING, READY, FAILED, CRASHED (an open set: new ones may appear)."""
        return self._read()[0]

    def _read(self) -> "tuple[str, dict]":
        """The status, and why the start failed when ByteRun says."""
        data = self._client._call("GET", f"/api/projects/{self.id}", safe=True)
        state = data.get("status") if isinstance(data, dict) else None
        if not isinstance(state, str):
            raise ProtocolError("ByteRun answered the project status with something unexpected")
        failure = data.get("startFailure")
        return _STATUS_NAMES.get(state, state), failure if isinstance(failure, dict) else {}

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
                state, failure = self._poll_until_settled(deadline, delay, note)
                if state == "READY":
                    return "READY"
                if state in ("FAILED", "CRASHED"):
                    raise _start_failed(state, failure)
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

    def _poll_until_settled(self, deadline: float, delay: float, note: Callable[[str], None]) -> "tuple[str, dict]":
        rt = self._client._runtime
        while True:
            if rt.monotonic() >= deadline:
                return "TIMEOUT", {}
            rt.sleep(delay)
            delay = min(delay * 1.5, _POLL_MAX)
            state, failure = self._read()
            note(state)
            if state != "STARTING":
                return state, failure

    def upload(self, remote_path: str, data: "bytes | os.PathLike[str]", *, overwrite: bool = False) -> "UploadResult":
        """Store one file in the project's workspace. Needs the files permission; the project need not be running.

        ``data`` is the bytes themselves or a path object, which is streamed from disk. A ``str`` is refused
        because it could mean either. An existing file is a ConflictError unless ``overwrite=True``. Without
        ``overwrite`` an upload whose answer is lost is not repeated: ServiceError says it may have been stored.
        """
        return _files.upload(self._client, self.id, remote_path, data, overwrite)

    def download(self, remote_path: str, to: "str | os.PathLike[str] | None" = None, *,
                 overwrite: bool = False) -> "bytes | Path":
        """One file from the project's workspace: its bytes, or, with ``to``, that local path once it is written.

        The local file is complete or untouched. An existing one is kept (FileExistsError) unless ``overwrite=True``.
        """
        return _files.download(self._client, self.id, remote_path, to, overwrite)

    def sql(self, connection: str, query: str, *, limit: int | None = None) -> "SqlResult":
        """Run one query on a data connection. Needs the sql permission; the project need not be running.

        Sent once and never repeated: with no answer, ServiceError says the query may have run.
        """
        return _data.sql(self._client, self.id, connection, query, limit)

    def connections(self) -> "list[Connection]":
        """The data connections this project may use: name and type."""
        return _data.connections(self._client, self.id)

    def create_connection(self, name: str, type: str, *, coordinates: dict[str, str], username: str | None = None,
                          credential: "str | dict | None" = None) -> "Connection":
        """Add a data connection, private to this project. Needs the ``connections:write`` permission; write-only.

        Meant for the application that sets a project up, not for an agent: give an agent only ``exec`` and ``sql``.
        Nothing comes back but the name and type, and the credential is never shown in a message, ``repr`` or log.
        ``coordinates`` is text to text (the port too: ``"5432"``); the keys depend on the type. ByteRun tries the
        connection before saving it, and a connection it cannot use is not saved (``InvalidRequestError`` with
        code ``CONNECTION_UNREACHABLE``).

        Sent once and never repeated. A name that exists anywhere in the workspace raises ``ConnectionExistsError``.
        If an answer is lost: the name in ``project.connections()`` means it was created; absent means unknown.
        There is no update or delete here: change or remove a connection in the workspace's settings.
        """
        return _data.create_connection(self._client, self.id, name, type, coordinates, username, credential)

    def schema(self, connection: str) -> "Schema":
        """The schemas, tables and columns of one database connection, to write SQL without guessing."""
        return _data.schema(self._client, self.id, connection)

    def stop(self) -> str:
        """Ask for the project to stop. Never waits and is never done for you. Needs the start/stop permission."""
        data = self._client._call("POST", f"/api/projects/{self.id}/stop", safe=True)
        state = data.get("status") if isinstance(data, dict) else None
        return _STATUS_NAMES.get(state, state) if isinstance(state, str) else "STOPPING"

    def exec(self, code: str, *, timeout: float = 60, auto_start: bool = True, start_timeout: float = 300,
             on_status: Callable[[str], None] | None = None, cancel_on_interrupt: bool = True,
             idempotency_key: str | None = None) -> ExecResult:
        """Run Python in the project's agent kernel. State persists between calls until the project stops.

        The call submits the run with an idempotency key made for this call, then waits for it, polling if it takes
        longer than the server holds one request. Because the key is the same on every retry, a lost connection, a
        rate limit or a 5xx is retried without ever running the code twice. ``timeout`` limits the run itself.

        Ctrl-C asks the server to cancel the run (best effort; ``cancel_on_interrupt=False`` turns that off) and then
        raises KeyboardInterrupt as usual, with a note saying whether the run may still be going.

        ExecutionOutcomeUnknownError now means the run is genuinely unknown: the backend reported it LOST, or no answer
        came back within the overall deadline. It carries the ``execution_id`` when there is one.

        ``idempotency_key`` (1 to 64 of ``A-Za-z0-9._-``, not starting with ``srv_``) replaces the key the SDK would
        make. Choose it first and save it, so ``cancel(idempotency_key=...)`` can stop the run from another thread,
        request or process from the first instant. Calling exec again with the same key and the same code and timeout
        returns the recorded result and runs nothing; different code or timeout is an InvalidRequestError. Keys belong
        to one project and one API key.
        """
        if idempotency_key is not None:
            _cancel.check_idempotency_key(idempotency_key)
        if not isinstance(code, str):
            raise TypeError("code must be a string")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0 or timeout != timeout or timeout == float("inf"):
            raise ValueError("timeout must be a positive number of seconds")
        if auto_start:
            self.start(timeout=start_timeout, on_status=on_status)
        key = idempotency_key or str(uuid.uuid4())  # one per logical call: every retry below repeats it
        run = _Run()
        try:
            return self._run(code, timeout, key, run, auto_start, start_timeout, on_status)
        except ExecutionOutcomeUnknownError as unknown:
            if unknown.idempotency_key is None:
                unknown.idempotency_key = key
            raise
        except KeyboardInterrupt as interrupt:
            self._interrupted(interrupt, key, run, cancel_on_interrupt)
            raise

    def exec_file(self, path: str | os.PathLike[str], *, timeout: float = 60, auto_start: bool = True,
                  start_timeout: float = 300, on_status: Callable[[str], None] | None = None,
                  cancel_on_interrupt: bool = True, idempotency_key: str | None = None) -> ExecResult:
        """Run one local ``.py`` file's text exactly as ``exec(text)`` would.

        Nothing else is uploaded: no imports, no neighbouring files, no directory, and the path is not sent.
        Whatever the file imports or opens must already exist in the project. The path is read as given, relative
        to the current directory, so never pass a path an AI model chose without checking it first.
        Local problems raise before any request is made and before the project is started.
        """
        if idempotency_key is not None:
            _cancel.check_idempotency_key(idempotency_key)
        code = _read_source(path)
        return self.exec(code, timeout=timeout, auto_start=auto_start, start_timeout=start_timeout, on_status=on_status,
                         cancel_on_interrupt=cancel_on_interrupt, idempotency_key=idempotency_key)

    def cancel(self, execution_id: str | None = None, *, idempotency_key: str | None = None,
               wait: float = 5) -> "CancelResult":
        """Ask ByteRun to interrupt one run, named by ``execution_id`` or by the ``idempotency_key`` it was submitted
        with (exactly one). Then wait up to ``wait`` seconds for it to end; ``wait=0`` asks once and does not wait.

        Cancel is a request: the kernel gets a KeyboardInterrupt and keeps its variables; nothing is undone, the kernel
        is never restarted, no project is started and no code is run. It is safe to repeat.

        Check ``matched`` first: False means no run of yours was found under that key (a run submitted with another
        API key, a mistyped key, or a run not submitted yet). ByteRun then leaves a marker, so a later ``exec`` with
        that key returns CANCELLED and runs nothing. To stop someone else's run, use its ``execution_id``.

        ``wait`` bounds the waiting for the run to end, not the cancel request itself: if that keeps failing it is
        tried three times (pausing up to 10 seconds between tries) before an error says it is not confirmed.

        ``finished`` False after the wait means the code has not stopped yet, for example because it catches
        KeyboardInterrupt. It then ends by its timeout, when ByteRun restarts the kernel (the run ends LOST and its
        variables are gone). ``stop()`` is the faster hard stop, and it also loses the kernel's state.

        Right after a cancel finishes, the next ``exec`` can get one ExecutionBusyError: wait
        ``retry_after_seconds`` and call it again. A thread waiting in ``exec`` for this run returns a CANCELLED
        result with the output produced so far.
        """
        return _cancel.cancel(self._client, self.id, execution_id, idempotency_key, wait)

    def _run(self, code: str, timeout: float, key: str, run: "_Run", auto_start: bool, start_timeout: float,
             on_status: Callable[[str], None] | None) -> ExecResult:
        rt = self._client._runtime
        deadline = rt.monotonic() + timeout + _DEADLINE_SLACK
        path = f"/api/projects/{self.id}/exec"
        body = {"code": code, "timeoutSeconds": timeout, "waitSeconds": _SUBMIT_WAIT}
        for attempt in (1, 2):
            response = self._request("POST", path, body, key, _SUBMIT_WAIT, run)
            if response.status_code in (200, 202):
                break
            error = _error_from(response, executing=True)
            if isinstance(error, ProjectNotRunningError) and auto_start and attempt == 1:
                if error.status == "WAITING_FOR_KERNEL":
                    rt.sleep(retry_after(response, 5.0))  # the project is up; its kernel is not yet. Same key: the claim was withdrawn.
                else:
                    self.start(timeout=start_timeout, on_status=on_status)
                continue
            # An earlier attempt's answer was lost, so the server may already hold this run: no "did not run" here.
            raise _unknown_after(error, run, key, "submit_unconfirmed") if run.answer_lost else error
        while response.status_code == 202:
            data = _json(response)
            run.execution_id = data.get("executionId") if isinstance(data, dict) and isinstance(data.get("executionId"), str) else None
            if run.execution_id is None:
                raise ExecutionOutcomeUnknownError("ByteRun answered 202 without an execution id", reason="bad_response",
                                                   status_code=202, request_id=_request_id_of(response))
            if rt.monotonic() >= deadline:
                raise ExecutionOutcomeUnknownError(
                    f"the run was still going when the SDK stopped waiting; execution_id={run.execution_id}",
                    reason="response_timeout", execution_id=run.execution_id, request_id=_request_id_of(response))
            pause = retry_after(response, 0.0)
            if pause:
                rt.sleep(pause)
            try:
                response = self._request("GET", f"{path}/{run.execution_id}?waitSeconds={_POLL_WAIT}", None, key, _POLL_WAIT, run)
                if response.status_code not in (200, 202):
                    raise _with_id(_error_from(response, executing=True), run)
            except ByteRunError as error:
                # The server accepted this run, so a failure to read its result never means "did not run".
                raise _unknown_after(error, run, key, "poll_failed")
        if response.status_code != 200:
            raise _error_from(response, executing=True)
        return _final(response, run)

    def _request(self, method: str, path: str, body: dict | None, key: str, wait: int, run: "_Run") -> httpx.Response:
        """One call with up to three tries. Safe to repeat: the submit carries the idempotency key and a poll is a read."""
        rt = self._client._runtime
        headers = {"Idempotency-Key": key} if method == "POST" else None
        for attempt in range(1, _SAFE_ATTEMPTS + 1):
            last = attempt == _SAFE_ATTEMPTS
            try:
                response = rt.interruptible(lambda: self._client._once(
                    method, path, json=body, headers=headers, timeout=wait + _HTTP_GRACE, executing=True))
            except ExecutionOutcomeUnknownError as error:
                raise _with_id(error, run)
            except ConnectionFailedError as failed:
                if last:
                    raise _unknown_after(failed, run, key, "submit_unconfirmed") if run.answer_lost else failed
                rt.sleep(1.0 * attempt + rt.jitter())
                continue
            except ResponseLost as lost:
                run.answer_lost = True
                if last:
                    raise ExecutionOutcomeUnknownError(
                        "no answer came back; the run may still be going" + (f" (execution_id={run.execution_id})" if run.execution_id else ""),
                        reason=lost.reason, execution_id=run.execution_id, idempotency_key=key,
                        request_id=lost.request_id) from None
                rt.sleep(1.0 * attempt + rt.jitter())
                continue
            if not last and _retryable(response):
                rt.sleep((retry_after(response, 1.0 * attempt) if "Retry-After" in response.headers else 1.0 * attempt) + rt.jitter())
                continue
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _interrupted(self, interrupt: KeyboardInterrupt, key: str, run: "_Run", cancel: bool) -> None:
        answer = self._cancel(key) if cancel else _CancelAnswer.FAILED
        who = f"execution {run.execution_id}" if run.execution_id else "the execution"
        if answer is _CancelAnswer.REQUESTED:
            note = f"ByteRun: {who} (idempotency key {key}): cancel requested; it stops at its next interrupt point."
        elif answer is _CancelAnswer.NO_RUN:
            note = (f"ByteRun: no run was found under idempotency key {key}, so nothing ran; the key is now spent "
                    "(an exec with it returns CANCELLED and runs nothing): use a new key to run the code.")
        elif cancel:
            note = f"ByteRun: {who} (idempotency key {key}): the cancel could not be confirmed; the run may still be going."
        else:
            note = f"ByteRun: {who} (idempotency key {key}): not cancelled; the run continues on the server."
        _log.warning(note)
        if hasattr(interrupt, "add_note"):
            interrupt.add_note(note)

    def _cancel(self, key: str) -> "_CancelAnswer":
        """One best-effort cancel by idempotency key, short timeout, one retry. A second Ctrl-C abandons it."""
        path = f"/api/projects/{self.id}/exec/cancel"
        for _ in (1, 2):
            try:
                response = self._client._once("POST", path, headers={"Idempotency-Key": key}, timeout=_CANCEL_TIMEOUT)
            except KeyboardInterrupt:
                return _CancelAnswer.FAILED
            except (ConnectionFailedError, ResponseLost):
                continue
            if response.status_code in (200, 202):
                body = _json(response)
                no_run = isinstance(body, dict) and body.get("matched") is False
                return _CancelAnswer.NO_RUN if no_run else _CancelAnswer.REQUESTED
            if response.status_code < 500 and response.status_code != 429:
                return _CancelAnswer.FAILED
        return _CancelAnswer.FAILED


class _CancelAnswer(enum.Enum):
    REQUESTED = "requested"
    NO_RUN = "no_run"  # nothing was found under the key; the server left a marker on it
    FAILED = "failed"


@dataclass
class _Run:
    execution_id: str | None = None
    answer_lost: bool = False  # an attempt may have reached the server although its answer never came back


def _unknown_after(error: ByteRunError, run: _Run, key: str, reason: str) -> ByteRunError:
    """The server has accepted this run, or may have. Turn an error that normally means "did not run" into "unknown".

    The original error stays as __cause__. An error that is already definite is returned as it is: an unknown outcome
    (given the id and key if it lacks them), an expired result (it ran), or a 404 for the run's own id.
    """
    if isinstance(error, ExecutionOutcomeUnknownError):
        if error.execution_id is None:
            error.execution_id = run.execution_id
        if error.idempotency_key is None:
            error.idempotency_key = key
        return error
    if isinstance(error, (ExecutionExpiredError, NotFoundError)):
        return error
    where = f"execution_id={run.execution_id}" if run.execution_id else f"idempotency key {key}"
    unknown = ExecutionOutcomeUnknownError(
        f"{error.message}; the run may have started and may still be going ({where})", reason=reason,
        execution_id=run.execution_id, idempotency_key=key, status_code=error.status_code, request_id=error.request_id)
    unknown.__cause__ = error
    return unknown


def _start_failed(state: str, failure: dict) -> ProjectStartFailedError:
    reason = failure.get("code") if isinstance(failure.get("code"), str) else None
    why = failure.get("message") if isinstance(failure.get("message"), str) else None
    retryable = failure.get("retryable") if isinstance(failure.get("retryable"), bool) else None
    message = f"the project ended in state {state} while starting"
    if why:
        message += f": {why}"
    if reason:
        message += f" ({reason})"
    return ProjectStartFailedError(message, crash_reason=reason, retryable=retryable)


def _retryable(response: httpx.Response) -> bool:
    """429, 502, 503 and 504 are tried again, except where the server says to stop or the state needs the caller's help."""
    if response.status_code not in (429, 502, 503, 504):
        return False
    body = _json(response)
    body = body if isinstance(body, dict) else {}
    code = str(body.get("error", "")).upper()
    if code == "EXECUTION_BUSY" or code == "KERNEL_NOT_READY" or body.get("dispatched") is False:
        return False  # busy is for the caller to decide; a kernel that was never sent the code is handled by exec()
    return True


def _with_id(error: ByteRunError, run: _Run) -> ByteRunError:
    if isinstance(error, ExecutionOutcomeUnknownError) and error.execution_id is None:
        error.execution_id = run.execution_id
    return error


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
        text = data.decode("utf-8-sig")  # a UTF-8 byte order mark is dropped
    except UnicodeDecodeError:
        raise InvalidSourceFileError("the file is not valid UTF-8") from None
    return _as_python_reads_it(text)


def _as_python_reads_it(source: str) -> str:
    """Line endings as `python file.py` sees them: Windows (\\r\\n) and old Mac (\\r) endings become \\n."""
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _final(response: httpx.Response, run: _Run) -> ExecResult:
    """A 200 for an execution: a result, or one of the two answers that are not (LOST, result gone)."""
    data = _json(response)
    if isinstance(data, dict) and data.get("status") == "LOST":
        raise ExecutionOutcomeUnknownError(
            str(data.get("message") or "the backend restarted during this run; the code may or may not have finished"),
            reason="lost", execution_id=run.execution_id or data.get("executionId"), status_code=200,
            request_id=_request_id_of(response))
    if isinstance(data, dict) and data.get("resultUnavailable") is True:
        raise ExecutionExpiredError(
            "the run finished but its result could not be stored", reason=str(data.get("reason") or "result_store_failed"),
            execution_id=run.execution_id or data.get("executionId"), final_status=data.get("status"), status_code=200,
            request_id=_request_id_of(response))
    return _result(response, run)


def _result(response: httpx.Response, run: _Run | None = None) -> ExecResult:
    data = _json(response)
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise ExecutionOutcomeUnknownError("ByteRun answered 200 with a body that is not a result", reason="bad_response",
                                           execution_id=run.execution_id if run else None, status_code=response.status_code,
                                           request_id=_request_id_of(response))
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


from byterun import _cancel, _data, _files, _identity  # noqa: E402  (they use the helpers above)
from byterun._cancel import CancelResult  # noqa: E402
from byterun._data import Column, Connection, Schema, SqlResult  # noqa: E402
from byterun._files import UploadResult  # noqa: E402
from byterun._identity import Allowance, Identity  # noqa: E402
