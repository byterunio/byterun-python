"""Project.cancel(), CancelResult and exec(idempotency_key=) (spec E.3 "Cancelling a run", E80-E105, Dec-26)."""

import math
import threading

import httpx
import pytest

from byterun import ByteRun, CancelResult
from byterun.errors import (
    AuthenticationError, ConnectionFailedError, ExecutionBusyError, ExecutionOutcomeUnknownError, InvalidRequestError,
    NotFoundError, PermissionDeniedError, ProtocolError, RateLimitedError, ServiceError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
EID = "exe_abcdefghijklmnopqrstuvwxyz"
RESOLVE = "POST /api/agent/projects/resolve"
ENSURE = f"POST /api/projects/{PID}/ensure-running"
EXEC = f"POST /api/projects/{PID}/exec"
GET = f"GET /api/projects/{PID}/exec/{EID}"
BY_ID = f"POST /api/projects/{PID}/exec/{EID}/cancel"
BY_KEY = f"POST /api/projects/{PID}/exec/cancel"
CALLER_KEY = "task-42.retry_1"

RESOLVED = {"id": PID, "name": "Analysis", "slug": "analysis", "status": "RUNNING", "created": False}
READY = {"projectId": PID, "status": "RUNNING", "ready": True, "retryAfterSeconds": None}
REQUESTED = {"executionId": EID, "status": "RUNNING", "cancelRequested": True}
CANCELLED = {"executionId": EID, "status": "CANCELLED", "stdout": "partial\n", "stderr": "", "outputs": [],
             "error": {"code": "PYTHON_EXCEPTION", "name": "KeyboardInterrupt", "value": "", "traceback": []}}
NOT_SENT = {"executionId": EID, "status": "CANCELLED", "dispatched": False}
MARKER = {"status": "CANCELLED", "dispatched": False, "matched": False}
COMPLETED = {"executionId": EID, "status": "COMPLETED", "stdout": "ok\n", "stderr": "", "outputs": []}
EXPIRED = {"error": "EXECUTION_EXPIRED", "message": "gone", "executionId": EID, "status": "FAILED", "reason": "expired"}


@pytest.fixture
def project(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    harness.api.routes[ENSURE] = json_response(200, READY)
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


def sent_to_cancel(harness):
    return harness.api.count(BY_ID) + harness.api.count(BY_KEY)


# -- E80, E81: arguments are checked before anything is sent


@pytest.mark.parametrize("kwargs", [{}, {"execution_id": EID, "idempotency_key": "k"}])
def test_exactly_one_way_to_name_the_run(project, harness, kwargs):
    with pytest.raises(ValueError):
        project.cancel(**kwargs)
    assert sent_to_cancel(harness) == 0


@pytest.mark.parametrize("kwargs", [{"execution_id": 7}, {"idempotency_key": b"k"}, {"execution_id": EID, "wait": "5"}])
def test_wrong_types_are_type_errors(project, harness, kwargs):
    with pytest.raises(TypeError):
        project.cancel(**kwargs)
    assert sent_to_cancel(harness) == 0


@pytest.mark.parametrize("kwargs", [
    {"execution_id": "exe_short"}, {"execution_id": "exe_ABCDEFGHIJKLMNOPQRSTUVWXYZ"}, {"execution_id": EID + "/x"},
    {"idempotency_key": ""}, {"idempotency_key": "k" * 65}, {"idempotency_key": "has space"},
    {"idempotency_key": "srv_mine"}, {"execution_id": EID, "wait": -1}, {"execution_id": EID, "wait": math.nan},
    {"execution_id": EID, "wait": math.inf},
])
def test_bad_shapes_are_value_errors(project, harness, kwargs):
    with pytest.raises(ValueError):
        project.cancel(**kwargs)
    assert sent_to_cancel(harness) == 0


def test_a_bool_wait_is_refused(project, harness):
    with pytest.raises(TypeError):
        project.cancel(EID, wait=True)


def test_the_message_never_repeats_a_bad_key(project):
    with pytest.raises(ValueError) as refused:
        project.cancel(idempotency_key="srv_secret-ish")
    assert "srv_secret-ish" not in str(refused.value)


def test_a_64_character_key_is_fine(project, harness):
    harness.api.routes[BY_KEY] = json_response(200, CANCELLED)
    assert project.cancel(idempotency_key="a" * 64, wait=0).cancelled


# -- E82, E97: cancel a running run, then wait for it to end


def test_cancel_by_id_waits_for_the_run_to_end(project, harness):
    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    harness.api.routes[GET] = json_response(200, CANCELLED)
    result = project.cancel(EID)
    assert (result.status, result.finished, result.cancelled, result.dispatched, result.matched) == \
        ("CANCELLED", True, True, True, True)
    assert result.execution_id == EID
    assert harness.api.count(BY_ID) == 1 and harness.api.count(GET) == 1


def test_cancel_by_key_sends_the_key_in_the_header(project, harness):
    harness.api.routes[BY_KEY] = json_response(202, REQUESTED)
    harness.api.routes[GET] = json_response(200, CANCELLED)
    assert project.cancel(idempotency_key=CALLER_KEY).cancelled
    assert harness.api.keys_for(BY_KEY) == [CALLER_KEY]


def test_the_status_read_asks_the_server_to_hold_for_the_time_left(project, harness):
    seen = []

    def read(request):
        seen.append(request.url.params["waitSeconds"])
        return httpx.Response(200, json=CANCELLED)

    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    harness.api.routes[GET] = read
    project.cancel(EID, wait=3)
    assert seen == ["3"]


def test_wait_zero_is_one_request_and_no_polling(project, harness):
    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    result = project.cancel(EID, wait=0)
    assert (result.status, result.finished) == ("RUNNING", False)
    assert harness.api.paths().count(GET) == 0 and harness.clock.sleeps == []


# -- E84, E86, E87, E88: finished, long gone, unknown, repeated


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED", "LOST"])
def test_a_finished_run_reports_its_real_status_and_is_not_polled(project, harness, status):
    harness.api.routes[BY_ID] = json_response(200, {"executionId": EID, "status": status})
    result = project.cancel(EID)
    assert (result.status, result.finished, result.cancelled) == (status, True, status == "CANCELLED")
    assert harness.api.count(GET) == 0


def test_a_result_past_its_retention_is_a_result_not_an_error(project, harness):
    harness.api.routes[BY_ID] = json_response(410, EXPIRED)
    result = project.cancel(EID)
    assert (result.status, result.finished) == ("FAILED", True)


def test_an_unknown_run_is_not_found(project, harness):
    harness.api.routes[BY_ID] = json_response(404, {"error": "EXECUTION_NOT_FOUND", "message": "no such execution"})
    with pytest.raises(NotFoundError):
        project.cancel(EID)
    assert harness.api.count(BY_ID) == 1


def test_cancelling_twice_raises_nothing(project, harness):
    harness.api.routes[BY_ID] = [json_response(202, REQUESTED), json_response(200, CANCELLED)]
    harness.api.routes[GET] = json_response(200, CANCELLED)
    assert project.cancel(EID).cancelled
    assert project.cancel(EID).cancelled


def test_polling_never_sends_the_cancel_again(project, harness):
    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    harness.api.routes[GET] = json_response(202, REQUESTED)
    project.cancel(EID, wait=5)
    assert harness.api.count(BY_ID) == 1 and harness.api.count(GET) > 1


# -- E91, E92: a key with no run of yours behind it


def test_a_key_with_no_run_is_not_matched_even_though_the_body_says_cancelled(project, harness):
    harness.api.routes[BY_KEY] = json_response(200, MARKER)
    result = project.cancel(idempotency_key=CALLER_KEY)
    assert (result.matched, result.status, result.cancelled, result.finished) == (False, None, False, False)
    assert harness.api.count(GET) == 0


def test_an_absent_matched_field_means_a_real_run(project, harness):
    harness.api.routes[BY_KEY] = json_response(200, CANCELLED)
    assert project.cancel(idempotency_key=CALLER_KEY).matched


def test_a_run_cancelled_before_it_was_sent_is_still_matched(project, harness):
    harness.api.routes[BY_KEY] = json_response(200, NOT_SENT)
    result = project.cancel(idempotency_key=CALLER_KEY)
    assert (result.matched, result.cancelled, result.dispatched) == (True, True, False)


def test_exec_under_a_spent_key_returns_cancelled(project, harness):
    harness.api.routes[EXEC] = json_response(200, NOT_SENT)
    result = project.exec("never()", idempotency_key=CALLER_KEY)
    assert (result.status, result.ok) == ("CANCELLED", False)


# -- E83, E96: what the waiting exec() sees


def test_the_waiting_exec_returns_cancelled_with_partial_output(project, harness):
    harness.api.routes[EXEC] = json_response(202, {"executionId": EID, "status": "RUNNING"})
    harness.api.routes[GET] = json_response(200, CANCELLED)
    result = project.exec("import time; time.sleep(300)")
    assert (result.status, result.ok, result.stdout, result.error.name) == \
        ("CANCELLED", False, "partial\n", "KeyboardInterrupt")


# -- E95, E100: still running after the wait; a status read that fails


def test_code_that_ignores_the_interrupt_is_still_running_after_the_wait(project, harness):
    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    harness.api.routes[GET] = json_response(202, REQUESTED)
    result = project.cancel(EID, wait=5)
    assert (result.status, result.finished) == ("RUNNING", False)
    assert harness.clock.now <= 5.0


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("slow"), httpx.ConnectError("down"), json_response(502, {"error": "BAD_GATEWAY"}),
    json_response(404, {"error": "EXECUTION_NOT_FOUND"}),
])
def test_a_failed_status_read_after_an_accepted_cancel_returns_running(project, harness, failure):
    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    harness.api.routes[GET] = failure
    result = project.cancel(EID)
    assert (result.status, result.finished) == ("RUNNING", False)


# -- E99: the cancel request itself fails


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_busy_and_gateway_answers_are_retried_honouring_retry_after(project, harness, status):
    harness.api.routes[BY_ID] = [json_response(status, {"error": "X"}, headers={"Retry-After": "4"}),
                                 json_response(200, CANCELLED)]
    assert project.cancel(EID).cancelled
    assert harness.api.count(BY_ID) == 2 and harness.clock.sleeps[0] == 4.0


def test_three_gateway_errors_say_the_cancel_is_not_confirmed(project, harness):
    harness.api.routes[BY_ID] = httpx.Response(502, text="<html>bad gateway</html>")
    with pytest.raises(ServiceError) as failed:
        project.cancel(EID)
    assert "not confirmed" in str(failed.value) and harness.api.count(BY_ID) == 3


def test_three_rate_limits_raise_rate_limited(project, harness):
    harness.api.routes[BY_ID] = json_response(429, {"error": "RATE_LIMITED"}, headers={"Retry-After": "2"})
    with pytest.raises(RateLimitedError) as failed:
        project.cancel(EID)
    assert "not confirmed" in str(failed.value) and failed.value.retry_after_seconds == 2.0


def test_an_unreachable_server_raises_connection_failed(project, harness):
    harness.api.routes[BY_ID] = httpx.ConnectError("refused")
    with pytest.raises(ConnectionFailedError) as failed:
        project.cancel(EID)
    assert "not confirmed" in str(failed.value) and harness.api.count(BY_ID) == 3


def test_a_lost_answer_is_retried_then_a_service_error_never_an_unknown_outcome(project, harness):
    harness.api.routes[BY_ID] = httpx.ReadTimeout("no answer")
    with pytest.raises(ServiceError) as failed:
        project.cancel(EID)
    assert not isinstance(failed.value, ExecutionOutcomeUnknownError)
    assert harness.api.count(BY_ID) == 3


def test_a_body_that_is_not_a_run_is_a_protocol_error(project, harness):
    harness.api.routes[BY_ID] = json_response(200, {"hello": "world"})
    with pytest.raises(ProtocolError):
        project.cancel(EID)


# -- E101: credentials and permissions


def test_a_revoked_key_is_an_authentication_error(project, harness):
    harness.api.routes[BY_ID] = json_response(401, {"error": "API_KEY_REVOKED", "message": "revoked"})
    with pytest.raises(AuthenticationError) as failed:
        project.cancel(EID)
    assert failed.value.reason == "revoked"


def test_a_redirect_to_sign_in_is_an_authentication_error_and_is_not_followed(project, harness):
    harness.api.routes[BY_ID] = httpx.Response(302, headers={"Location": "https://byterun.io/login"})
    with pytest.raises(AuthenticationError) as failed:
        project.cancel(EID)
    assert failed.value.reason == "redirected"
    assert harness.api.count(BY_ID) == 1


def test_a_key_without_exec_is_permission_denied(project, harness):
    harness.api.routes[BY_ID] = json_response(403, {"error": "FORBIDDEN", "missing_scope": "exec"})
    with pytest.raises(PermissionDeniedError) as failed:
        project.cancel(EID)
    assert failed.value.missing_scope == "exec"


def test_a_malformed_key_the_server_refuses_is_invalid_request(project, harness):
    harness.api.routes[BY_KEY] = json_response(400, {"error": "INVALID_IDEMPOTENCY_KEY", "message": "bad key"})
    with pytest.raises(InvalidRequestError):
        project.cancel(idempotency_key=CALLER_KEY)


def test_cancel_never_starts_the_project(project, harness):
    harness.api.routes[BY_ID] = json_response(200, CANCELLED)
    before = harness.api.count(ENSURE)
    project.cancel(EID)
    assert harness.api.count(ENSURE) == before


# -- E89: exec with the caller's key


def test_exec_submits_and_retries_under_the_callers_key(project, harness):
    harness.api.routes[EXEC] = [json_response(503, {"error": "UNAVAILABLE"}), json_response(200, COMPLETED)]
    project.exec("1", idempotency_key=CALLER_KEY)
    assert harness.api.keys_for(EXEC) == [CALLER_KEY, CALLER_KEY]


def test_an_unknown_outcome_carries_the_callers_key(project, harness):
    harness.api.routes[EXEC] = httpx.ReadTimeout("lost")
    with pytest.raises(ExecutionOutcomeUnknownError) as unknown:
        project.exec("1", idempotency_key=CALLER_KEY)
    assert unknown.value.idempotency_key == CALLER_KEY


@pytest.mark.parametrize("bad", ["", "srv_x", "k" * 65, "a/b"])
def test_exec_refuses_a_bad_key_before_starting_anything(project, harness, bad):
    before = len(harness.api.calls)
    with pytest.raises(ValueError):
        project.exec("1", idempotency_key=bad)
    assert len(harness.api.calls) == before


def test_exec_file_refuses_a_bad_key_before_reading_the_file(project, tmp_path):
    with pytest.raises(ValueError):
        project.exec_file(tmp_path / "missing.py", idempotency_key="srv_x")


def test_a_replayed_key_with_other_code_is_invalid_request(project, harness):
    harness.api.routes[EXEC] = json_response(422, {"error": "IDEMPOTENCY_KEY_REUSED", "message": "other code"})
    with pytest.raises(InvalidRequestError):
        project.exec("2", idempotency_key=CALLER_KEY)


# -- E98: the next exec right after a cancel


def test_one_busy_answer_after_a_cancel_says_the_code_did_not_run(project, harness):
    harness.api.routes[EXEC] = json_response(429, {"error": "EXECUTION_BUSY", "retryAfterSeconds": 1})
    with pytest.raises(ExecutionBusyError) as busy:
        project.exec("1")
    assert busy.value.retry_after_seconds == 1.0


# -- E103: from another thread while exec() waits


def test_cancel_from_another_thread_while_exec_waits(project, harness):
    cancelled = threading.Event()

    def hold_until_cancelled(request):
        assert cancelled.wait(5), "the cancel never arrived"
        return httpx.Response(200, json=CANCELLED)

    def cancel(request):
        cancelled.set()
        return httpx.Response(202, json=REQUESTED)

    harness.api.routes[EXEC] = hold_until_cancelled
    harness.api.routes[BY_KEY] = cancel
    harness.api.routes[GET] = json_response(200, CANCELLED)
    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(result=project.exec("loop()", idempotency_key=CALLER_KEY)))
    worker.start()
    answer = project.cancel(idempotency_key=CALLER_KEY)
    worker.join(5)
    assert answer.cancelled and outcome["result"].status == "CANCELLED"


# -- E104: Ctrl-C


def ctrl_c(request):
    raise KeyboardInterrupt


def test_ctrl_c_cancels_once_under_the_callers_key_and_reraises(project, harness):
    harness.api.routes[EXEC] = ctrl_c
    harness.api.routes[BY_KEY] = json_response(202, REQUESTED)
    with pytest.raises(KeyboardInterrupt) as interrupt:
        project.exec("loop()", idempotency_key=CALLER_KEY)
    assert harness.api.keys_for(BY_KEY) == [CALLER_KEY]
    assert harness.api.count(GET) == 0
    assert any(CALLER_KEY in note for note in getattr(interrupt.value, "__notes__", [CALLER_KEY]))


def test_ctrl_c_during_cancel_raises_at_once(project, harness):
    harness.api.routes[BY_ID] = ctrl_c
    with pytest.raises(KeyboardInterrupt):
        project.cancel(EID)
    assert harness.api.count(BY_ID) == 1


# -- E105: nothing sensitive is shown


def test_errors_and_the_result_never_show_the_api_key_code_or_output(project, harness, caplog):
    harness.api.routes[BY_KEY] = [json_response(200, CANCELLED), json_response(401, {"error": "API_KEY_REVOKED"})]
    result = project.cancel(idempotency_key=CALLER_KEY)
    with pytest.raises(AuthenticationError) as failed:
        project.cancel(idempotency_key=CALLER_KEY)
    shown = repr(result) + str(failed.value) + repr(failed.value) + caplog.text
    for secret in (KEY, "partial", CALLER_KEY):
        assert secret not in shown


def test_cancel_result_is_frozen():
    result = CancelResult("CANCELLED", EID, True, True, None)
    with pytest.raises(Exception):
        result.status = "RUNNING"


def test_ctrl_c_before_the_run_arrived_says_the_key_is_spent(project, harness):
    harness.api.routes[EXEC] = ctrl_c
    harness.api.routes[BY_KEY] = json_response(200, MARKER)
    with pytest.raises(KeyboardInterrupt) as interrupt:
        project.exec("loop()", idempotency_key=CALLER_KEY)
    notes = " ".join(getattr(interrupt.value, "__notes__", []))
    if hasattr(interrupt.value, "add_note"):
        assert "no run was found" in notes and "spent" in notes and "cancel requested" not in notes


# -- wait bounds the waiting


def test_a_status_read_never_holds_past_the_wait(project, harness):
    timeouts = []

    def read(request):
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=CANCELLED)

    harness.api.routes[BY_ID] = json_response(202, REQUESTED)
    harness.api.routes[GET] = read
    project.cancel(EID, wait=5)
    assert timeouts == [7.0]


def test_a_huge_retry_after_is_capped(project, harness):
    harness.api.routes[BY_ID] = [json_response(429, {"error": "RATE_LIMITED"}, headers={"Retry-After": "60"}),
                                 json_response(200, CANCELLED)]
    project.cancel(EID, wait=0)
    assert harness.clock.sleeps == [10.0]
