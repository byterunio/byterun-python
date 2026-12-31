"""Sandboxes: small machines in a project that you drive with shell commands, Python cells and files.

``client.sandbox.create(template=...)`` makes one; ``client.sandbox.get("sbx_...")`` attaches to one made elsewhere.
"""

from __future__ import annotations

import base64
import json as _json_module
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

import httpx

from byterun._api import ResponseLost
from byterun.errors import ConflictError, ExecutionOutcomeUnknownError, InvalidRequestError, ProtocolError, ServiceError

if TYPE_CHECKING:
    from byterun._client import ByteRun, Project
    from byterun._terminal import Terminal

__all__ = ["Sandbox", "SandboxEvent", "CommandResult", "CommandEvent", "Process", "ProcessOutput", "PythonResult",
           "PythonError", "FileInfo"]

_SANDBOX_ID = re.compile(r"sbx_[a-z2-7]{26}")
_GRACE = 30.0  # added to the server's own wait, so its answer arrives before the client gives up
_CREATE_WAIT = 60.0  # the server holds ?wait=true at most this long
_TRANSFER_TIME = 630.0  # the server gives a file transfer 10 min 30 s
_QUICK = 60.0
_STREAM_READ = 90.0  # the server sends a keepalive line after each quiet minute
_CHUNK = 64 * 1024
_DEFAULT_COMMAND_SECONDS = 60
_CONTEXT = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _text_and_bytes(data: Any, encoding: Any) -> tuple[str, bytes]:
    """Output is UTF-8 text when it is valid, else base64 (``encoding == "base64"``)."""
    if not isinstance(data, str):
        return "", b""
    if encoding == "base64":
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise ProtocolError("ByteRun answered with output that is not base64") from None
        return raw.decode("utf-8", errors="replace"), raw
    return data, data.encode("utf-8")


def _str(record: dict, name: str) -> str | None:
    value = record.get(name)
    return value if isinstance(value, str) else None


def _int(record: dict, name: str) -> int | None:
    value = record.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _record(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ProtocolError("ByteRun answered with something that is not a JSON object")
    return body


# -- results


@dataclass(frozen=True)
class CommandResult:
    """A foreground command's answer. ``stdout``/``stderr`` are text (bytes that are not UTF-8 are replaced);
    ``stdout_bytes``/``stderr_bytes`` are exactly what the command wrote, at most 1 MiB of each."""

    exit_code: int | None
    stdout: str
    stderr: str
    stdout_bytes: bytes = field(repr=False)
    stderr_bytes: bytes = field(repr=False)
    signal: str | None = None
    timed_out: bool = False
    duration_ms: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    left_running: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @classmethod
    def _of(cls, record: dict) -> "CommandResult":
        stdout, stdout_bytes = _text_and_bytes(record.get("stdout"), record.get("stdoutEncoding"))
        stderr, stderr_bytes = _text_and_bytes(record.get("stderr"), record.get("stderrEncoding"))
        truncated = record.get("truncated") if isinstance(record.get("truncated"), dict) else {}
        return cls(_int(record, "exitCode"), stdout, stderr, stdout_bytes, stderr_bytes, _str(record, "signal"),
                   record.get("timedOut") is True, _int(record, "durationMs") or 0, truncated.get("stdout") is True,
                   truncated.get("stderr") is True, record.get("leftRunning") is True)


@dataclass(frozen=True)
class CommandEvent:
    """One piece of a streamed command: ``type`` is ``stdout``, ``stderr`` or ``exit`` (always the last)."""

    type: str
    text: str = ""
    data: bytes = field(default=b"", repr=False)
    exit_code: int | None = None
    signal: str | None = None
    timed_out: bool = False


@dataclass(frozen=True)
class Process:
    """A background command. Its output is kept in the sandbox: read it with ``commands.output(pid)``."""

    pid: int
    cmd: str
    started_at: str | None
    running: bool
    exit_code: int | None = None

    @classmethod
    def _of(cls, record: dict) -> "Process":
        pid = _int(record, "pid")
        if pid is None or pid <= 0:
            raise ProtocolError("ByteRun answered with a process that has no pid")
        exit_record = record.get("exit") if isinstance(record.get("exit"), dict) else {}
        return cls(pid, _str(record, "cmd") or "", _str(record, "startedAt"), record.get("running") is True,
                   _int(exit_record, "exitCode"))


@dataclass(frozen=True)
class ProcessOutput:
    """A background process and the last 1 MiB of its output; ``dropped_bytes`` counts what came before."""

    process: Process
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    dropped_bytes: int = 0


@dataclass(frozen=True)
class PythonError:
    name: str
    value: str
    traceback: str


@dataclass(frozen=True)
class PythonResult:
    """A cell's answer. ``result`` is the repr of the last expression, if there was one. ``restarted`` means the
    context's worker was started afresh, so earlier variables are gone."""

    stdout: str
    stderr: str
    result: str | None
    error: PythonError | None
    timed_out: bool
    restarted: bool
    duration_ms: int
    truncated: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.error is None and not self.timed_out

    @classmethod
    def _of(cls, record: dict) -> "PythonResult":
        error = record.get("error") if isinstance(record.get("error"), dict) else None
        cut = record.get("truncated") if isinstance(record.get("truncated"), dict) else {}
        return cls(_str(record, "stdout") or "", _str(record, "stderr") or "", _str(record, "result"),
                   PythonError(_str(error, "name") or "", _str(error, "value") or "", _str(error, "traceback") or "")
                   if error is not None else None,
                   record.get("timedOut") is True, record.get("restarted") is True, _int(record, "durationMs") or 0,
                   tuple(sorted(name for name, value in cut.items() if value is True)))


@dataclass(frozen=True)
class FileInfo:
    """``type`` is ``file``, ``dir``, ``symlink`` or ``other``; ``mode`` is octal text, e.g. ``"0644"``."""

    name: str
    path: str
    type: str
    size: int
    mode: str | None = None
    modified_at: str | None = None
    symlink_target: str | None = None

    @classmethod
    def _of(cls, record: Any) -> "FileInfo":
        if not isinstance(record, dict):
            raise ProtocolError("ByteRun answered with a file entry that is not an object")
        name, path, kind = _str(record, "name"), _str(record, "path"), _str(record, "type")
        if not name or not path or not path.startswith("/") or kind not in ("file", "dir", "symlink", "other"):
            raise ProtocolError("ByteRun answered with a file entry it should not have")
        return cls(name, path, kind, _int(record, "size") or 0, _str(record, "mode"), _str(record, "modifiedAt"),
                   _str(record, "symlinkTarget"))


@dataclass(frozen=True)
class SandboxEvent:
    """One change in a sandbox's status log: from one status to another, by whom and why."""

    at: str | None
    from_status: str | None
    to_status: str | None
    reason: str | None
    actor: str | None


# -- the namespace


class Sandboxes:
    """``client.sandbox``: make, find and attach to sandboxes."""

    def __init__(self, client: "ByteRun") -> None:
        self._client = client

    def create(self, template: str, *, project: "str | Project | None" = None, size: str | None = None,
               timeout: int | None = None, idle_timeout: int | None = None, metadata: dict[str, str] | None = None,
               network: dict | None = None, secrets: dict | None = None, wait: bool = True) -> "Sandbox":
        """Makes a sandbox in ``project`` (a name, a Project, or the key's default project).

        ``size`` is ``small`` (2 GB), ``medium`` (4 GB) or ``large`` (8 GB). ``timeout`` is its whole life and
        ``idle_timeout`` how long it may sit unused before it is paused, both in seconds; ByteRun's defaults apply when
        you leave them out, and a value out of range is refused, never changed. ``network`` and ``secrets`` are sent as
        given: ByteRun refuses them until it offers them, so they are never dropped silently. With ``wait`` the call
        returns once the sandbox is RUNNING, or after a minute with it still CREATING.

        A lost answer is not retried, since a repeat could make a second sandbox: it raises ExecutionOutcomeUnknownError,
        and ``list()`` shows whether the sandbox was made.
        """
        if not isinstance(template, str) or not template.strip():
            raise ValueError("template must be a non-empty string")
        project_id = self._project_id(project)
        body: dict[str, Any] = {"template": template}
        for name, value in (("size", size), ("timeoutSeconds", timeout), ("idleTimeoutSeconds", idle_timeout),
                            ("metadata", metadata), ("network", network), ("secrets", secrets)):
            if value is not None:
                body[name] = value
        response = _ask(self._client, "POST", f"/api/projects/{project_id}/sandboxes", json=body,
                        params={"wait": "true"} if wait else None, timeout=_CREATE_WAIT + _GRACE, ok=(201,),
                        executing=True)
        return Sandbox(self._client, _record(response))

    def get(self, sandbox_id: str) -> "Sandbox":
        """Attaches to a sandbox by id; any caller allowed on its project may drive it."""
        _require_id(sandbox_id)
        return Sandbox(self._client, self._client._call("GET", f"/api/sandboxes/{sandbox_id}", safe=True))

    def list(self, project: "str | Project | None" = None, *, include_ended: bool = False) -> "list[Sandbox]":
        """The project's live sandboxes, or every sandbox it has had."""
        project_id = self._project_id(project)
        response = _ask(self._client, "GET", f"/api/projects/{project_id}/sandboxes",
                        params={"state": "all" if include_ended else "live"}, timeout=_QUICK)
        found = _record(response).get("sandboxes")
        if not isinstance(found, list):
            raise ProtocolError("ByteRun answered the sandbox list with something unexpected")
        return [Sandbox(self._client, record) for record in found]

    def _project_id(self, project: "str | Project | None") -> str:
        if project is None or isinstance(project, str):
            return self._client.project(project, create=False).id  # a mistyped name must not make a project
        return project.id


class Sandbox:
    """One sandbox. Its fields are as of the last answer; ``refresh()`` asks again."""

    def __init__(self, client: "ByteRun", record: Any) -> None:
        self._client = client
        self._apply(record)
        self.commands = Commands(self)
        self.python = PythonCells(self)
        self.files = Files(self)

    def __repr__(self) -> str:
        return f"Sandbox(id={self.id!r}, status={self.status!r}, template={self.template!r}, size={self.size!r})"

    def _apply(self, record: Any) -> None:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str) \
                or not _SANDBOX_ID.fullmatch(record["id"]) or not isinstance(record.get("status"), str):
            raise ProtocolError("ByteRun answered with a sandbox record it should not have")
        self.id: str = record["id"]
        self.status: str = record["status"]
        self.project_id = _str(record, "projectId")
        self.template = _str(record, "template")
        self.size = _str(record, "size")
        self.kind = _str(record, "kind")
        self.end_reason = _str(record, "endReason")
        self.status_detail = _str(record, "statusDetail")
        self.timeout = _int(record, "timeoutSeconds")
        self.idle_timeout = _int(record, "idleTimeoutSeconds")
        self.metadata = dict(record["metadata"]) if isinstance(record.get("metadata"), dict) else {}
        self.created_at = _str(record, "createdAt")
        self.started_at = _str(record, "startedAt")
        self.paused_at = _str(record, "pausedAt")
        self.ended_at = _str(record, "endedAt")
        self.expires_at = _str(record, "expiresAt")

    @property
    def _path(self) -> str:
        return f"/api/sandboxes/{self.id}"

    def pty(self, cols: int = 120, rows: int = 32) -> "Terminal":
        """Opens an interactive terminal: ``with sandbox.pty() as term: term.send("ls\\n"); print(term.recv())``.
        Needs ``pip install 'byterun[terminal]'``. An open terminal keeps the sandbox awake until its lifetime ends."""
        from byterun._terminal import open_terminal

        return open_terminal(self._client, self.id, cols, rows)

    def refresh(self) -> "Sandbox":
        self._apply(self._client._call("GET", self._path, safe=True))
        return self

    def events(self) -> "list[SandboxEvent]":
        """The status log, oldest first."""
        found = self._client._call("GET", self._path + "/events", safe=True).get("events")
        if not isinstance(found, list):
            raise ProtocolError("ByteRun answered the event log with something unexpected")
        return [SandboxEvent(_str(e, "at"), _str(e, "from"), _str(e, "to"), _str(e, "reason"), _str(e, "actor"))
                for e in found if isinstance(e, dict)]

    def pause(self) -> "Sandbox":
        """Pauses it; memory and files are kept. Pausing a paused sandbox is not an error."""
        self._apply(_record(_ask(self._client, "POST", self._path + "/pause", timeout=_CREATE_WAIT + _GRACE,
                                 safe=True)))  # AWS may pace pauses: a wait of seconds is ordinary
        return self

    def resume(self, *, wait: bool = True) -> "Sandbox":
        """Resumes it; with ``wait``, returns once it is RUNNING (or after a minute)."""
        response = _ask(self._client, "POST", self._path + "/resume", params={"wait": "true"} if wait else None,
                        timeout=_CREATE_WAIT + _GRACE, safe=True)
        self._apply(_record(response))
        return self

    def delete(self) -> "Sandbox":
        """Ends it for good; its files are gone. Deleting an ended sandbox is not an error."""
        self._apply(_record(_ask(self._client, "DELETE", self._path, timeout=_CREATE_WAIT + _GRACE, safe=True)))
        return self


class Commands:
    """``sandbox.commands``: shell commands, run as the sandbox's user with ``sh -c``."""

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    def run(self, cmd: str, *, cwd: str | None = None, env: dict[str, str] | None = None, timeout: int | None = None,
            stream: bool = False, background: bool = False) -> "CommandResult | CommandStream | Process":
        """Runs ``cmd`` and returns its CommandResult once it ends.

        ``stream=True`` starts it and returns a CommandStream of CommandEvents, as output arrives (the last is the exit).
        ``background=True`` starts it and returns its Process at once. ``timeout`` (seconds) ends the command; ByteRun's
        default applies when you leave it out. A lost answer raises ExecutionOutcomeUnknownError: it may have run.
        """
        if not isinstance(cmd, str) or not cmd:
            raise ValueError("cmd must be a non-empty string")
        if stream and background:
            raise ValueError("a background command cannot be streamed; read its output with output(pid)")
        body: dict[str, Any] = {"cmd": cmd, "background": background}
        for name, value in (("cwd", cwd), ("env", env), ("timeoutSeconds", timeout)):
            if value is not None:
                body[name] = value
        path = self._sandbox._path + "/commands"
        if stream:
            return CommandStream(self._sandbox._client, path, body)
        if background:
            return Process._of(_record(_ask(self._sandbox._client, "POST", path, json=body, timeout=_QUICK, ok=(201,),
                                            executing=True)))
        wait = (timeout if timeout is not None else _DEFAULT_COMMAND_SECONDS) + 15 + _GRACE  # the server's own wait
        return CommandResult._of(_record(_ask(self._sandbox._client, "POST", path, json=body, timeout=wait,
                                              executing=True)))

    def processes(self) -> "list[Process]":
        found = _record(_ask(self._sandbox._client, "GET", self._sandbox._path + "/processes", timeout=_QUICK,
                             safe=True)).get("processes")
        if not isinstance(found, list):
            raise ProtocolError("ByteRun answered the process list with something unexpected")
        return [Process._of(record) for record in found if isinstance(record, dict)]

    def output(self, pid: int) -> ProcessOutput:
        """A background process's state and the last 1 MiB of its output."""
        record = _record(_ask(self._sandbox._client, "GET", f"{self._sandbox._path}/processes/{_pid(pid)}",
                              timeout=_QUICK, safe=True))
        pieces = {"stdout": bytearray(), "stderr": bytearray()}
        for event in record.get("output") or []:
            if isinstance(event, dict) and event.get("stream") in pieces:
                pieces[event["stream"]] += _text_and_bytes(event.get("data"), event.get("encoding"))[1]
        return ProcessOutput(Process._of(record), bytes(pieces["stdout"]), bytes(pieces["stderr"]),
                             _int(record, "droppedBytes") or 0)

    def kill(self, pid: int) -> None:
        """Ends a background process and everything it started. Not repeated after a lost answer: a second kill of a
        process the first one ended would read as a failure; ``output(pid)`` shows whether it still runs."""
        _ask(self._sandbox._client, "POST", f"{self._sandbox._path}/processes/{_pid(pid)}/kill", json={},
             timeout=_QUICK, ok=(200, 202))


class PythonCells:
    """``sandbox.python``: Python cells whose variables live on between calls, per ``context``."""

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    def run(self, code: str, *, context: str = "default", timeout: int = 60) -> PythonResult:
        """Runs ``code`` in ``context`` (letters, digits, ``_`` and ``-``; up to 64). One cell at a time per context:
        a call while another runs there is a ConflictError with ``code="CONTEXT_BUSY"``."""
        if not isinstance(code, str):
            raise ValueError("code must be a string")
        record = _record(_ask(self._sandbox._client, "POST", self._sandbox._path + "/python",
                              json={"code": code, "context": context, "timeoutSeconds": timeout},
                              timeout=timeout + 15 + _GRACE, executing=True))
        return PythonResult._of(record)

    def delete_context(self, context: str) -> None:
        """Ends a context's worker; its variables are gone. Waits for a running cell to end."""
        if not isinstance(context, str) or not _CONTEXT.fullmatch(context):
            raise ValueError("a context name is 1 to 64 letters, digits, _ or -")
        _ask(self._sandbox._client, "DELETE", f"{self._sandbox._path}/python/contexts/{context}",
             timeout=870 + _GRACE, ok=(200, 204), safe=True)


class Files:
    """``sandbox.files``: files in the sandbox, by absolute path. A path that is not UTF-8 may be given as bytes."""

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    @property
    def _path(self) -> str:
        return self._sandbox._path + "/files"

    @property
    def _client(self) -> "ByteRun":
        return self._sandbox._client

    def read(self, path: "str | bytes") -> bytes:
        """The whole file, in memory. For a large file use ``download``."""
        with self._open(path) as (response, size):
            data = response.read()
        if len(data) != size:
            raise ServiceError("the file did not arrive whole; nothing was kept")
        return data

    def write(self, path: "str | bytes", data: "bytes | bytearray | memoryview | os.PathLike[str]") -> FileInfo:
        """Writes ``data`` to ``path``, replacing a file there. Up to 100 MiB. ``data`` is bytes, or a ``pathlib.Path`` of a
        local file to send; text is refused, so a string is never mistaken for a local file name."""
        if isinstance(data, (bytes, bytearray, memoryview)):
            content = bytes(data)
            return self._put(path, content, len(content))
        if isinstance(data, str) or not isinstance(data, os.PathLike):
            raise TypeError("data must be bytes (encode text first), or a pathlib.Path of a local file to send")
        local = Path(data)
        with local.open("rb") as source:
            return self._put(path, source, local.stat().st_size)

    def _put(self, path: "str | bytes", content: Any, length: int) -> FileInfo:
        response = _ask(self._client, "PUT", self._path, params=_path_param(path), content=content,
                        headers={"Content-Type": "application/octet-stream", "Content-Length": str(length)},
                        timeout=_TRANSFER_TIME + _GRACE)
        return FileInfo._of(_record(response).get("info"))

    def delete(self, path: "str | bytes", *, recursive: bool = False) -> None:
        params = {**_path_param(path), **({"recursive": "true"} if recursive else {})}
        _ask(self._client, "DELETE", self._path, params=params, timeout=_TRANSFER_TIME + _GRACE, ok=(200, 204))

    def list(self, path: "str | bytes") -> "list[FileInfo]":
        """A folder's entries (up to 10,000; ``list`` raises if ByteRun says it cut the list)."""
        record = _record(_ask(self._client, "GET", self._path + "/list", params=_path_param(path), timeout=_QUICK,
                              safe=True))
        entries = record.get("entries")
        if not isinstance(entries, list):
            raise ProtocolError("ByteRun answered the folder listing with something unexpected")
        if record.get("truncated") is True:
            raise InvalidRequestError("the folder has more than 10,000 entries; list a smaller folder",
                                      code="LIST_TRUNCATED")
        return [FileInfo._of(entry) for entry in entries]

    def stat(self, path: "str | bytes") -> FileInfo:
        record = _record(_ask(self._client, "GET", self._path + "/stat", params=_path_param(path), timeout=_QUICK,
                              safe=True))
        return FileInfo._of(record.get("info"))

    def move(self, source: str, destination: str, *, overwrite: bool = False) -> FileInfo:
        record = _record(_ask(self._client, "POST", self._path + "/move",
                              json={"from": source, "to": destination, "overwrite": overwrite}, timeout=_QUICK))
        return FileInfo._of(record.get("info"))

    def download(self, path: str, to: "str | os.PathLike[str]", *, overwrite: bool = False) -> Path:
        """Copies a file, or a folder and everything in it, from the sandbox to ``to`` on this machine.

        Every name the sandbox answers with is checked before anything is written, so a file in the sandbox can
        never land outside ``to`` (the sandbox's user controls those names). Symlinks and special files are not
        copied. An existing local file is a ConflictError unless ``overwrite``. Each file is written whole or not at
        all.
        """
        target = Path(to)
        info = self.stat(path)
        if info.type == "file":
            target.parent.mkdir(parents=True, exist_ok=True)
            self._fetch(info.path, target, overwrite)
        elif info.type == "dir":
            target.mkdir(parents=True, exist_ok=True)
            self._fetch_folder(info.path, target.resolve(), overwrite)
        else:
            raise InvalidRequestError(f"{path} is a {info.type}, not a file or folder", code="NOT_A_FILE")
        return target

    def _fetch_folder(self, folder: str, local: Path, overwrite: bool) -> None:
        for entry in self.list(folder):
            target = _inside(local, _safe_name(entry, folder))
            if entry.type == "dir":
                target.mkdir(exist_ok=True)
                self._fetch_folder(entry.path, target, overwrite)
            elif entry.type == "file":
                self._fetch(entry.path, target, overwrite)

    def _fetch(self, path: str, local: Path, overwrite: bool) -> None:
        if local.exists() and not overwrite:
            raise ConflictError(f"{local} exists; pass overwrite=True to replace it", code="FILE_EXISTS")
        with self._open(path) as (response, size):
            handle, partial = tempfile.mkstemp(dir=local.parent, prefix=".byterun-", suffix=".part")
            try:
                written = 0
                with os.fdopen(handle, "wb") as out:
                    for chunk in response.iter_bytes(_CHUNK):
                        written += len(chunk)
                        if written > size:
                            raise ServiceError("the file is longer than ByteRun said; nothing was kept")
                        out.write(chunk)
                if written != size:
                    raise ServiceError("the file did not arrive whole; nothing was kept")
                os.replace(partial, local)
            except BaseException:
                Path(partial).unlink(missing_ok=True)
                raise

    def _open(self, path: "str | bytes"):
        return _download(self._client, self._path, _path_param(path))


# -- helpers


class _download:
    """A file read from the sandbox: the open response and the size ByteRun declared before sending a byte."""

    def __init__(self, client: "ByteRun", path: str, params: dict) -> None:
        self._stream = client._stream("GET", path, params=params, timeout=_TRANSFER_TIME + _GRACE)

    def __enter__(self) -> "tuple[httpx.Response, int]":
        try:
            response = self._stream.__enter__()
        except ResponseLost as lost:
            raise ServiceError(f"no answer from ByteRun ({lost.reason})", request_id=lost.request_id) from None
        if response.status_code != 200:
            from byterun._client import _error_from
            try:
                response.read()
            except httpx.HTTPError:
                self.__exit__(None, None, None)
                raise ServiceError("no answer from ByteRun (connection_lost)") from None
            self.__exit__(None, None, None)
            raise _error_from(response)
        declared = response.headers.get("X-File-Size") or response.headers.get("Content-Length")
        if declared is None or not declared.isdigit():
            self._stream.__exit__(None, None, None)
            raise ProtocolError("ByteRun sent a file without its size")
        return response, int(declared)

    def __exit__(self, *exc: object) -> None:
        try:
            self._stream.__exit__(*exc)
        except ResponseLost as lost:
            raise ServiceError(f"the file transfer broke off ({lost.reason}); nothing was kept",
                               request_id=lost.request_id) from None


def _ask(client: "ByteRun", method: str, path: str, *, json: dict | None = None, params: dict | None = None,
         content: Any = None, headers: dict[str, str] | None = None, timeout: float, ok: tuple[int, ...] = (200,),
         safe: bool = False, executing: bool = False) -> httpx.Response:
    """One call. ``safe`` repeats it once after a lost answer or a 502/503/504; ``executing`` means a lost answer
    leaves unknown whether the work ran."""
    from byterun._client import _error_from

    for attempt in (1, 2) if safe else (1,):
        try:
            response = client._once(method, path, json=json, params=params, content=content, headers=headers,
                                    timeout=timeout, executing=executing)  # executing: another request's answer is refused
        except ResponseLost as lost:
            if safe and attempt == 1:
                continue
            if executing:
                raise ExecutionOutcomeUnknownError(f"no answer from ByteRun ({lost.reason}); it may or may not have happened",
                                                   reason=lost.reason, request_id=lost.request_id) from None
            raise ServiceError(f"no answer from ByteRun ({lost.reason})", request_id=lost.request_id) from None
        if safe and attempt == 1 and response.status_code in (502, 503, 504):
            continue
        if response.status_code not in ok:
            raise _error_from(response, executing=executing)
        return response
    raise AssertionError("unreachable")  # pragma: no cover


class CommandStream:
    """A streamed command, already started: iterate for its CommandEvents as output arrives (the exit is last).
    Keepalives are skipped. An error line, or a stream that ends before the exit, raises ExecutionOutcomeUnknownError
    (the command may still be running). Close it, or use ``with``, to stop following it early."""

    def __init__(self, client: "ByteRun", path: str, body: dict) -> None:
        from byterun._client import _REQUEST_ID_KEY, _error_from

        self._context = client._stream("POST", path, params={"stream": "true"}, json=body, timeout=_STREAM_READ)
        try:
            self._response = self._context.__enter__()
        except ResponseLost as lost:
            raise _broke_off(lost) from None
        try:
            echoed = self._response.headers.get("X-Request-Id")
            if echoed is not None and echoed != self._response.extensions.get(_REQUEST_ID_KEY):
                raise ExecutionOutcomeUnknownError("the answer was for a different request; the command may or may "
                                                   "not have run", reason="bad_response")
            if self._response.status_code != 200:
                try:
                    self._response.read()
                except httpx.HTTPError:
                    raise _broke_off(ResponseLost("connection_lost")) from None
                raise _error_from(self._response, executing=True)
        except BaseException:
            self.close()
            raise
        self._done = False

    def __enter__(self) -> "CommandStream":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[CommandEvent]:
        try:
            for line in self._response.iter_lines():
                event = _event_of(line) if line.strip() else None
                if event is None:
                    continue
                yield event
                if event.type == "exit":
                    return
        except ResponseLost as lost:
            raise _broke_off(lost) from None
        except httpx.TimeoutException:  # read in the caller's frame, so the HTTP layer's own mapping is not around it
            raise _broke_off(ResponseLost("response_timeout")) from None
        except httpx.HTTPError:
            raise _broke_off(ResponseLost("connection_lost")) from None
        finally:
            self.close()
        raise ExecutionOutcomeUnknownError("the stream ended before the command did; it may still be running",
                                           reason="stream_ended")

    def close(self) -> None:
        context, self._context = self._context, None
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except ResponseLost:
                pass  # already broken off: nothing left to release


def _broke_off(lost: ResponseLost) -> ExecutionOutcomeUnknownError:
    return ExecutionOutcomeUnknownError(f"the stream broke off ({lost.reason}); the command may still be running",
                                        reason=lost.reason, request_id=getattr(lost, "request_id", None))


def _event_of(line: str) -> CommandEvent | None:
    try:
        record = _json_module.loads(line)
    except ValueError:
        raise ProtocolError("ByteRun streamed a line that is not JSON") from None
    if not isinstance(record, dict):
        raise ProtocolError("ByteRun streamed a line that is not a JSON object")
    kind = record.get("type")
    if kind == "keepalive":
        return None
    if kind == "error":
        raise ExecutionOutcomeUnknownError(
            f"{_str(record, 'message') or 'the command broke off'}; it may still be running",
            reason=_str(record, "error") or "stream_error")
    if kind in ("stdout", "stderr"):
        text, data = _text_and_bytes(record.get("data"), record.get("encoding"))
        return CommandEvent(kind, text, data)
    if kind == "exit":
        return CommandEvent("exit", exit_code=_int(record, "exitCode"), signal=_str(record, "signal"),
                            timed_out=record.get("timedOut") is True)
    return None  # a kind newer than this SDK: skipped, so the command is still followed to its exit


def _path_param(path: "str | bytes") -> dict[str, str]:
    if isinstance(path, bytes):
        return {"pathBase64": base64.b64encode(path).decode("ascii")}
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("path must be absolute, e.g. /home/user/data.csv")
    return {"path": path}


def _safe_name(entry: FileInfo, folder: str) -> str:
    """A listed entry's name, once it is certain to stay inside the folder being copied."""
    name = entry.name
    if name in (".", "..") or "/" in name or "\x00" in name or (os.name == "nt" and not _fits_windows(name)):
        raise ProtocolError(f"the sandbox listed a name that is not safe to write here: {name!r}")
    if entry.path != folder.rstrip("/") + "/" + name:
        raise ProtocolError(f"the sandbox listed {entry.path!r} as inside {folder!r}")
    return name


_WINDOWS_DEVICES = re.compile(r"(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$)(\..*)?", re.IGNORECASE)
_WINDOWS_FORBIDDEN = set('<>:"|?*\\') | {chr(code) for code in range(32)}


def _fits_windows(name: str) -> bool:
    """Windows drops trailing dots and spaces (".. " is the parent), opens devices for CON, NUL, COM1..., and gives
    meaning to : \\ and the rest: such a name could land elsewhere than it says."""
    return not (name.endswith((".", " ")) or _WINDOWS_DEVICES.fullmatch(name) or set(name) & _WINDOWS_FORBIDDEN)


def _inside(local: Path, name: str) -> Path:
    """``local / name``, once it is certain to resolve inside ``local``: whatever the platform does with the name."""
    target = local / name
    if target.resolve().parent != local.resolve():
        raise ProtocolError(f"the sandbox listed a name that would land outside the folder: {name!r}")
    return target


def _require_id(sandbox_id: str) -> None:
    if not isinstance(sandbox_id, str) or not _SANDBOX_ID.fullmatch(sandbox_id):
        raise ValueError("a sandbox id looks like sbx_ followed by 26 letters and digits")


def _pid(pid: int) -> int:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise ValueError("pid must be a positive whole number")
    return pid
