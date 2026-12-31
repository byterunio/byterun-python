"""client.sandbox: create and attach, commands (whole, streamed, background), Python cells, files and downloads."""

import base64
import json

import httpx
import pytest

from byterun import ByteRun, Sandbox
from byterun.errors import (
    ConflictError, ExecutionOutcomeUnknownError, PlanLimitExceededError, ProtocolError, SandboxCapacityError,
    SandboxNotRunningError, ServiceError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
SBX = "sbx_" + "a" * 26
RESOLVE = "POST /api/agent/projects/resolve"
CREATE = f"POST /api/projects/{PID}/sandboxes"
GET = f"GET /api/sandboxes/{SBX}"
COMMANDS = f"POST /api/sandboxes/{SBX}/commands"
PYTHON = f"POST /api/sandboxes/{SBX}/python"
FILES = f"/api/sandboxes/{SBX}/files"
RECORD = {"id": SBX, "kind": "sandbox", "projectId": PID, "template": "base", "size": "small", "status": "RUNNING",
          "timeoutSeconds": 3600, "idleTimeoutSeconds": 600, "metadata": {"run": "42"}}


@pytest.fixture
def client(harness):
    harness.api.routes[RESOLVE] = json_response(200, {"id": PID, "name": "etl", "slug": "etl", "created": False})
    with ByteRun(api_key=KEY, runtime=harness.runtime) as client:
        yield client


@pytest.fixture
def sandbox(harness, client):
    harness.api.routes[GET] = json_response(200, RECORD)
    return client.sandbox.get(SBX)


def ndjson(*lines):
    body = "".join(json.dumps(line) + "\n" for line in lines).encode()
    return lambda request: httpx.Response(200, content=body, headers={"Content-Type": "application/x-ndjson"})


def file_answer(data, size=None):
    return lambda request: httpx.Response(200, content=data, headers={
        "Content-Type": "application/octet-stream", "X-File-Size": str(len(data) if size is None else size)})


# -- create, attach, lifecycle


def test_create_sends_only_what_was_given_and_waits_for_running(harness, client):
    harness.api.routes[CREATE] = json_response(201, RECORD)

    sbx = client.sandbox.create("base", project="etl", size="small", metadata={"run": "42"})

    assert isinstance(sbx, Sandbox) and sbx.id == SBX and sbx.status == "RUNNING" and sbx.metadata == {"run": "42"}
    assert harness.api.body_for(CREATE) == [{"template": "base", "size": "small", "metadata": {"run": "42"}}]
    assert harness.api.sent[-1].url.params["wait"] == "true"


def test_network_and_secrets_are_passed_on_never_dropped(harness, client):
    harness.api.routes[CREATE] = json_response(422, {"error": "FEATURE_NOT_AVAILABLE", "message": "not yet"})

    with pytest.raises(Exception) as refused:
        client.sandbox.create("base", project="etl", network={"allow": ["pypi.org"]}, secrets={"A": "b"})

    assert harness.api.body_for(CREATE)[0]["network"] == {"allow": ["pypi.org"]}
    assert refused.value.code == "FEATURE_NOT_AVAILABLE"


def test_no_room_is_a_capacity_error_and_a_create_is_never_repeated(harness, client):
    harness.api.routes[CREATE] = json_response(503, {"error": "SANDBOX_CAPACITY", "message": "full",
                                                     "retryAfterSeconds": 10})

    with pytest.raises(SandboxCapacityError) as full:
        client.sandbox.create("base", project="etl")

    assert full.value.retry_after_seconds == 10
    assert harness.api.count(CREATE) == 1


def test_the_organizations_limit_is_a_plan_limit(harness, client):
    harness.api.routes[CREATE] = json_response(429, {"error": "SANDBOX_LIMIT_REACHED", "message": "5 live", "limit": 5})

    with pytest.raises(PlanLimitExceededError) as limit:
        client.sandbox.create("base", project="etl")

    assert limit.value.reason == "SANDBOX_LIMIT_REACHED"


def test_an_id_is_checked_before_asking_and_a_record_after(harness, client):
    with pytest.raises(ValueError):
        client.sandbox.get("sbx_../../api/keys")
    harness.api.routes[GET] = json_response(200, {"id": "not-a-sandbox", "status": "RUNNING"})
    with pytest.raises(ProtocolError):
        client.sandbox.get(SBX)


def test_pause_resume_and_delete_update_the_record(harness, sandbox):
    harness.api.routes[f"POST /api/sandboxes/{SBX}/pause"] = json_response(200, {**RECORD, "status": "PAUSED"})
    harness.api.routes[f"POST /api/sandboxes/{SBX}/resume"] = json_response(200, RECORD)
    harness.api.routes[f"DELETE /api/sandboxes/{SBX}"] = json_response(200, {**RECORD, "status": "ENDED"})

    assert sandbox.pause().status == "PAUSED"
    assert sandbox.resume().status == "RUNNING"
    assert sandbox.delete().status == "ENDED"


# -- commands


def test_a_command_answers_text_and_exact_bytes(harness, sandbox):
    raw = b"\xff\xfe binary"
    harness.api.routes[COMMANDS] = json_response(200, {
        "exitCode": 0, "timedOut": False, "durationMs": 12, "stdout": "hi\n", "stderr": base64.b64encode(raw).decode(),
        "stderrEncoding": "base64", "truncated": {"stdout": False, "stderr": True}})

    result = sandbox.commands.run("echo hi", cwd="/tmp", timeout=30)

    assert result.ok and result.stdout == "hi\n" and result.stderr_bytes == raw and result.stderr_truncated
    assert harness.api.body_for(COMMANDS) == [{"cmd": "echo hi", "background": False, "cwd": "/tmp", "timeoutSeconds": 30}]


def test_a_paused_sandbox_is_not_running_and_says_so(harness, sandbox):
    harness.api.routes[COMMANDS] = json_response(409, {"error": "SANDBOX_NOT_RUNNING", "message": "paused",
                                                       "status": "PAUSED", "hint": "resume it first"})

    with pytest.raises(SandboxNotRunningError) as paused:
        sandbox.commands.run("ls")

    assert paused.value.status == "PAUSED" and paused.value.hint == "resume it first"


def test_a_lost_answer_to_a_command_is_an_unknown_outcome_and_is_not_repeated(harness, sandbox):
    harness.api.routes[COMMANDS] = httpx.ReadTimeout("slow")

    with pytest.raises(ExecutionOutcomeUnknownError):
        sandbox.commands.run("rm -rf /tmp/x")

    assert harness.api.count(COMMANDS) == 1


def test_a_streamed_command_skips_keepalives_and_ends_at_its_exit(harness, sandbox):
    harness.api.routes[COMMANDS] = ndjson({"type": "stdout", "data": "a"}, {"type": "keepalive"},
                                          {"type": "stderr", "data": "b"}, {"type": "exit", "exitCode": 3})

    events = list(sandbox.commands.run("x", stream=True))

    assert [(e.type, e.text) for e in events] == [("stdout", "a"), ("stderr", "b"), ("exit", "")]
    assert events[-1].exit_code == 3
    assert harness.api.sent[-1].url.params["stream"] == "true"


@pytest.mark.parametrize("lines", [
    [{"type": "stdout", "data": "a"}, {"type": "error", "error": "AGENT_UNAVAILABLE", "message": "gone"}],
    [{"type": "stdout", "data": "a"}],  # ended with no exit line
])
def test_a_stream_that_breaks_off_is_an_unknown_outcome(harness, sandbox, lines):
    harness.api.routes[COMMANDS] = ndjson(*lines)

    with pytest.raises(ExecutionOutcomeUnknownError):
        list(sandbox.commands.run("x", stream=True))


def test_a_background_command_returns_its_process_and_its_output_later(harness, sandbox):
    harness.api.routes[COMMANDS] = json_response(201, {"pid": 42, "cmd": "sleep 9", "running": True})
    harness.api.routes[f"GET /api/sandboxes/{SBX}/processes/42"] = json_response(200, {
        "pid": 42, "cmd": "sleep 9", "running": False, "exit": {"exitCode": 0},
        "output": [{"stream": "stdout", "data": "a"}, {"stream": "stdout", "data": "b"}], "droppedBytes": 5})

    process = sandbox.commands.run("sleep 9", background=True)
    output = sandbox.commands.output(process.pid)

    assert process.pid == 42 and process.running
    assert output.stdout == b"ab" and output.process.exit_code == 0 and output.dropped_bytes == 5
    with pytest.raises(ValueError):
        sandbox.commands.output(-1)


# -- Python


def test_a_cell_answers_its_result_and_error(harness, sandbox):
    harness.api.routes[PYTHON] = json_response(200, {
        "stdout": "", "result": None, "error": {"name": "ZeroDivisionError", "value": "division by zero",
                                                "traceback": "Traceback..."},
        "truncated": {"stdout": True}, "timedOut": False, "restarted": False, "durationMs": 3})

    cell = sandbox.python.run("1/0", context="etl")

    assert not cell.ok and cell.error.name == "ZeroDivisionError" and cell.truncated == ("stdout",)
    assert harness.api.body_for(PYTHON) == [{"code": "1/0", "context": "etl", "timeoutSeconds": 60}]


def test_a_busy_context_is_a_conflict(harness, sandbox):
    harness.api.routes[PYTHON] = json_response(409, {"error": "CONTEXT_BUSY", "message": "a cell is running"})

    with pytest.raises(ConflictError) as busy:
        sandbox.python.run("x")

    assert busy.value.code == "CONTEXT_BUSY"
    with pytest.raises(ValueError):
        sandbox.python.delete_context("../x")


# -- files


def test_read_keeps_a_file_only_if_it_arrived_whole(harness, sandbox):
    harness.api.routes[f"GET {FILES}"] = [file_answer(b"abc"), file_answer(b"ab", size=3)]

    assert sandbox.files.read("/home/user/a.txt") == b"abc"
    with pytest.raises(ServiceError):
        sandbox.files.read("/home/user/a.txt")


def test_write_sends_raw_bytes_with_their_length_and_a_bytes_path_as_base64(harness, sandbox):
    harness.api.routes[f"PUT {FILES}"] = json_response(200, {"info": {"name": "a", "path": "/a", "type": "file",
                                                                      "size": 2}})

    info = sandbox.files.write(b"/home/user/\xff", b"hi")

    sent = harness.api.sent[-1]
    assert info.size == 2
    assert sent.headers["content-type"] == "application/octet-stream" and sent.headers["content-length"] == "2"
    assert sent.url.params["pathBase64"] == base64.b64encode(b"/home/user/\xff").decode()
    with pytest.raises(ValueError):
        sandbox.files.write("relative/path", b"x")


def entry(name, path, kind="file", size=3):
    return {"name": name, "path": path, "type": kind, "size": size}


def test_a_folder_downloads_whole_and_skips_symlinks(harness, sandbox, tmp_path):
    harness.api.routes[f"GET {FILES}/stat"] = json_response(200, {"info": entry("out", "/home/user/out", "dir")})
    harness.api.routes[f"GET {FILES}/list"] = lambda request: json_response(200, {"entries": {
        "/home/user/out": [entry("a.txt", "/home/user/out/a.txt"), entry("sub", "/home/user/out/sub", "dir"),
                           entry("link", "/home/user/out/link", "symlink")],
        "/home/user/out/sub": [entry("b.txt", "/home/user/out/sub/b.txt")],
    }[request.url.params["path"]], "truncated": False})
    harness.api.routes[f"GET {FILES}"] = file_answer(b"abc")

    sandbox.files.download("/home/user/out", to=tmp_path / "out")

    assert (tmp_path / "out" / "a.txt").read_bytes() == b"abc"
    assert (tmp_path / "out" / "sub" / "b.txt").read_bytes() == b"abc"
    assert not (tmp_path / "out" / "link").exists()
    assert not list((tmp_path / "out").glob(".byterun-*"))


@pytest.mark.parametrize("listed", [
    entry("..", "/home/user/.."),
    entry("../../evil", "/home/user/out/../../evil"),
    entry("ok.txt", "/etc/passwd"),  # a name that claims to be inside, at a path that is not
])
def test_a_name_that_would_escape_the_folder_is_refused_before_anything_is_written(harness, sandbox, tmp_path, listed):
    harness.api.routes[f"GET {FILES}/stat"] = json_response(200, {"info": entry("out", "/home/user/out", "dir")})
    harness.api.routes[f"GET {FILES}/list"] = json_response(200, {"entries": [listed], "truncated": False})

    with pytest.raises(ProtocolError):
        sandbox.files.download("/home/user/out", to=tmp_path / "out")

    assert harness.api.count(f"GET {FILES}") == 0
    assert not (tmp_path / "evil").exists()


def test_a_download_never_overwrites_unasked_and_never_leaves_half_a_file(harness, sandbox, tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"mine")
    harness.api.routes[f"GET {FILES}/stat"] = json_response(200, {"info": entry("a.txt", "/home/user/a.txt")})
    harness.api.routes[f"GET {FILES}"] = file_answer(b"ab", size=3)

    with pytest.raises(ConflictError):
        sandbox.files.download("/home/user/a.txt", to=target)
    with pytest.raises(ServiceError):
        sandbox.files.download("/home/user/a.txt", to=target, overwrite=True)

    assert target.read_bytes() == b"mine"
    assert not list(tmp_path.glob(".byterun-*"))


# -- review round 1


def test_a_project_name_that_does_not_exist_is_never_created(harness, client):
    harness.api.routes[f"GET /api/projects/{PID}/sandboxes"] = json_response(200, {"sandboxes": []})

    client.sandbox.list("etl")

    assert harness.api.body_for(RESOLVE)[0]["create"] is False


def test_a_lost_answer_to_a_create_is_an_unknown_outcome_not_a_plain_failure(harness, client):
    harness.api.routes[CREATE] = httpx.ReadTimeout("slow")

    with pytest.raises(ExecutionOutcomeUnknownError):
        client.sandbox.create("base", project="etl")

    assert harness.api.count(CREATE) == 1


def test_a_kill_is_sent_once(harness, sandbox):
    kill = f"POST /api/sandboxes/{SBX}/processes/7/kill"
    harness.api.routes[kill] = httpx.ReadTimeout("slow")

    with pytest.raises(ServiceError):
        sandbox.commands.kill(7)

    assert harness.api.count(kill) == 1


def test_an_error_answer_that_breaks_off_is_still_a_byterun_error(harness, sandbox):
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            raise httpx.ReadError("reset")

    harness.api.routes[f"GET {FILES}"] = lambda request: httpx.Response(404, stream=Broken())

    with pytest.raises(ServiceError):
        sandbox.files.read("/home/user/a.txt")


def test_an_event_kind_newer_than_this_sdk_is_skipped(harness, sandbox):
    harness.api.routes[COMMANDS] = ndjson({"type": "progress", "pct": 50}, {"type": "exit", "exitCode": 0})

    events = list(sandbox.commands.run("x", stream=True))

    assert [e.type for e in events] == ["exit"]


def test_an_answer_to_another_request_is_never_read_as_this_commands(harness, sandbox):
    harness.api.routes[COMMANDS] = json_response(200, {"exitCode": 0}, headers={"X-Request-Id": "someone-else"})

    with pytest.raises(ExecutionOutcomeUnknownError):
        sandbox.commands.run("rm -rf build")


# -- review round 2


@pytest.mark.parametrize("name", [".. ", "...", "a.", "a ", "CON", "con.txt", "NUL.tar.gz", "COM1", "lpt9.log",
                                  "a:b", "a\\b", "a<b", "a|b", "a?b", "a*b", 'a"b', "a\x01b"])
def test_a_name_windows_would_read_differently_is_refused(name):
    from byterun._sandbox import _fits_windows

    assert not _fits_windows(name)


@pytest.mark.parametrize("name", ["a.txt", "CONFIG", "console.log", ".hidden", "café.csv"])
def test_ordinary_names_fit_windows(name):
    from byterun._sandbox import _fits_windows

    assert _fits_windows(name)


def test_a_name_that_resolves_outside_the_folder_is_refused(tmp_path):
    from byterun._sandbox import _inside

    (tmp_path / "out").mkdir()
    with pytest.raises(ProtocolError):
        _inside(tmp_path / "out", "..")
    assert _inside(tmp_path / "out", "a.txt") == tmp_path / "out" / "a.txt"


def test_text_is_never_taken_for_a_local_file_name(harness, sandbox):
    with pytest.raises(TypeError):
        sandbox.files.write("/home/user/config", "secrets.env")

    assert harness.api.count(f"PUT {FILES}") == 0


def test_a_streamed_command_starts_at_once_and_a_refusal_is_raised_at_once(harness, sandbox):
    harness.api.routes[COMMANDS] = json_response(409, {"error": "SANDBOX_NOT_RUNNING", "message": "paused",
                                                       "status": "PAUSED"})

    with pytest.raises(SandboxNotRunningError):
        sandbox.commands.run("make", stream=True)  # never iterated


def test_a_streamed_answer_to_another_request_is_refused(harness, sandbox):
    body = json.dumps({"type": "exit", "exitCode": 0}).encode() + b"\n"
    harness.api.routes[COMMANDS] = lambda request: httpx.Response(200, content=body,
                                                                  headers={"X-Request-Id": "someone-else"})

    with pytest.raises(ExecutionOutcomeUnknownError):
        sandbox.commands.run("deploy", stream=True)


# -- review round 3


def test_a_kill_that_works_is_not_an_error(harness, sandbox):
    harness.api.routes[f"POST /api/sandboxes/{SBX}/processes/7/kill"] = json_response(202, {"pid": 7})

    sandbox.commands.kill(7)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("quiet"), httpx.RemoteProtocolError("reset")])
def test_a_stream_that_drops_mid_way_is_an_unknown_outcome(harness, sandbox, failure):
    class Drops(httpx.SyncByteStream):
        def __iter__(self):
            yield json.dumps({"type": "stdout", "data": "a"}).encode() + b"\n"
            raise failure

    harness.api.routes[COMMANDS] = lambda request: httpx.Response(200, stream=Drops())

    with pytest.raises(ExecutionOutcomeUnknownError):
        list(sandbox.commands.run("x", stream=True))


def test_pause_and_delete_wait_as_long_as_a_resume(harness, sandbox):
    harness.api.routes[f"POST /api/sandboxes/{SBX}/pause"] = json_response(200, {**RECORD, "status": "PAUSED"})
    harness.api.routes[f"DELETE /api/sandboxes/{SBX}"] = json_response(200, {**RECORD, "status": "ENDED"})

    sandbox.pause()
    sandbox.delete()

    for request in harness.api.sent[-2:]:
        assert request.extensions["timeout"]["read"] == 90.0
