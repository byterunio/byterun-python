import pytest

import byterun
from byterun import (
    ByteRun, ConflictError, InvalidRequestError, NotFoundError, PlanLimitExceededError, ProjectStartFailedError,
    ProtocolError, errors,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
RESOLVE = "POST /api/agent/projects/resolve"
STATUS = f"GET /api/projects/{PID}"
ENSURE = f"POST /api/projects/{PID}/ensure-running"
RESOLVED = {"id": PID, "name": "train", "slug": "train", "status": "STOPPED", "created": True,
            "template": "deeplearning-gpu", "flavor": "gpu_starter", "template_version": "v1"}
STARTING = {"projectId": PID, "status": "PROVISIONING", "ready": False, "retryAfterSeconds": 2}


@pytest.fixture
def client(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    c = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield c
    c.close()


def test_every_exception_is_importable_from_the_package():
    defined = {name for name, value in vars(errors).items()
               if isinstance(value, type) and issubclass(value, errors.ByteRunError)}
    assert defined <= set(byterun.__all__)
    assert all(getattr(byterun, name) is getattr(errors, name) for name in defined)


def test_compute_options_are_sent_and_the_projects_compute_is_exposed(client, harness):
    project = client.project("train", template="deeplearning-gpu", flavor="gpu_starter")
    assert harness.api.body_for(RESOLVE) == [
        {"name": "train", "create": True, "template": "deeplearning-gpu", "flavor": "gpu_starter"}]
    assert (project.template, project.flavor, project.template_version) == ("deeplearning-gpu", "gpu_starter", "v1")


def test_a_template_version_is_sent(client, harness):
    client.project("train", template_version="v1")
    assert harness.api.body_for(RESOLVE) == [{"name": "train", "create": True, "template_version": "v1"}]


@pytest.mark.parametrize("kwargs", [{"flavor": "large"}, {"name": "x", "flavor": ""}, {"name": "x", "template": 3}])
def test_bad_compute_options_are_refused_before_any_request(client, harness, kwargs):
    with pytest.raises(ValueError):
        client.project(**kwargs)
    assert harness.api.calls == []


@pytest.mark.parametrize("answer", [
    {k: v for k, v in RESOLVED.items() if k not in ("template", "flavor", "template_version")},  # an older ByteRun
    {**RESOLVED, "flavor": "small"},
])
def test_compute_that_is_not_confirmed_is_never_handed_back(client, harness, answer):
    harness.api.routes[RESOLVE] = json_response(200, answer)
    with pytest.raises(ProtocolError, match="did not confirm"):
        client.project("train", flavor="gpu_starter")


@pytest.mark.parametrize("status,body,kind,attribute,value", [
    (404, {"error": "flavor_not_found", "message": "no"}, NotFoundError, "code", "flavor_not_found"),
    (404, {"error": "template_not_found", "message": "no"}, NotFoundError, "code", "template_not_found"),
    (404, {"error": "PROJECT_NOT_FOUND", "message": "no"}, NotFoundError, "code", "NOT_FOUND"),
    (409, {"error": "PROJECT_COMPUTE_MISMATCH", "message": "no"}, ConflictError, "code", "PROJECT_COMPUTE_MISMATCH"),
    (400, {"error": "INCOMPATIBLE_COMPUTE", "message": "no"}, InvalidRequestError, "code", "INCOMPATIBLE_COMPUTE"),
    (402, {"error": "subscription_required", "reason": "PLAN_LIMIT_EXCEEDED", "limitReason": "gpu_not_allowed",
           "message": "no"}, PlanLimitExceededError, "reason", "gpu_not_allowed"),
])
def test_compute_refusals(client, harness, status, body, kind, attribute, value):
    harness.api.routes[RESOLVE] = json_response(status, body)
    with pytest.raises(kind) as caught:
        client.project("train", flavor="gpu_starter")
    assert getattr(caught.value, attribute) == value


@pytest.mark.parametrize("failure,reason,retryable", [
    ({"code": "gpu_capacity_unavailable", "message": "No GPU was available. Try again later.", "retryable": True},
     "gpu_capacity_unavailable", True),
    ({"code": "image_unavailable", "message": "No image.", "retryable": False}, "image_unavailable", False),
    ({"code": "something_new", "message": "?", "retryable": True}, "something_new", True),
    (None, None, None),
])
def test_a_failed_start_says_why(client, harness, failure, reason, retryable):
    harness.api.routes[ENSURE] = json_response(202, STARTING)
    harness.api.routes[STATUS] = json_response(200, {"status": "FAILED", **({"startFailure": failure} if failure else {})})
    with pytest.raises(ProjectStartFailedError) as caught:
        client.project("train").start()
    assert (caught.value.crash_reason, caught.value.retryable) == (reason, retryable)
    assert reason is None or reason in str(caught.value)
