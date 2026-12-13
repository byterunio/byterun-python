"""upload() and download(): one file per call, streamed, never a silently overwritten or half-written file."""

import hashlib
import os

import httpx
import pytest

from byterun import ByteRun, UploadResult
from byterun.errors import (
    ConflictError, ConnectionFailedError, InvalidRequestError, NotFoundError, PermissionDeniedError,
    PlanLimitExceededError, RateLimitedError, ServiceError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
RESOLVE = "POST /api/agent/projects/resolve"
PUT = f"PUT /api/projects/{PID}/files/blob"
GET = f"GET /api/projects/{PID}/files/blob"
RESOLVED = {"id": PID, "name": "Analysis", "slug": "analysis", "status": "STOPPED", "created": False}
DATA = b"a,b\n1,2\n"
STORED = {"path": "data/in.csv", "name": "in.csv", "sizeBytes": len(DATA), "sha256": hashlib.sha256(DATA).hexdigest()}
BUSY = {"error": "request_error", "message": "The server is busy with other file transfers; try again shortly"}


@pytest.fixture
def project(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


def file_response(data=DATA, status=200):
    return lambda request: httpx.Response(status, content=data, headers={"Content-Type": "application/octet-stream"})


# -- upload


def test_bytes_are_sent_as_the_body_with_their_length_and_nothing_is_started(project, harness):
    harness.api.routes[PUT] = json_response(201, STORED)
    result = project.upload("data/in.csv", DATA)
    assert result == UploadResult("data/in.csv", len(DATA), STORED["sha256"], True)
    request = harness.api.sent[-1]
    assert request.content == DATA and request.headers["content-length"] == str(len(DATA))
    assert request.headers["content-type"] == "application/octet-stream"
    assert dict(request.url.params) == {"path": "data/in.csv", "overwrite": "false"}
    assert request.headers["x-request-id"]
    assert harness.api.paths() == [RESOLVE, PUT]


def test_a_local_path_is_streamed_with_its_length(project, harness, tmp_path):
    source = tmp_path / "big.csv"
    source.write_bytes(b"x" * (3 * 1024 * 1024 + 7))
    harness.api.routes[PUT] = json_response(200, STORED)
    result = project.upload("big.csv", source, overwrite=True)
    request = harness.api.sent[-1]
    assert request.content == source.read_bytes() and request.headers["content-length"] == str(source.stat().st_size)
    assert request.url.params["overwrite"] == "true" and result.created is False


def test_an_empty_file_is_allowed(project, harness, tmp_path):
    source = tmp_path / "empty.txt"
    source.write_bytes(b"")
    harness.api.routes[PUT] = json_response(201, STORED)
    project.upload("empty.txt", source)
    project.upload("empty.txt", b"")
    assert [r.headers["content-length"] for r in harness.api.sent[-2:]] == ["0", "0"]


@pytest.mark.parametrize("data", ["data.csv", None, 5, ["a"]])
def test_text_and_other_types_are_refused_as_data(project, harness, data):
    with pytest.raises(TypeError):
        project.upload("in.csv", data)
    assert harness.api.paths() == [RESOLVE]


def test_a_missing_file_or_a_directory_fails_before_any_request(project, harness, tmp_path):
    with pytest.raises(FileNotFoundError):
        project.upload("in.csv", tmp_path / "nope.csv")
    with pytest.raises(IsADirectoryError):
        project.upload("in.csv", tmp_path)
    assert harness.api.paths() == [RESOLVE]


@pytest.mark.parametrize("bad", ["", "  ", "/etc/passwd", "../x.csv", "a/../../x.csv", "a/./x.csv", "a\\..\\x.csv", "a//x.csv", "a/"])
def test_a_path_outside_the_workspace_is_refused_locally(project, harness, bad):
    with pytest.raises(InvalidRequestError):
        project.upload(bad, DATA)
    with pytest.raises(InvalidRequestError):
        project.download(bad)
    assert harness.api.paths() == [RESOLVE]


def test_a_windows_style_remote_path_is_sent_with_forward_slashes(project, harness):
    harness.api.routes[PUT] = json_response(201, STORED)
    harness.api.routes[GET] = file_response()
    project.upload("data\\in.csv", DATA)
    project.download("data\\out.txt")
    assert [r.url.params["path"] for r in harness.api.sent[1:]] == ["data/in.csv", "data/out.txt"]


@pytest.mark.parametrize("status, body, error, check", [
    (409, {"error": "conflict", "message": "A file already exists at in.csv"}, ConflictError, lambda e: e.code == "CONFLICT"),
    (413, {"error": "STORAGE_LIMIT_REACHED", "message": "Storage limit reached"}, PlanLimitExceededError,
     lambda e: e.reason == "storage_quota"),
    (413, {"error": "request_error", "message": "An upload can be at most 5 bytes"}, InvalidRequestError, lambda e: True),
    (415, {"error": "request_error", "message": "Not an accepted file type"}, InvalidRequestError, lambda e: True),
    (404, {"error": "not_found", "message": "Project not found"}, NotFoundError, lambda e: True),
    (500, {"error": "internal_error", "message": "boom"}, ServiceError, lambda e: True),
])
def test_a_refused_upload_has_its_own_error_and_is_not_retried(project, harness, status, body, error, check):
    harness.api.routes[PUT] = json_response(status, body)
    with pytest.raises(error) as raised:
        project.upload("in.csv", DATA)
    assert check(raised.value) and harness.api.count(PUT) == 1
    assert raised.value.request_id == harness.api.ids_for(PUT)[0]


def test_a_key_without_the_files_scope_is_told_how_to_get_it(project, harness):
    harness.api.routes[PUT] = json_response(403, {"error": "FORBIDDEN", "message": "API key lacks the required scope",
                                                  "missing_scope": "files"})
    with pytest.raises(PermissionDeniedError) as raised:
        project.upload("in.csv", DATA)
    assert raised.value.missing_scope == "files" and "byterun login --force" in str(raised.value)


@pytest.mark.parametrize("first", [
    json_response(503, BUSY, headers={"Retry-After": "5"}),
    json_response(429, {"error": "RATE_LIMITED", "message": "slow down"}, headers={"Retry-After": "5"}),
    httpx.ConnectError("refused"),
])
def test_an_upload_that_was_certainly_not_stored_is_retried(project, harness, tmp_path, first):
    source = tmp_path / "in.csv"
    source.write_bytes(DATA)
    harness.api.routes[PUT] = [first, json_response(201, STORED)]
    assert project.upload("in.csv", source).created
    assert harness.api.count(PUT) == 2 and harness.api.sent[-1].content == DATA


def test_retries_end(project, harness):
    harness.api.routes[PUT] = json_response(429, {"error": "RATE_LIMITED", "message": "slow down"})
    with pytest.raises(RateLimitedError):
        project.upload("in.csv", DATA)
    assert harness.api.count(PUT) == 3
    harness.api.routes[PUT] = httpx.ConnectError("refused")
    with pytest.raises(ConnectionFailedError):
        project.upload("in.csv", DATA)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), json_response(504, {}), json_response(502, {})])
def test_an_unanswered_create_is_not_repeated_because_the_file_may_be_there(project, harness, failure):
    harness.api.routes[PUT] = failure
    with pytest.raises(ServiceError) as raised:
        project.upload("in.csv", DATA)
    assert harness.api.count(PUT) == 1 and "may or may not have been stored" in str(raised.value)


def test_an_unanswered_overwrite_is_safe_to_repeat(project, harness):
    harness.api.routes[PUT] = [httpx.ReadTimeout("slow"), json_response(200, STORED)]
    project.upload("in.csv", DATA, overwrite=True)
    assert harness.api.count(PUT) == 2


@pytest.mark.parametrize("change", [lambda f: f.write_bytes(b"a"), lambda f: f.write_bytes(DATA * 3)])
def test_a_file_that_changes_size_while_being_sent_is_not_stored_cut_short(project, harness, tmp_path, monkeypatch, change):
    source = tmp_path / "in.csv"
    source.write_bytes(DATA)
    harness.api.routes[PUT] = json_response(201, STORED)
    real, calls = os.fstat, []

    def changed_after_measuring(fd):
        seen = real(fd)
        calls.append(fd)
        if len(calls) == 2:  # the first is the check before any request
            change(source)
        return seen

    monkeypatch.setattr("byterun._files.os.fstat", changed_after_measuring)
    with pytest.raises(InvalidRequestError) as raised:
        project.upload("in.csv", source)
    assert raised.value.code == "FILE_CHANGED"


# -- download


def test_download_returns_the_exact_bytes(project, harness):
    harness.api.routes[GET] = file_response(bytes(range(256)))
    assert project.download("data/x.png") == bytes(range(256))
    request = harness.api.sent[-1]
    assert dict(request.url.params) == {"path": "data/x.png"} and request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["x-request-id"]


def test_download_to_a_path_writes_the_file_and_leaves_nothing_else(project, harness, tmp_path):
    harness.api.routes[GET] = file_response()
    out = tmp_path / "out"
    out.mkdir()
    assert project.download("in.csv", out / "copy.csv") == out / "copy.csv"
    assert (out / "copy.csv").read_bytes() == DATA and os.listdir(out) == ["copy.csv"]


def test_an_existing_local_file_is_kept_unless_overwrite(project, harness, tmp_path):
    harness.api.routes[GET] = file_response()
    target = tmp_path / "copy.csv"
    target.write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        project.download("in.csv", str(target))
    assert target.read_bytes() == b"mine" and harness.api.count(GET) == 0
    project.download("in.csv", target, overwrite=True)
    assert target.read_bytes() == DATA


def test_a_target_another_program_holds_open_says_what_to_do_and_is_kept(project, harness, tmp_path, monkeypatch):
    harness.api.routes[GET] = file_response()
    target = tmp_path / "copy.csv"
    target.write_bytes(b"mine")

    def refuse(*args):
        raise PermissionError(13, "Access is denied")  # Windows: the file is open in Excel, say
    monkeypatch.setattr(os, "replace", refuse)

    with pytest.raises(PermissionError, match=r"copy\.csv cannot be replaced; close any program that has it open"):
        project.download("in.csv", target, overwrite=True)
    assert target.read_bytes() == b"mine" and os.listdir(tmp_path) == ["copy.csv"]


def test_a_bad_local_target_fails_before_any_request(project, harness, tmp_path):
    with pytest.raises(IsADirectoryError):
        project.download("in.csv", tmp_path)
    with pytest.raises(FileNotFoundError):
        project.download("in.csv", tmp_path / "no" / "such.csv")
    assert harness.api.count(GET) == 0


def test_a_missing_remote_file_is_not_found_and_writes_nothing(project, harness, tmp_path):
    harness.api.routes[GET] = json_response(404, {"error": "not_found", "message": "File not found: in.csv"})
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(NotFoundError):
        project.download("in.csv", out / "copy.csv")
    assert os.listdir(out) == [] and harness.api.count(GET) == 1


class Broken(httpx.SyncByteStream):
    def __init__(self, error):
        self.error = error

    def __iter__(self):
        yield b"a,b"
        raise self.error


@pytest.mark.parametrize("broken", [
    lambda request: httpx.Response(200, stream=Broken(httpx.ReadError("cut"))),
    lambda request: httpx.Response(200, content=b"a,b", headers={"Content-Length": "99"}),
])
def test_a_cut_download_is_retried_then_fails_without_a_partial_file(project, harness, tmp_path, broken):
    harness.api.routes[GET] = broken
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ServiceError):
        project.download("in.csv", out / "copy.csv")
    assert os.listdir(out) == [] and harness.api.count(GET) == 3
    harness.api.routes[GET] = [broken, file_response()]
    assert project.download("in.csv") == DATA


def test_ctrl_c_during_a_download_leaves_no_partial_file(project, harness, tmp_path):
    harness.api.routes[GET] = lambda request: httpx.Response(200, stream=Broken(KeyboardInterrupt()))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(KeyboardInterrupt):
        project.download("in.csv", out / "copy.csv")
    assert os.listdir(out) == []


def test_a_busy_server_is_waited_for(project, harness):
    harness.api.routes[GET] = [json_response(503, BUSY, headers={"Retry-After": "5"}), file_response()]
    assert project.download("in.csv") == DATA
    assert harness.clock.sleeps == [5.0]
