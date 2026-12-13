"""One file per call between this machine and a project's workspace, through ``/files/blob``.

Neither direction needs the project to be running. Uploads are streamed from disk; a download written to
a path goes to a temporary file first, so the target is either complete or untouched.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import httpx

from byterun._api import ResponseLost, retry_after
from byterun._client import _SAFE_ATTEMPTS, _error_from, _json
from byterun.errors import (
    ByteRunError,
    ConflictError,
    ConnectionFailedError,
    InvalidRequestError,
    PermissionDeniedError,
    PlanLimitExceededError,
    ProtocolError,
    ServiceError,
)

_CHUNK = 1 << 20
_TRANSFER_TIMEOUT = 120.0  # per read or write; a large file takes many of them, and the server may think after the last byte
_NOT_STORED = (429, 503)  # refused before anything was written


@dataclass(frozen=True)
class UploadResult:
    path: str
    size_bytes: int
    sha256: str  # of the bytes the server stored
    created: bool  # False: it replaced a file


def upload(client, project_id: str, remote_path: str, data, overwrite: bool) -> UploadResult:
    params = {"path": _workspace_path(remote_path), "overwrite": "true" if overwrite else "false"}
    body = _source(data)
    rt = client._runtime
    for attempt in range(1, _SAFE_ATTEMPTS + 1):
        last = attempt == _SAFE_ATTEMPTS
        size, content, close = body()
        try:
            response = client._once("PUT", _url(project_id), params=params, content=content, timeout=_TRANSFER_TIMEOUT,
                                    headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)})
        except ConnectionFailedError:
            if last:
                raise
            rt.sleep(1.0 * attempt)
            continue
        except ResponseLost as lost:
            if overwrite and not last:
                rt.sleep(1.0 * attempt)
                continue
            raise _unanswered(lost.reason, overwrite, request_id=lost.request_id) from None
        finally:
            close()
        status = response.status_code
        if status in (200, 201):
            return _stored(response, status == 201)
        if not last and (status in _NOT_STORED or (overwrite and status in (502, 504))):
            rt.sleep(retry_after(response, 1.0 * attempt))
            continue
        if status in (502, 504):
            raise _unanswered(f"HTTP {status}", overwrite, status_code=status, request_id=_error_from(response).request_id)
        raise _file_error(response)
    raise AssertionError("unreachable")  # pragma: no cover


def download(client, project_id: str, remote_path: str, to, overwrite: bool):
    params = {"path": _workspace_path(remote_path)}
    target = None if to is None else _target(to, overwrite)
    rt = client._runtime
    for attempt in range(1, _SAFE_ATTEMPTS + 1):
        last = attempt == _SAFE_ATTEMPTS
        try:
            with client._stream("GET", _url(project_id), params=params, timeout=_TRANSFER_TIMEOUT) as response:
                if response.status_code == 200:
                    return _read(response) if target is None else _save(response, target, overwrite)
                response.read()
        except ConnectionFailedError:
            if last:
                raise
            rt.sleep(1.0 * attempt)
            continue
        except ResponseLost as lost:
            if last:
                raise ServiceError(f"the download did not complete ({lost.reason})", request_id=lost.request_id) from None
            rt.sleep(1.0 * attempt)
            continue
        if not last and response.status_code in (429, 502, 503, 504):
            rt.sleep(retry_after(response, 1.0 * attempt))
            continue
        raise _file_error(response)
    raise AssertionError("unreachable")  # pragma: no cover


def _url(project_id: str) -> str:
    return f"/api/projects/{project_id}/files/blob"


def _workspace_path(path: str) -> str:
    """The path as the server takes it: relative to the workspace, ``/`` between names. A Windows-style ``\\`` is
    read as ``/`` (``data\\in.csv`` is ``data/in.csv``). The server checks again; this only fails faster and clearer."""
    if not isinstance(path, str):
        raise TypeError("remote_path must be a string")
    parts = path.replace("\\", "/").split("/")
    if not path.strip() or any(part in ("", ".", "..") for part in parts):
        raise InvalidRequestError("remote_path must be a file path relative to the project's workspace, without '.' or '..'",
                                  code="INVALID_PATH")
    return "/".join(parts)


def _source(data) -> Callable[[], tuple]:
    """A factory of (size, content, close), called once per attempt so a retry sends the file from the start."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        fixed = bytes(data)
        return lambda: (len(fixed), fixed, lambda: None)
    if not isinstance(data, os.PathLike):
        raise TypeError("data must be bytes or a path object such as pathlib.Path; a str could mean either, so it is refused")
    file = Path(data)
    if file.is_dir():
        raise IsADirectoryError(f"{file} is a directory; upload() sends one file")

    def open_file():
        handle = file.open("rb")
        size = os.fstat(handle.fileno()).st_size
        return size, _chunks(handle, size), handle.close

    open_file()[2]()  # a missing or unreadable file fails here, before any request
    return open_file


def _chunks(handle, size: int) -> Iterator[bytes]:
    """Exactly ``size`` bytes. A file that grew or shrank is an error before the last byte goes, so it is never stored cut."""
    changed = InvalidRequestError("the file changed while it was being uploaded", code="FILE_CHANGED")
    remaining = size
    while remaining:
        chunk = handle.read(min(_CHUNK, remaining))
        if not chunk:
            raise changed
        remaining -= len(chunk)
        if not remaining and handle.read(1):
            raise changed
        yield chunk


def _stored(response: httpx.Response, created: bool) -> UploadResult:
    data = _json(response)
    if not isinstance(data, dict) or not isinstance(data.get("path"), str) or not isinstance(data.get("sizeBytes"), int):
        raise ProtocolError("ByteRun answered the upload with something unexpected", status_code=response.status_code)
    return UploadResult(data["path"], data["sizeBytes"], str(data.get("sha256") or ""), created)


def _unanswered(why: str, overwrite: bool, **kw) -> ServiceError:
    hint = "" if overwrite else "; download it to check, or upload again with overwrite=True"
    return ServiceError(f"no answer to the upload ({why}); the file may or may not have been stored{hint}", **kw)


def _file_error(response: httpx.Response) -> ByteRunError:
    """The general mapping, plus what a status means on the file route."""
    error = _error_from(response)
    common = {"status_code": error.status_code, "request_id": error.request_id}
    if response.status_code == 409:
        return ConflictError(error.message, **common)
    if response.status_code == 413 and error.code == "STORAGE_LIMIT_REACHED":
        return PlanLimitExceededError(error.message, reason="storage_quota", **common)
    if isinstance(error, PermissionDeniedError) and error.missing_scope == "files":
        error.message = (f"{error.message}: this key has no 'files' permission. Run 'byterun login --force', "
                         "or create a key with it in Settings, API keys")
        error.args = (error.message,)
    return error


def _read(response: httpx.Response) -> bytes:
    data = b"".join(response.iter_bytes(_CHUNK))
    _check_length(response, len(data))
    return data


def _check_length(response: httpx.Response, received: int) -> None:
    declared = response.headers.get("Content-Length")
    if declared is not None and declared != str(received):
        raise ResponseLost("incomplete_body")


def _target(to, overwrite: bool) -> Path:
    if not isinstance(to, (str, os.PathLike)):
        raise TypeError("to must be a string or a path")
    target = Path(to)
    if target.is_dir():
        raise IsADirectoryError(f"{target} is a directory; give the file's path")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"the folder {target.parent} does not exist")
    if target.exists() and not overwrite:
        raise FileExistsError(f"{target} already exists; pass overwrite=True to replace it")
    return target


def _save(response: httpx.Response, target: Path, overwrite: bool) -> Path:
    temporary = target.parent / f".byterun-{uuid.uuid4().hex}.part"
    try:
        received = 0
        with temporary.open("xb") as handle:
            for chunk in response.iter_bytes(_CHUNK):
                handle.write(chunk)
                received += len(chunk)
        _check_length(response, received)
        if target.exists() and not overwrite:  # it appeared while we were downloading
            raise FileExistsError(f"{target} already exists; pass overwrite=True to replace it")
        _replace(temporary, target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def _replace(temporary: Path, target: Path) -> None:
    """Put the downloaded file in place. On Windows a target another program has open, or a read-only one, cannot
    be replaced: say so about the user's file, not about our temporary one."""
    try:
        os.replace(temporary, target)
    except PermissionError as error:
        raise PermissionError(error.errno, f"{target} cannot be replaced; close any program that has it open "
                                           "or clear its read-only flag, then try again") from None
