"""exec() as submit, then poll, with one idempotency key per call (spec sdk-exec-durable, section 9)."""

import logging
import uuid

import httpx
import pytest

from byterun import ByteRun
from byterun.errors import (
    AuthenticationError, ConnectionFailedError, ExecutionBusyError, ExecutionExpiredError, ExecutionOutcomeUnknownError,
    InvalidRequestError, NotFoundError, ProjectNotRunningError, ProtocolError, RateLimitedError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
EID = "exe_abcdefghijklmnopqrstuvwxyz"
RESOLVE = "POST /api/agent/projects/resolve"
ENSURE = f"POST /api/projects/{PID}/ensure-running"
EXEC = f"POST /api/projects/{PID}/exec"
GET = f"GET /api/projects/{PID}/exec/{EID}"
CANCEL = f"POST /api/projects/{PID}/exec/cancel"

RESOLVED = {"id": PID, "name": "Analysis", "slug": "analysis", "status": "RUNNING", "created": False}
RUNNING = {"projectId": PID, "status": "RUNNING", "ready": True, "retryAfterSeconds": None}
DONE = {
    "executionId": EID, "status": "COMPLETED", "executionCount": 3, "stdout": "ok\n", "stderr": "", "outputs": [],
    "error": None, "durationMs": 40, "truncation": {}, "kernelRestarted": False,
    "idempotentReplay": False, "idempotencyKey": "k", "idempotencyKeyGenerated": False,
}
ACCEPTED = {"executionId": EID, "status": "RUNNING", "startedAt": "2026-12-02T10:00:00Z", "retryAfterSeconds": 2}
H2 = {"Retry-After": "2"}


@pytest.fixture
def project(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    harness.api.routes[ENSURE] = json_response(200, RUNNING)
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


def test_a_fast_run_is_one_submit_with_a_uuid_key_and_a_wait(project, harness):
    harness.api.routes[EXEC] = json_response(200, DONE)
    assert project.exec("1").ok
    (key,) = harness.api.keys_for(EXEC)
    assert str(uuid.UUID(key)) == key
    assert harness.api.body_for(EXEC)[0]["waitSeconds"] == 20


def test_each_call_gets_its_own_key(project, harness):
    harness.api.routes[EXEC] = json_response(200, DONE)
    project.exec("1")
    project.exec("1")
    first, second = harness.api.keys_for(EXEC)
    assert first != second


def test_a_202_is_polled_until_the_run_finishes(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED, headers=H2)
    harness.api.routes[GET] = [json_response(202, ACCEPTED, headers=H2), json_response(200, DONE)]
    result = project.exec("slow()")
    assert result.ok and result.execution_id == EID
    assert harness.api.count(EXEC) == 1 and harness.api.count(GET) == 2
    assert harness.clock.sleeps == [2.0, 2.0]


def test_the_poll_asks_the_server_to_wait(project, harness):
    seen = []

    def poll(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=DONE)

    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = poll
    project.exec("slow()")
    assert seen == [f"https://api.byterun.io/api/projects/{PID}/exec/{EID}?waitSeconds=25"]


def test_a_cancelled_run_is_a_result_that_is_not_ok(project, harness):
    harness.api.routes[EXEC] = json_response(200, {**DONE, "status": "CANCELLED", "stdout": "partial\n"})
    result = project.exec("1")
    assert result.status == "CANCELLED" and not result.ok and result.stdout == "partial\n"


def test_the_cancel_marker_answer_is_a_result_with_empty_output(project, harness):
    harness.api.routes[EXEC] = json_response(200, {"executionId": EID, "status": "CANCELLED", "dispatched": False})
    result = project.exec("1")
    assert result.status == "CANCELLED" and result.stdout == "" and not result.ok


# --- retries are safe because the key repeats

@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_gateway_error_on_submit_is_retried_with_the_same_key(project, harness, status):
    harness.api.routes[EXEC] = [json_response(status, {"error": "SERVICE"}), json_response(200, DONE)]
    assert project.exec("1").ok
    assert harness.api.count(EXEC) == 2 and len(set(harness.api.keys_for(EXEC))) == 1
    assert harness.clock.sleeps == [1.0]


def test_a_rate_limit_is_retried_honouring_retry_after_then_raised(project, harness):
    harness.api.routes[EXEC] = json_response(429, {"error": "RATE_LIMITED"}, headers={"Retry-After": "7"})
    with pytest.raises(RateLimitedError):
        project.exec("1")
    assert harness.api.count(EXEC) == 3 and harness.clock.sleeps == [7.0, 7.0]


def test_a_lost_answer_on_submit_then_an_answer_returns_the_stored_run(project, harness):
    harness.api.routes[EXEC] = [httpx.ReadTimeout("slow"), json_response(200, {**DONE, "idempotentReplay": True})]
    assert project.exec("1").ok
    assert len(set(harness.api.keys_for(EXEC))) == 1


def test_a_connection_that_never_opens_is_retried_then_connection_failed(project, harness):
    harness.api.routes[EXEC] = httpx.ConnectError("refused")
    with pytest.raises(ConnectionFailedError):
        project.exec("1")
    assert harness.api.count(EXEC) == 3


def test_busy_is_never_retried(project, harness):
    harness.api.routes[EXEC] = json_response(429, {"error": "EXECUTION_BUSY"}, headers={"Retry-After": "5"})
    with pytest.raises(ExecutionBusyError):
        project.exec("1")
    assert harness.api.count(EXEC) == 1


def test_not_ready_resubmits_once_with_the_same_key(project, harness):
    not_ready = json_response(503, {"error": "KERNEL_NOT_READY", "dispatched": False}, headers={"Retry-After": "4"})
    harness.api.routes[EXEC] = [not_ready, json_response(200, DONE)]
    assert project.exec("1").ok
    assert harness.api.count(EXEC) == 2 and len(set(harness.api.keys_for(EXEC))) == 1
    assert harness.clock.sleeps == [4.0]


def test_project_stopped_between_start_and_run_restarts_with_the_same_key(project, harness):
    harness.api.routes[EXEC] = [json_response(409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED"}), json_response(200, DONE)]
    assert project.exec("1").ok
    assert len(set(harness.api.keys_for(EXEC))) == 1
    assert harness.api.count(ENSURE) == 2


def test_a_reused_key_is_an_invalid_request(project, harness):
    harness.api.routes[EXEC] = json_response(422, {"error": "IDEMPOTENCY_KEY_REUSED", "message": "other code"})
    with pytest.raises(InvalidRequestError) as raised:
        project.exec("1")
    assert raised.value.code == "IDEMPOTENCY_KEY_REUSED"


# --- polling failures

def test_a_poll_that_loses_its_answer_is_retried(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = [httpx.ReadError("reset"), json_response(200, DONE)]
    assert project.exec("slow()").ok
    assert harness.api.count(EXEC) == 1  # a poll never resubmits


def test_a_poll_that_keeps_failing_is_unknown_and_names_the_execution(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = httpx.ReadTimeout("slow")
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()")
    assert (raised.value.reason, raised.value.execution_id) == ("response_timeout", EID)
    assert EID in str(raised.value)


def test_a_poll_5xx_names_the_execution(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(503, {"error": "SERVICE"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()")
    assert raised.value.execution_id == EID


# An accepted run exists on the server, so no failure to read its result may say "did not run".

def _accepted_then(harness, answer):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = answer


@pytest.mark.parametrize("answer,cause,status", [
    (httpx.ConnectError("down"), ConnectionFailedError, None),
    (json_response(429, {"error": "RATE_LIMITED"}), RateLimitedError, 429),
    (json_response(401, {"error": "API_KEY_EXPIRED"}), AuthenticationError, 401),
    (httpx.Response(403, text="<html>blocked</html>"), ProtocolError, 403),
])
def test_a_poll_failure_after_the_run_was_accepted_is_unknown_with_the_id_and_key(project, harness, answer, cause, status):
    _accepted_then(harness, answer)
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("charge_card()")
    error = raised.value
    assert error.reason == "poll_failed"
    assert error.execution_id == EID
    assert error.idempotency_key == harness.api.keys_for(EXEC)[0]
    assert isinstance(error.__cause__, cause)
    assert error.status_code == status
    assert EID in str(error)
    assert harness.api.count(EXEC) == 1  # never resubmitted


def test_a_poll_failure_keeps_the_original_reason_on_the_cause(project, harness):
    _accepted_then(harness, json_response(401, {"error": "API_KEY_EXPIRED"}))
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("charge_card()")
    assert raised.value.__cause__.reason == "expired"


@pytest.mark.parametrize("second,cause", [
    (httpx.ConnectError("down"), ConnectionFailedError),
    (json_response(429, {"error": "RATE_LIMITED"}), RateLimitedError),
])
def test_a_submit_whose_answer_was_lost_then_fails_is_unknown_with_the_key_only(project, harness, second, cause):
    harness.api.routes[EXEC] = [httpx.ReadTimeout("lost"), second]
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("charge_card()")
    error = raised.value
    assert error.reason == "submit_unconfirmed"
    assert error.execution_id is None
    assert error.idempotency_key == harness.api.keys_for(EXEC)[0]
    assert len(set(harness.api.keys_for(EXEC))) == 1  # every attempt used the same key
    assert isinstance(error.__cause__, cause)
    assert error.idempotency_key in str(error)


def test_a_connection_that_never_opened_is_still_a_definite_no(project, harness):
    harness.api.routes[EXEC] = httpx.ConnectError("down")
    with pytest.raises(ConnectionFailedError):
        project.exec("charge_card()")


def test_every_unknown_outcome_carries_the_key(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED, headers=H2)
    harness.api.routes[GET] = json_response(202, ACCEPTED, headers={"Retry-After": "30"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()", timeout=60)
    assert raised.value.idempotency_key == harness.api.keys_for(EXEC)[0]


def test_the_overall_deadline_ends_the_wait(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED, headers=H2)
    harness.api.routes[GET] = json_response(202, ACCEPTED, headers={"Retry-After": "30"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()", timeout=60)
    assert raised.value.reason == "response_timeout" and raised.value.execution_id == EID
    assert harness.clock.now >= 60 + 90  # timeout plus the slack, and no longer than a poll past it


def test_lost_is_unknown_and_never_resubmitted(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(200, {"executionId": EID, "status": "LOST", "lostReason": "lease_expired",
                                                  "message": "The backend restarted during this run"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()")
    assert (raised.value.reason, raised.value.execution_id) == ("lost", EID)
    assert harness.api.count(EXEC) == 1


def test_a_lost_answer_straight_from_submit_is_unknown_with_the_id(project, harness):
    harness.api.routes[EXEC] = json_response(200, {"executionId": EID, "status": "LOST", "message": "m"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("1")
    assert raised.value.reason == "lost" and raised.value.execution_id == EID


@pytest.mark.parametrize("reason", ["expired", "evicted"])
def test_a_410_is_an_expired_error_with_the_id_and_reason(project, harness, reason):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(410, {"error": "EXECUTION_EXPIRED", "message": "gone", "executionId": EID,
                                                  "status": "COMPLETED", "reason": reason})
    with pytest.raises(ExecutionExpiredError) as raised:
        project.exec("slow()")
    err = raised.value
    assert (err.reason, err.execution_id, err.final_status, err.code) == (reason, EID, "COMPLETED", "EXECUTION_EXPIRED")


def test_a_replayed_submit_that_is_gone_is_also_expired(project, harness):
    harness.api.routes[EXEC] = json_response(410, {"error": "EXECUTION_EXPIRED", "executionId": EID, "status": "COMPLETED", "reason": "expired"})
    with pytest.raises(ExecutionExpiredError):
        project.exec("1")


def test_a_finished_run_whose_result_was_not_stored_is_expired_not_unknown(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(200, {"executionId": EID, "status": "COMPLETED", "result": None,
                                                  "resultUnavailable": True, "reason": "result_store_failed"})
    with pytest.raises(ExecutionExpiredError) as raised:
        project.exec("slow()")
    assert raised.value.reason == "result_store_failed" and raised.value.final_status == "COMPLETED"


def test_a_poll_404_is_not_found(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(404, {"error": "EXECUTION_NOT_FOUND", "message": "no"})
    with pytest.raises(NotFoundError):
        project.exec("slow()")


def test_a_202_without_an_id_is_unknown(project, harness):
    harness.api.routes[EXEC] = json_response(202, {"status": "RUNNING"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("1")
    assert raised.value.reason == "bad_response"


# --- Ctrl-C

def shown(error, caplog):
    """What the user is told: the exception's notes (Python 3.11+) plus the logger warning (every version)."""
    return "\n".join(getattr(error, "__notes__", [])) + "\n" + caplog.text


def interrupt(request):
    raise KeyboardInterrupt


def test_ctrl_c_while_polling_cancels_by_key_then_reraises_with_a_note(project, harness, caplog):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = interrupt
    harness.api.routes[CANCEL] = json_response(202, {"executionId": EID, "status": "RUNNING", "cancelRequested": True})
    with caplog.at_level(logging.WARNING, logger="byterun"):
        with pytest.raises(KeyboardInterrupt) as raised:
            project.exec("slow()")
    (submit_key,) = set(harness.api.keys_for(EXEC))
    assert harness.api.keys_for(CANCEL) == [submit_key]
    assert harness.api.body_for(CANCEL) == [None]
    note = shown(raised.value, caplog)
    assert EID in note and submit_key in note and "cancel requested" in note
    assert any(EID in r.getMessage() for r in caplog.records)


def test_ctrl_c_before_the_submit_answered_still_cancels_by_key(project, harness, caplog):
    harness.api.routes[EXEC] = interrupt
    harness.api.routes[CANCEL] = json_response(200, {"executionId": EID, "status": "CANCELLED", "dispatched": False})
    with pytest.raises(KeyboardInterrupt) as raised:
        project.exec("1")
    assert harness.api.count(CANCEL) == 1
    assert "the execution" in shown(raised.value, caplog)


def test_a_cancel_that_fails_is_retried_once_and_the_note_says_the_run_may_continue(project, harness, caplog):
    harness.api.routes[EXEC] = interrupt
    harness.api.routes[CANCEL] = httpx.ReadTimeout("slow")
    with pytest.raises(KeyboardInterrupt) as raised:
        project.exec("1")
    assert harness.api.count(CANCEL) == 2
    assert "may still be going" in shown(raised.value, caplog)


def test_a_second_ctrl_c_during_the_cancel_abandons_it_and_still_raises_the_first(project, harness, caplog):
    harness.api.routes[EXEC] = interrupt
    harness.api.routes[CANCEL] = interrupt
    with pytest.raises(KeyboardInterrupt) as raised:
        project.exec("1")
    assert harness.api.count(CANCEL) == 1
    assert "may still be going" in shown(raised.value, caplog)


def test_a_refused_cancel_is_not_retried(project, harness):
    harness.api.routes[EXEC] = interrupt
    harness.api.routes[CANCEL] = json_response(403, {"error": "FORBIDDEN"})
    with pytest.raises(KeyboardInterrupt):
        project.exec("1")
    assert harness.api.count(CANCEL) == 1


def test_cancel_on_interrupt_false_sends_no_cancel_and_says_the_run_continues(project, harness, caplog):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = interrupt
    with pytest.raises(KeyboardInterrupt) as raised:
        project.exec("slow()", cancel_on_interrupt=False)
    assert harness.api.count(CANCEL) == 0
    assert "continues on the server" in shown(raised.value, caplog)


def test_exec_file_passes_cancel_on_interrupt_through(project, harness, tmp_path):
    script = tmp_path / "a.py"
    script.write_text("1")
    harness.api.routes[EXEC] = interrupt
    with pytest.raises(KeyboardInterrupt):
        project.exec_file(script, cancel_on_interrupt=False)
    assert harness.api.count(CANCEL) == 0


def test_the_start_wait_is_not_cancelled_because_nothing_was_submitted(project, harness):
    harness.api.routes[ENSURE] = interrupt
    with pytest.raises(KeyboardInterrupt):
        project.exec("1")
    assert harness.api.count(CANCEL) == 0 and harness.api.count(EXEC) == 0


def test_only_ctrl_c_triggers_a_cancel(project, harness):
    harness.api.routes[EXEC] = json_response(409, {"error": "PROJECT_NOT_RUNNING", "status": "STOPPED"})
    with pytest.raises(ProjectNotRunningError):
        project.exec("1", auto_start=False)
    assert harness.api.count(CANCEL) == 0


def test_the_code_and_the_key_secret_are_never_in_the_note_or_log(project, harness, caplog):
    harness.api.routes[EXEC] = interrupt
    harness.api.routes[CANCEL] = json_response(200, {})
    with caplog.at_level(logging.WARNING, logger="byterun"):
        with pytest.raises(KeyboardInterrupt) as raised:
            project.exec("token = 'hunter2-very-secret'")
    text = shown(raised.value, caplog) + caplog.text
    assert "hunter2" not in text and KEY not in text


# -- request ids on the submit, poll and cancel path


def test_every_retry_and_poll_has_a_fresh_request_id_under_one_idempotency_key(project, harness):
    harness.api.routes[EXEC] = [json_response(502, {"error": "BAD_GATEWAY"}), json_response(202, ACCEPTED)]
    harness.api.routes[GET] = json_response(200, DONE)
    result = project.exec("slow()")
    submits, polls = harness.api.ids_for(EXEC), harness.api.ids_for(GET)
    assert len(set(submits + polls)) == 3
    assert len(set(harness.api.keys_for(EXEC))) == 1
    assert result.request_id == polls[-1]


def test_a_poll_answer_for_another_request_is_never_read_as_this_result(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(200, DONE, headers={"X-Request-Id": "someone-else"})
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()")
    assert raised.value.reason == "bad_response" and raised.value.execution_id == EID
    assert raised.value.request_id == harness.api.ids_for(GET)[0]


@pytest.mark.parametrize("answer, error", [
    ({**DONE, "status": "LOST"}, ExecutionOutcomeUnknownError),
    ({**DONE, "resultUnavailable": True}, ExecutionExpiredError),
])
def test_a_lost_or_unstored_result_carries_the_request_id(project, harness, answer, error):
    harness.api.routes[EXEC] = json_response(200, answer)
    with pytest.raises(error) as raised:
        project.exec("1")
    assert raised.value.request_id == harness.api.ids_for(EXEC)[-1]


def test_a_lost_poll_hands_over_both_ids(project, harness):
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = httpx.ReadTimeout("slow")
    with pytest.raises(ExecutionOutcomeUnknownError) as raised:
        project.exec("slow()")
    assert raised.value.execution_id == EID
    assert raised.value.request_id == harness.api.ids_for(GET)[-1]


def test_a_cancel_sends_its_own_request_id(project, harness):
    harness.api.routes[EXEC] = interrupt
    harness.api.routes[CANCEL] = json_response(200, DONE)
    with pytest.raises(KeyboardInterrupt):
        project.exec("slow()")
    (cancel_id,) = harness.api.ids_for(CANCEL)
    assert cancel_id and cancel_id not in harness.api.ids_for(EXEC)


def test_exec_makes_its_waiting_calls_through_the_runtime(project, harness):
    """So that on Windows they run where Ctrl+C can stop the wait (be#1065)."""
    waited = []

    def recording(call):
        waited.append(call)
        return call()

    harness.runtime.interruptible = recording
    harness.api.routes[EXEC] = json_response(202, ACCEPTED)
    harness.api.routes[GET] = json_response(200, DONE)
    project.exec("1")
    assert len(waited) == 2  # the submit and the poll
