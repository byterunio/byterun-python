"""The SDK against the backend's golden answers (be#1051).

`data/contract/` is copied from notebook-saas-be `src/test/resources/contract/` (the backend's own contract tests
pin these bodies), for the routes the SDK calls. Every answer must become a result or a typed error, never a
ProtocolError, and unknown fields, status values and error codes must not break the client.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from byterun import ByteRun
from byterun.errors import (
    ByteRunError, ExecutionBusyError, ExecutionExpiredError, ExecutionOutcomeUnknownError, InvalidRequestError,
    NotFoundError, PermissionDeniedError, ProjectNotRunningError, ProtocolError,
)

from conftest import KEY, json_response

FIXTURES = Path(__file__).parent / "data" / "contract"
PID = "00000000-0000-4000-8000-000000000001"
RESOLVE = "POST /api/agent/projects/resolve"
ENSURE = f"POST /api/projects/{PID}/ensure-running"
EXEC = f"POST /api/projects/{PID}/exec"
STATUS = f"GET /api/projects/{PID}"


def fixture(name, change=None):
    body = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return change(body) if change else body


def status_of(name):
    return int(next(part for part in name.split(".") if part.isdigit()))   # exec.post.409.json -> 409


def answer(name, change=None):
    return json_response(status_of(name), fixture(name, change))


def exec_poll_route():
    # A 202 names the run it started; the client then reads that run.
    running_id = fixture("exec.post.202.running.json")["executionId"]
    return f"GET /api/projects/{PID}/exec/{running_id}"


@pytest.fixture
def project(harness):
    harness.api.routes[RESOLVE] = json_response(
        200, {"id": PID, "name": "p", "slug": "p", "status": "RUNNING", "created": False})
    harness.api.routes[ENSURE] = answer("ensure-running.post.200.json")
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


EXEC_ANSWERS = {
    "exec.post.200.completed.json": "COMPLETED",
    "exec.post.200.failed.json": "FAILED",
    "exec.post.200.outputs.json": "COMPLETED",
    "exec.post.200.replay.json": "COMPLETED",
    "exec.post.200.timed-out.json": "TIMED_OUT",
    "exec.post.400.json": InvalidRequestError,
    "exec.post.400.invalid-key.json": InvalidRequestError,
    "exec.post.403.json": PermissionDeniedError,
    "exec.post.409.json": ProjectNotRunningError,
    "exec.post.410.expired.json": ExecutionExpiredError,
    "exec.post.413.json": InvalidRequestError,
    "exec.post.415.json": InvalidRequestError,
    "exec.post.422.key-reused.json": InvalidRequestError,
    "exec.post.429.busy.json": ExecutionBusyError,
    "exec.post.502.protocol.json": ExecutionOutcomeUnknownError,
    "exec.post.502.unavailable.json": ExecutionOutcomeUnknownError,
    "exec.post.503.not-ready.json": ProjectNotRunningError,
}

POLL_ANSWERS = {
    "exec.get.200.completed.json": "COMPLETED",
    "exec.get.200.failed.json": "FAILED",
    "exec.get.200.cancelled.json": "CANCELLED",
    "exec.get.200.timed-out.json": "TIMED_OUT",
    "exec.get.200.lost.json": ExecutionOutcomeUnknownError,
    "exec.get.200.unavailable.json": ExecutionExpiredError,
}


def expect(outcome, call):
    if isinstance(outcome, str):
        assert call().status == outcome
    else:
        with pytest.raises(outcome) as raised:
            call()
        assert not isinstance(raised.value, ProtocolError)


def test_every_exec_answer_the_backend_pins_is_covered():
    pinned = {f.name for f in FIXTURES.glob("exec.post.*.json")} - {"exec.post.202.running.json"}
    assert pinned == set(EXEC_ANSWERS), "a new exec answer needs a row here"
    assert {f.name for f in FIXTURES.glob("exec.get.200.*.json")} == set(POLL_ANSWERS)


@pytest.mark.parametrize("name", sorted(EXEC_ANSWERS))
def test_each_exec_answer_is_a_result_or_a_typed_error(project, harness, name):
    harness.api.routes[EXEC] = answer(name)
    expect(EXEC_ANSWERS[name], lambda: project.exec("print(1)"))


@pytest.mark.parametrize("name", sorted(POLL_ANSWERS))
def test_a_run_still_going_is_read_until_its_answer(project, harness, name):
    harness.api.routes[EXEC] = answer("exec.post.202.running.json")
    harness.api.routes[exec_poll_route()] = answer(name)
    expect(POLL_ANSWERS[name], lambda: project.exec("print(1)"))


def test_a_failed_run_keeps_the_exception(project, harness):
    harness.api.routes[EXEC] = answer("exec.post.200.failed.json")
    pinned = fixture("exec.post.200.failed.json")["error"]
    assert project.exec("print(1)").error.name == pinned["name"]


def test_an_unknown_field_is_ignored(project, harness):
    harness.api.routes[EXEC] = answer("exec.post.200.completed.json", lambda b: {**b, "addedLater": {"x": 1}})
    assert project.exec("print(1)").status == "COMPLETED"


def test_an_unknown_status_comes_through_by_name(project, harness):
    harness.api.routes[EXEC] = answer("exec.post.200.completed.json", lambda b: {**b, "status": "SOMETHING_NEW"})
    assert project.exec("print(1)").status == "SOMETHING_NEW"


@pytest.mark.parametrize("name,typed", [
    ("exec.post.400.json", InvalidRequestError),
    ("exec.post.409.json", ByteRunError),
])
def test_an_unknown_error_code_is_still_a_typed_error_that_keeps_the_code(project, harness, name, typed):
    harness.api.routes[EXEC] = answer(name, lambda b: {**b, "error": "SOMETHING_NEW"})
    with pytest.raises(typed) as raised:
        project.exec("print(1)")
    assert raised.value.code == "SOMETHING_NEW" and not isinstance(raised.value, ProtocolError)


def test_the_project_answer_gives_its_status(project, harness):
    harness.api.routes[STATUS] = answer("get.200.json")
    assert project.status()


def test_start_follows_a_project_that_is_still_booting(project, harness):
    harness.api.routes[ENSURE] = answer("ensure-running.post.202.json")
    # The pinned project answer is a project still provisioning; the same shape, once it is up.
    harness.api.routes[STATUS] = [answer("get.200.json"), answer("get.200.json", lambda b: {**b, "status": "RUNNING"})]
    assert project.start() == "READY"


def test_a_project_that_is_gone_is_not_found(project, harness):
    harness.api.routes[STATUS] = answer("project-not-found.404.json")
    with pytest.raises(NotFoundError):
        project.status()


def test_the_connection_list_is_read(project, harness):
    harness.api.routes[f"GET /api/projects/{PID}/data-connections"] = answer("list.get.200.json")
    assert [c.name for c in project.connections()] == [c["name"] for c in fixture("list.get.200.json")]


@pytest.mark.parametrize("name", ["run.post.200.json", "run.post.200.failed.json", "run.post.409.json"])
def test_each_sql_answer_is_a_result_or_a_typed_error(project, harness, name):
    harness.api.routes[f"POST /api/projects/{PID}/sql"] = answer(name)
    try:
        result = project.sql("warehouse", "select 1")
    except ByteRunError as error:
        assert not isinstance(error, ProtocolError) and status_of(name) != 200
    else:
        assert result.columns is not None
