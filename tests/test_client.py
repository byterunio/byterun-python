import httpx
import pytest

from byterun import ByteRun, ExecResult
from byterun.errors import (
    AmbiguousProjectError, AuthenticationError, ConnectionFailedError, ExecutionBusyError,
    ExecutionOutcomeUnknownError, InvalidRequestError, MissingCredentialsError, NotFoundError,
    PermissionDeniedError, PlanLimitExceededError, ProjectNotRunningError, ProjectStartFailedError,
    ProjectStartTimeoutError, ProtocolError, RateLimitedError, ServiceError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
RESOLVE = "POST /api/agent/projects/resolve"
STATUS = f"GET /api/projects/{PID}"
ENSURE = f"POST /api/projects/{PID}/ensure-running"
EXEC = f"POST /api/projects/{PID}/exec"
STOP = f"POST /api/projects/{PID}/stop"

RESOLVED = {"id": PID, "name": "Analysis", "slug": "analysis", "status": "STOPPED", "created": False}
RUNNING = {"projectId": PID, "status": "RUNNING", "ready": True, "retryAfterSeconds": None}
STARTING = {"projectId": PID, "status": "PROVISIONING", "ready": False, "retryAfterSeconds": 2}
COMPLETED = {
    "executionId": "exe_abcdefghijklmnopqrstuvwxyz", "status": "COMPLETED", "executionCount": 3, "stdout": "600\n",
    "stderr": "", "outputs": [{"kind": "execute_result", "mime": {"text/plain": "600"}, "truncated": False}],
    "error": None, "durationMs": 40,
    "truncation": {"stdout": False, "stderr": False, "outputs": False, "outputsOmitted": 0, "error": False},
    "kernelRestarted": False,
}
FAILED = {**COMPLETED, "status": "FAILED", "stdout": "before\n", "outputs": [],
          "error": {"code": "PYTHON_EXCEPTION", "name": "KeyError", "value": "'x'", "traceback": ["Traceback", "KeyError: 'x'"]}}


@pytest.fixture
def client(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    c = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield c
    c.close()


@pytest.fixture
def project(client):
    return client.project()


def test_creating_a_client_makes_no_request_and_needs_a_key(harness):
    with pytest.raises(MissingCredentialsError, match="byterun login"):
        ByteRun(runtime=harness.runtime)
    c = ByteRun(api_key=KEY, runtime=harness.runtime)
    assert harness.api.calls == []
    assert c.credential_source == "argument"
    assert KEY not in repr(c)


def test_credential_source_is_environment_then_file(harness, monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    assert ByteRun(runtime=harness.runtime).credential_source == "environment"


# --- project()

def test_project_without_a_name_asks_for_the_default_and_creates_nothing(client, harness):
    project = client.project()
    assert harness.api.body_for(RESOLVE) == [{}]
    assert (project.id, project.name, project.slug, project.created) == (PID, "Analysis", "analysis", False)
    assert harness.api.auth_for(RESOLVE) == [f"Bearer {KEY}"]


def test_project_with_a_name_sends_it_and_create(client, harness):
    client.project("analysis")
    client.project("analysis", create=False)
    assert harness.api.body_for(RESOLVE) == [{"name": "analysis", "create": True}, {"name": "analysis", "create": False}]


@pytest.mark.parametrize("name", ["", "   ", 5])
def test_a_blank_or_wrong_name_is_a_value_error_before_any_request(client, harness, name):
    with pytest.raises(ValueError):
        client.project(name)
    assert harness.api.calls == []


@pytest.mark.parametrize("status,body,error", [
    (404, {"error": "PROJECT_NOT_FOUND", "message": "no"}, NotFoundError),
    (403, {"error": "FORBIDDEN", "missing_scope": "project:create"}, PermissionDeniedError),
    (409, {"error": "AMBIGUOUS_PROJECT", "message": "pick one"}, AmbiguousProjectError),
    (401, {"error": "API_KEY_REVOKED", "message": "revoked"}, AuthenticationError),
    (400, {"error": "invalid_project_name", "message": "bad"}, InvalidRequestError),
    (402, {"error": "subscription_required", "reason": "allowance_exhausted"}, PlanLimitExceededError),
])
def test_project_errors_are_typed(client, harness, status, body, error):
    harness.api.routes[RESOLVE] = json_response(status, body)
    with pytest.raises(error) as raised:
        client.project("x")
    assert raised.value.status_code == status


def test_error_details_are_kept(client, harness):
    harness.api.routes[RESOLVE] = json_response(403, {"error": "FORBIDDEN", "missing_scope": "project:create"})
    with pytest.raises(PermissionDeniedError) as raised:
        client.project("x")
    assert raised.value.missing_scope == "project:create"
    harness.api.routes[RESOLVE] = json_response(401, {"error": "API_KEY_REVOKED"})
    with pytest.raises(AuthenticationError) as raised:
        client.project()
    assert raised.value.reason == "revoked"


def test_an_unusable_answer_is_a_protocol_error(client, harness):
    harness.api.routes[RESOLVE] = json_response(200, {"id": "not-a-uuid"})
    with pytest.raises(ProtocolError):
        client.project()
    harness.api.routes[RESOLVE] = httpx.Response(403, text="<html>blocked by firewall</html>")
    with pytest.raises(ProtocolError):
        client.project()


def test_the_key_is_never_in_an_error(client, harness):
    harness.api.routes[RESOLVE] = json_response(401, {"error": "UNAUTHENTICATED", "message": "no"})
    with pytest.raises(AuthenticationError) as raised:
        client.project()
    assert KEY not in repr(raised.value) + str(raised.value) + repr(raised.value.__dict__)


# --- status, safe retries

def test_status_uses_sdk_words(project, harness):
    for raw, expected in [("PROVISIONING", "STARTING"), ("RUNNING", "READY"), ("STOPPED", "STOPPED"), ("NEWSTATE", "NEWSTATE")]:
        harness.api.routes[STATUS] = json_response(200, {"status": raw})
        assert project.status() == expected


def test_a_read_is_retried_after_a_5xx_and_a_lost_connection(project, harness):
    harness.api.routes[STATUS] = [json_response(503, {"error": "X"}), httpx.ConnectError("down"), json_response(200, {"status": "RUNNING"})]
    assert project.status() == "READY"
    assert harness.api.count(STATUS) == 3


def test_a_read_gives_up_after_three_attempts(project, harness):
    harness.api.routes[STATUS] = json_response(503, {"error": "X"})
    with pytest.raises(ServiceError):
        project.status()
    assert harness.api.count(STATUS) == 3


# --- start / stop

def test_start_on_a_running_project_returns_ready_at_once(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    seen = []
    assert project.start(on_status=seen.append) == "READY"
    assert seen == ["READY"] and harness.api.count(STATUS) == 0


def test_start_waits_and_reports_each_new_state_once(project, harness):
    harness.api.routes[ENSURE] = json_response(202, STARTING)
    harness.api.routes[STATUS] = [json_response(200, {"status": "PROVISIONING"}), json_response(200, {"status": "PROVISIONING"}),
                                  json_response(200, {"status": "RUNNING"})]
    seen = []
    assert project.start(on_status=seen.append) == "READY"
    assert seen == ["STARTING", "READY"]
    assert harness.clock.sleeps[0] == 2.0


def test_start_raises_when_the_project_fails_to_start(project, harness):
    harness.api.routes[ENSURE] = json_response(202, STARTING)
    harness.api.routes[STATUS] = json_response(200, {"status": "FAILED"})
    with pytest.raises(ProjectStartFailedError):
        project.start()


def test_start_timeout_says_the_start_continues(project, harness):
    harness.api.routes[ENSURE] = json_response(202, STARTING)
    harness.api.routes[STATUS] = json_response(200, {"status": "PROVISIONING"})
    with pytest.raises(ProjectStartTimeoutError, match="call start\\(\\) again") as raised:
        project.start(timeout=10)
    assert raised.value.last_state == "STARTING"


def test_start_waits_out_a_project_that_is_still_stopping(project, harness):
    stopping = json_response(409, {"error": "project_stopping", "retryable": True}, headers={"Retry-After": "2"})
    harness.api.routes[ENSURE] = [stopping, json_response(200, RUNNING)]
    assert project.start() == "READY"
    assert harness.clock.sleeps == [2.0]


def test_start_surfaces_a_plan_refusal(project, harness):
    harness.api.routes[ENSURE] = json_response(402, {"error": "subscription_required", "reason": "expired"})
    with pytest.raises(PlanLimitExceededError) as raised:
        project.start()
    assert raised.value.reason == "expired"


def test_stop_returns_the_state_and_does_not_wait(project, harness):
    harness.api.routes[STOP] = json_response(200, {"status": "STOPPING"})
    assert project.stop() == "STOPPING"
    assert harness.api.count(STATUS) == 0


# --- exec

def test_exec_starts_then_runs_and_returns_a_result(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(200, COMPLETED)
    result = project.exec("print(600)", timeout=20)
    assert isinstance(result, ExecResult) and result.ok
    assert (result.stdout, result.execution_count, result.duration_ms, result.kernel_restarted) == ("600\n", 3, 40, False)
    assert result.outputs[0].mime == {"text/plain": "600"}
    assert harness.api.paths() == [RESOLVE, ENSURE, EXEC]
    assert harness.api.body_for(EXEC) == [{"code": "print(600)", "timeoutSeconds": 20, "waitSeconds": 20}]


def test_a_python_exception_is_a_result_not_an_exception(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(200, FAILED)
    result = project.exec("d['x']")
    assert not result.ok and result.status == "FAILED"
    assert (result.error.name, result.error.message, result.error.traceback[-1]) == ("KeyError", "'x'", "KeyError: 'x'")
    assert result.stdout == "before\n"


def test_a_timed_out_run_is_a_result(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(200, {**COMPLETED, "status": "TIMED_OUT"})
    result = project.exec("import time; time.sleep(99)", timeout=1)
    assert result.status == "TIMED_OUT" and not result.ok


def test_auto_start_false_never_starts_and_says_the_project_is_not_running(project, harness):
    harness.api.routes[EXEC] = json_response(409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED", "message": "stopped"})
    with pytest.raises(ProjectNotRunningError) as raised:
        project.exec("1", auto_start=False)
    assert raised.value.status == "STOPPED"
    assert harness.api.count(ENSURE) == 0 and harness.api.count(EXEC) == 1


def test_exec_asks_once_more_when_the_project_stopped_between_start_and_run(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = [json_response(409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED"}), json_response(200, COMPLETED)]
    assert project.exec("1").ok
    assert harness.api.count(ENSURE) == 2 and harness.api.count(EXEC) == 2


def test_exec_does_not_loop_on_a_second_not_running(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED"})
    with pytest.raises(ProjectNotRunningError):
        project.exec("1")
    assert harness.api.count(EXEC) == 2


def test_busy_means_it_did_not_run_and_carries_the_wait(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(429, {"error": "EXECUTION_BUSY", "retryAfterSeconds": 5}, headers={"Retry-After": "5"})
    with pytest.raises(ExecutionBusyError) as raised:
        project.exec("1")
    assert raised.value.retry_after_seconds == 5
    assert harness.api.count(EXEC) == 1  # never retried


def test_the_key_rate_limit_is_a_different_error(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(429, {"error": "RATE_LIMITED", "retryAfterSeconds": 12}, headers={"Retry-After": "12"})
    with pytest.raises(RateLimitedError) as raised:
        project.exec("1")
    assert raised.value.retry_after_seconds == 12


@pytest.mark.parametrize("status,body,reason,restarted", [
    (502, {"error": "KERNEL_UNAVAILABLE", "kernelRestarted": True}, "kernel_unavailable", True),
    (502, {"error": "KERNEL_PROTOCOL_ERROR"}, "server_error", None),
    (500, {"error": "INTERNAL"}, "server_error", None),
])
def test_a_server_failure_during_exec_is_outcome_unknown(project, harness, status, body, reason, restarted):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(status, body)
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("1")
    assert (raised.value.reason, raised.value.kernel_restarted) == (reason, restarted)
    # 502 is retried; a plain 500 is not on the retry list. Same key each time, so a retry never runs the code twice.
    assert harness.api.count(EXEC) == (3 if status == 502 else 1)
    assert len(set(harness.api.keys_for(EXEC))) == 1


@pytest.mark.parametrize("failure,reason", [(httpx.ReadTimeout("slow"), "response_timeout"), (httpx.ReadError("reset"), "connection_lost")])
def test_a_lost_answer_is_retried_with_the_same_key_then_outcome_unknown(project, harness, failure, reason):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = failure
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("1")
    assert raised.value.reason == reason
    assert harness.api.count(EXEC) == 3
    assert len(set(harness.api.keys_for(EXEC))) == 1


def test_a_request_that_never_left_is_connection_failed_not_unknown(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = httpx.ConnectError("refused")
    with pytest.raises(ConnectionFailedError):
        project.exec("1")


def test_a_200_that_is_not_a_result_is_outcome_unknown(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(200, {"hello": "world"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("1")
    assert raised.value.reason == "bad_response"


def test_the_code_is_never_in_an_error(project, harness):
    secret_code = "token = 'hunter2-very-secret'"
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(413, {"error": "CODE_TOO_LARGE", "message": "too big", "limitBytes": 10})
    with pytest.raises(InvalidRequestError) as raised:
        project.exec(secret_code)
    assert "hunter2" not in repr(raised.value) + str(raised.value)
    assert raised.value.code == "CODE_TOO_LARGE"


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), True, "5"])
def test_a_bad_timeout_is_refused_before_any_request(project, harness, bad):
    harness.api.calls.clear()
    with pytest.raises(ValueError):
        project.exec("1", timeout=bad)
    assert harness.api.calls == []


def test_code_must_be_text(project):
    with pytest.raises(TypeError):
        project.exec(b"1")


def test_exec_reports_start_progress(project, harness):
    harness.api.routes[ENSURE] = json_response(202, STARTING)
    harness.api.routes[STATUS] = json_response(200, {"status": "RUNNING"})
    harness.api.routes[EXEC] = json_response(200, COMPLETED)
    seen = []
    project.exec("1", on_status=seen.append)
    assert seen == ["STARTING", "READY"]


def test_a_kernel_that_was_never_sent_the_code_is_waited_for_and_asked_once_more(project, harness):
    not_ready = json_response(503, {"error": "KERNEL_NOT_READY", "dispatched": False}, headers={"Retry-After": "4"})
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = [not_ready, json_response(200, COMPLETED)]
    assert project.exec("1").ok
    assert harness.api.count(ENSURE) == 1 and harness.api.count(EXEC) == 2
    assert harness.clock.sleeps == [4.0]


def test_dispatched_false_on_a_502_is_also_a_definite_did_not_run(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(502, {"error": "KERNEL_UNAVAILABLE", "dispatched": False})
    with pytest.raises(ProjectNotRunningError) as raised:
        project.exec("1", auto_start=False)
    assert raised.value.status == "WAITING_FOR_KERNEL"
    assert harness.api.count(EXEC) == 1


def test_a_second_kernel_not_ready_is_raised_not_looped(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(503, {"error": "KERNEL_NOT_READY", "dispatched": False})
    with pytest.raises(ProjectNotRunningError):
        project.exec("1")
    assert harness.api.count(EXEC) == 2


def test_a_plain_502_without_dispatched_stays_unknown(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(502, {"error": "KERNEL_UNAVAILABLE", "dispatched": True})
    with pytest.raises(ExecutionOutcomeUnknownError):
        project.exec("1")


# --- exec_file

from byterun import _client  # noqa: E402
from byterun.errors import InvalidSourceFileError  # noqa: E402


@pytest.fixture
def running(project, harness):
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    harness.api.routes[EXEC] = json_response(200, COMPLETED)
    harness.api.calls.clear()
    return project


def sent_code(harness):
    return harness.api.body_for(EXEC)[0]["code"]


def test_exec_file_sends_the_text_and_only_the_text(running, harness, tmp_path):
    script = tmp_path / "agent.py"
    script.write_text("print('hi')\n", encoding="utf-8")
    result = running.exec_file(script, timeout=12)
    assert result.ok
    assert harness.api.body_for(EXEC) == [{"code": "print('hi')\n", "timeoutSeconds": 12, "waitSeconds": 20}]
    assert "agent.py" not in str(harness.api.calls) and str(tmp_path) not in str(harness.api.calls)


def test_exec_file_takes_a_string_a_relative_path_and_a_subdirectory(running, harness, tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "job.py").write_text("x = 1", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    running.exec_file("src/job.py")
    running.exec_file(str(tmp_path / "src" / "job.py"))
    assert [b["code"] for b in harness.api.body_for(EXEC)] == ["x = 1", "x = 1"]


def test_a_unicode_file_name_and_an_upper_case_suffix_work(running, harness, tmp_path):
    (tmp_path / "分析.PY").write_text("print('é')", encoding="utf-8")
    running.exec_file(tmp_path / "分析.PY")
    assert sent_code(harness) == "print('é')"


def test_a_utf8_byte_order_mark_is_dropped(running, harness, tmp_path):
    (tmp_path / "a.py").write_bytes(b"\xef\xbb\xbfprint(1)")
    running.exec_file(tmp_path / "a.py")
    assert sent_code(harness) == "print(1)"


def test_an_empty_file_is_run_as_empty_code(running, harness, tmp_path):
    (tmp_path / "e.py").write_text("")
    running.exec_file(tmp_path / "e.py")
    assert sent_code(harness) == ""


def test_a_syntax_error_is_not_checked_locally(running, harness, tmp_path):
    (tmp_path / "bad.py").write_text("def (:\n")
    running.exec_file(tmp_path / "bad.py")
    assert sent_code(harness) == "def (:\n"


def test_windows_and_old_mac_line_endings_are_sent_as_python_reads_them(running, harness, tmp_path):
    (tmp_path / "crlf.py").write_bytes(b"x = 1\r\ns = '''a\r\nb'''\rprint(x)\r\n")
    running.exec_file(tmp_path / "crlf.py")
    assert sent_code(harness) == "x = 1\ns = '''a\nb'''\nprint(x)\n"


def test_a_symlink_is_followed(running, harness, tmp_path):
    (tmp_path / "real.py").write_text("y = 2")
    try:
        (tmp_path / "link.py").symlink_to(tmp_path / "real.py")
    except OSError as error:  # Windows without Developer Mode or admin rights cannot make symlinks
        pytest.skip(f"cannot create a symlink here: {error.strerror}")
    running.exec_file(tmp_path / "link.py")
    assert sent_code(harness) == "y = 2"


def test_a_missing_file_is_a_builtin_error_and_nothing_is_sent_or_started(running, harness, tmp_path):
    with pytest.raises(FileNotFoundError):
        running.exec_file(tmp_path / "nope.py")
    assert harness.api.calls == []


def test_a_directory_is_an_is_a_directory_error_and_nothing_is_sent(running, harness, tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "dir.py").mkdir()
    for target in (tmp_path / "pkg", tmp_path / "dir.py"):
        with pytest.raises(IsADirectoryError):
            running.exec_file(target)
    assert harness.api.calls == []


@pytest.mark.parametrize("name", ["data.json", "script", "script.txt", "script.py.bak"])
def test_only_py_files_are_run(running, harness, tmp_path, name):
    (tmp_path / name).write_text("print(1)")
    with pytest.raises(InvalidSourceFileError, match="use exec\\(\\)"):
        running.exec_file(tmp_path / name)
    assert harness.api.calls == []


@pytest.mark.parametrize("payload", ["é".encode("latin-1"), "print(1)".encode("utf-16")])
def test_a_file_that_is_not_utf8_is_refused_locally(running, harness, tmp_path, payload):
    (tmp_path / "a.py").write_bytes(payload)
    with pytest.raises(InvalidSourceFileError, match="not valid UTF-8"):
        running.exec_file(tmp_path / "a.py")
    assert harness.api.calls == []


def test_a_file_over_the_client_cap_is_refused_before_it_is_read_into_memory(running, harness, tmp_path, monkeypatch):
    monkeypatch.setattr(_client, "_MAX_SOURCE_BYTES", 10)
    (tmp_path / "big.py").write_text("x = 1\n" * 5)
    with pytest.raises(InvalidSourceFileError, match="larger than"):
        running.exec_file(tmp_path / "big.py")
    (tmp_path / "ok.py").write_text("x = 1\n")
    running.exec_file(tmp_path / "ok.py")  # 6 bytes, under the cap
    assert harness.api.count(EXEC) == 1


def test_exec_file_passes_the_exec_options_through(running, harness, tmp_path):
    (tmp_path / "a.py").write_text("1")
    harness.api.routes[EXEC] = json_response(409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED"})
    with pytest.raises(ProjectNotRunningError):
        running.exec_file(tmp_path / "a.py", auto_start=False)
    assert harness.api.count(ENSURE) == 0


def test_exec_file_has_exactly_the_exec_parameters(running, tmp_path):
    (tmp_path / "a.py").write_text("1")
    with pytest.raises(TypeError):
        running.exec_file(tmp_path / "a.py", cpu=4)
    with pytest.raises(TypeError):
        running.exec_file(5)


def test_an_invalid_source_file_error_is_a_configuration_error():
    from byterun.errors import ConfigurationError
    assert issubclass(InvalidSourceFileError, ConfigurationError) and InvalidSourceFileError.code == "INVALID_SOURCE_FILE"


# --- request ids (spec G42)

import uuid  # noqa: E402


def echo(body, status=200):
    return lambda request: json_response(status, body, headers={"X-Request-Id": request.headers["x-request-id"]})


def test_every_request_carries_its_own_uuid(project, harness):
    harness.api.routes[STATUS] = json_response(200, {"status": "RUNNING"})
    project.status()
    project.status()
    ids = harness.api.ids_for(RESOLVE) + harness.api.ids_for(STATUS)
    assert len(ids) == 3 and len(set(ids)) == 3
    assert all(uuid.UUID(i) for i in ids)


def test_a_result_carries_the_id_that_was_sent(running, harness):
    result = running.exec("1")
    assert result.request_id == harness.api.ids_for(EXEC)[0]


def test_two_identical_calls_are_two_requests_with_different_ids(running, harness):
    running.exec("same code")
    running.exec("same code")
    first, second = harness.api.ids_for(EXEC)
    assert first != second


def test_each_attempt_of_a_retried_read_has_a_fresh_id_and_the_error_has_the_last(project, harness):
    harness.api.routes[STATUS] = json_response(503, {"error": "X"})
    with pytest.raises(ServiceError) as raised:
        project.status()
    ids = harness.api.ids_for(STATUS)
    assert len(ids) == 3 and len(set(ids)) == 3
    assert raised.value.request_id == ids[-1]


@pytest.mark.parametrize("status,body", [
    (409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED"}),
    (429, {"error": "EXECUTION_BUSY", "retryAfterSeconds": 5}),
    (502, {"error": "KERNEL_UNAVAILABLE"}),
    (413, {"error": "CODE_TOO_LARGE"}),
])
def test_an_exec_error_carries_the_request_id_and_says_it_in_its_text(running, harness, status, body):
    harness.api.routes[EXEC] = json_response(status, body)
    with pytest.raises(Exception) as raised:
        running.exec("1", auto_start=False)
    rid = harness.api.ids_for(EXEC)[-1]  # of the last attempt, where it is retried
    assert raised.value.request_id == rid
    assert f"request_id={rid}" in str(raised.value) and f"code={raised.value.code}" in str(raised.value)
    assert KEY not in str(raised.value)


def test_a_lost_answer_still_hands_over_the_id(running, harness):
    harness.api.routes[EXEC] = httpx.ReadTimeout("slow")
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        running.exec("1")
    assert raised.value.request_id == harness.api.ids_for(EXEC)[-1]
    assert raised.value.execution_id is None  # only when the server returned one


def test_a_request_that_never_left_has_the_id_too(running, harness):
    harness.api.routes[EXEC] = httpx.ConnectError("refused")
    with pytest.raises(ConnectionFailedError) as raised:
        running.exec("1")
    assert raised.value.request_id == harness.api.ids_for(EXEC)[-1]


def test_an_answer_that_echoes_our_id_is_accepted(running, harness):
    harness.api.routes[EXEC] = echo(COMPLETED)
    assert running.exec("1").ok


def test_an_answer_for_another_request_is_never_read_as_this_result(running, harness):
    harness.api.routes[EXEC] = json_response(200, COMPLETED, headers={"X-Request-Id": "someone-elses"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        running.exec("1")
    assert raised.value.reason == "bad_response"
    assert raised.value.request_id == harness.api.ids_for(EXEC)[0]


def test_an_answer_with_no_echoed_id_is_still_accepted(running, harness):
    assert running.exec("1").ok  # COMPLETED is sent without the header


def test_errors_without_a_request_id_print_just_the_message():
    from byterun.errors import ByteRunError
    assert str(ByteRunError("plain")) == "plain"
