"""cancel() against answers recorded from prod (notebook-saas-be#1102): if the backend's bodies change shape, this fails."""

import json
from pathlib import Path

import httpx
import pytest

from byterun import ByteRun
from byterun.errors import AuthenticationError, NotFoundError, PermissionDeniedError

from conftest import KEY, json_response

RECORDED = json.loads((Path(__file__).parent / "data" / "cancel_prod_answers.json").read_text(encoding="utf-8"))["answers"]
PID = "11111111-1111-1111-1111-111111111111"
EID = "exe_abcdefghijklmnopqrstuvwxyz"
BY_ID = f"POST /api/projects/{PID}/exec/{EID}/cancel"
BY_KEY = f"POST /api/projects/{PID}/exec/cancel"
RUNNING_ID = RECORDED["cancel_running"]["body"]["executionId"]  # the status read follows the id the server named
GET = f"GET /api/projects/{PID}/exec/{RUNNING_ID}"


def replay(name):
    answer = RECORDED[name]
    return httpx.Response(answer["status"], headers=answer["headers"],
                          content=json.dumps(answer["body"]).encode() if answer["body"] is not None else b"")


@pytest.fixture
def project(harness):
    harness.api.routes["POST /api/agent/projects/resolve"] = json_response(
        200, {"id": PID, "name": "p", "slug": "p", "status": "RUNNING", "created": False})
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


def test_a_running_run_is_accepted_then_read_until_final(project, harness):
    harness.api.routes[BY_ID] = replay("cancel_running")
    harness.api.routes[GET] = replay("cancel_finished")
    result = project.cancel(EID)
    assert (result.status, result.finished, result.matched) == ("COMPLETED", True, True)
    assert harness.api.count(GET) == 1


def test_a_finished_run(project, harness):
    harness.api.routes[BY_ID] = replay("cancel_finished")
    result = project.cancel(EID)
    assert (result.status, result.dispatched, result.matched) == ("COMPLETED", True, True)


def test_the_marker_left_for_a_key_with_no_run(project, harness):
    harness.api.routes[BY_KEY] = replay("cancel_marker")
    result = project.cancel(idempotency_key="never-submitted")
    assert (result.matched, result.status, result.cancelled, result.dispatched) == (False, None, False, False)


@pytest.mark.parametrize("name, error", [
    ("cancel_not_found", NotFoundError), ("cancel_403", PermissionDeniedError),
    ("cancel_403_other_user", PermissionDeniedError), ("cancel_401_revoked", AuthenticationError),
    ("cancel_401_garbage", AuthenticationError), ("status_read_no_credential", AuthenticationError),
])
def test_refusals_map_to_the_right_error(project, harness, name, error):
    harness.api.routes[BY_ID] = replay(name)
    with pytest.raises(error):
        project.cancel(EID)
