"""create_connection(): write-only, never repeated, and no username or credential in anything it shows."""

import dataclasses
import inspect
import json
import logging
import traceback

import httpx
import pytest

from byterun import ByteRun, Connection
from byterun.errors import (
    ConflictError, ConnectionExistsError, ConnectionFailedError, InvalidRequestError, NotFoundError,
    PermissionDeniedError, RateLimitedError, ServiceError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
RESOLVE = "POST /api/agent/projects/resolve"
CREATE = f"POST /api/projects/{PID}/data-connections"
LIST = f"GET /api/projects/{PID}/data-connections"
RESOLVED = {"id": PID, "name": "Analysis", "slug": "analysis", "status": "STOPPED", "created": False}
CANARY = "CANARY-7f3a9c1e-do-not-log"
COORDS = {"host": "db.example.com", "port": "5432", "database": "analytics"}
OK = {"name": "warehouse", "type": "POSTGRES"}


@pytest.fixture
def project(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


def create(project, **kw):
    kw.setdefault("coordinates", COORDS)
    kw.setdefault("username", "reader")
    kw.setdefault("credential", CANARY)
    return project.create_connection(kw.pop("name", "warehouse"), kw.pop("type", "POSTGRES"), **kw)


def sent(harness):
    return [r for r in harness.api.sent if r.method == "POST" and r.url.path.endswith("/data-connections")]


def everything(error):
    return str(error) + repr(error) + "".join(traceback.format_exception(error))


def test_it_returns_the_name_and_type_and_nothing_else(project, harness):
    harness.api.routes[CREATE] = json_response(200, {**OK, "credential": CANARY, "host": "db.example.com"})
    connection = create(project)
    assert connection == Connection("warehouse", "POSTGRES")
    assert {f.name for f in dataclasses.fields(connection)} == {"name", "type"}


def test_the_request_has_exactly_the_documented_fields(project, harness):
    harness.api.routes[CREATE] = json_response(200, OK)
    create(project)
    body = json.loads(sent(harness)[0].content)
    assert set(body) == {"name", "type", "coordinates", "username", "credential"}
    assert body["coordinates"] == COORDS and body["credential"] == CANARY


def test_there_is_no_way_to_ask_for_access_or_overwrite():
    parameters = set(inspect.signature(__import__("byterun").Project.create_connection).parameters)
    assert not parameters & {"access", "public", "projects", "overwrite", "exists_ok", "test_only"}


def test_a_dict_credential_is_sent_as_json_text_and_not_changed(project, harness):
    harness.api.routes[CREATE] = json_response(200, {"name": "lake", "type": "BIGQUERY"})
    key = {"type": "service_account", "private_key": CANARY, "nested": {"a": [1, 2]}}
    before = json.loads(json.dumps(key))
    project.create_connection("lake", "BIGQUERY", coordinates={"project": "p"}, credential=key)
    assert key == before
    assert json.loads(json.loads(sent(harness)[0].content)["credential"]) == before
    project.create_connection("lake", "BIGQUERY", coordinates={"project": "p"}, credential=key)  # reusable


def test_a_secret_string_object_is_accepted_without_importing_its_library(project, harness):
    class SecretStr:
        def get_secret_value(self):
            return CANARY
    harness.api.routes[CREATE] = json_response(200, OK)
    create(project, credential=SecretStr())
    assert json.loads(sent(harness)[0].content)["credential"] == CANARY
    assert "pydantic" not in __import__("sys").modules


def test_s3_needs_no_username_or_credential(project, harness):
    harness.api.routes[CREATE] = json_response(200, {"name": "lake", "type": "S3"})
    project.create_connection("lake", "S3", coordinates={"bucket": "b", "region": "us-east-1"})
    assert set(json.loads(sent(harness)[0].content)) == {"name", "type", "coordinates"}


@pytest.mark.parametrize("name", ["", "my-db", "1abc", "has space", "a" * 64, "..", "../x", "ünï", None, 5])
def test_a_bad_name_is_refused_before_any_request(project, harness, name):
    with pytest.raises(InvalidRequestError) as caught:
        create(project, name=name)
    assert "letters, digits and underscores" in str(caught.value)
    assert sent(harness) == []


@pytest.mark.parametrize("name", ["warehouse", "w_1", "A", "a" * 63])
def test_a_good_name_is_sent(project, harness, name):
    harness.api.routes[CREATE] = json_response(200, {"name": name, "type": "POSTGRES"})
    assert create(project, name=name).name == name


@pytest.mark.parametrize("coordinates", [{"port": 5432}, {"host": "h", "port": 5432}, {1: "x"}, "host=h", [], {}, None])
def test_coordinates_must_be_text_to_text(project, harness, coordinates):
    caller_copy = dict(coordinates) if isinstance(coordinates, dict) else coordinates
    with pytest.raises(InvalidRequestError):
        create(project, coordinates=coordinates)
    assert sent(harness) == [] and coordinates == caller_copy


def test_any_type_is_passed_through_for_the_backend_to_judge(project, harness):
    harness.api.routes[CREATE] = json_response(400, {"error": "invalid_argument", "message": "No support for connections of type NOPE."})
    with pytest.raises(InvalidRequestError):
        create(project, type="NOPE")
    assert json.loads(sent(harness)[0].content)["type"] == "NOPE"


def test_a_key_without_the_permission_is_permission_denied_and_not_retried(project, harness):
    harness.api.routes[CREATE] = json_response(403, {"error": "FORBIDDEN", "message": "API key lacks the required scope",
                                                     "missing_scope": "connections:write"})
    with pytest.raises(PermissionDeniedError) as caught:
        create(project)
    assert caught.value.missing_scope == "connections:write"
    assert len(sent(harness)) == 1


def test_a_project_the_key_does_not_cover_is_not_found(project, harness):
    harness.api.routes[CREATE] = json_response(404, {"error": "PROJECT_NOT_FOUND", "message": "Project not found"})
    with pytest.raises(NotFoundError):
        create(project)


def test_a_taken_name_is_a_connection_exists_error_and_a_conflict(project, harness):
    harness.api.routes[CREATE] = json_response(409, {"error": "CONNECTION_EXISTS",
                                                     "message": "This workspace already has a connection called 'warehouse'."})
    with pytest.raises(ConnectionExistsError) as caught:
        create(project)
    assert isinstance(caught.value, ConflictError) and caught.value.code == "CONNECTION_EXISTS"
    assert len(sent(harness)) == 1


def test_an_unreachable_source_is_an_invalid_request_with_its_own_code(project, harness):
    harness.api.routes[CREATE] = json_response(400, {"error": "CONNECTION_UNREACHABLE", "reason": "timed-out",
                                                     "message": "Could not connect, so the connection was not saved (timed-out)."})
    with pytest.raises(InvalidRequestError) as caught:
        create(project)
    assert caught.value.code == "CONNECTION_UNREACHABLE" and "timed-out" in str(caught.value)


def test_a_server_that_echoes_the_credential_is_not_repeated_by_the_sdk(project, harness):
    harness.api.routes[CREATE] = json_response(400, {"error": "invalid_argument",
                                                     "message": f"bad value {CANARY} for user reader"})
    with pytest.raises(InvalidRequestError) as caught:
        create(project)
    text = everything(caught.value)
    assert CANARY not in text and "reader" not in text and "***" in text


@pytest.mark.parametrize("status,body", [(400, {"error": "x", "message": "m"}), (403, {"error": "FORBIDDEN", "message": "m"}),
                                         (404, {"error": "x", "message": "m"}), (409, {"error": "CONNECTION_EXISTS", "message": "m"}),
                                         (429, {"error": "RATE_LIMITED", "message": "m"}), (502, {"error": "x", "message": "m"})])
def test_no_error_path_shows_the_credential(project, harness, status, body):
    harness.api.routes[CREATE] = json_response(status, body)
    with pytest.raises(Exception) as caught:
        create(project)
    assert CANARY not in everything(caught.value)


def test_a_rate_limit_is_reported_with_when_to_retry_and_never_retried(project, harness):
    harness.api.routes[CREATE] = [json_response(429, {"error": "RATE_LIMITED", "message": "slow down", "retryAfterSeconds": 7}),
                                  json_response(200, OK)]
    with pytest.raises(RateLimitedError) as caught:
        create(project)
    assert caught.value.retry_after_seconds == 7
    assert len(sent(harness)) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_server_error_is_a_service_error_and_is_not_repeated(project, harness, status):
    harness.api.routes[CREATE] = [json_response(status, {"error": "SERVICE_ERROR", "message": "gateway"}), json_response(200, OK)]
    with pytest.raises(ServiceError):
        create(project)
    assert len(sent(harness)) == 1


def test_a_lost_answer_says_present_means_created_and_absent_means_unknown(project, harness):
    def lose(request):
        raise httpx.ReadTimeout("slow", request=request)
    harness.api.routes[CREATE] = lose
    with pytest.raises(ServiceError) as caught:
        create(project)
    message = str(caught.value)
    assert "project.connections()" in message and "unknown" in message and "Settings" in message
    assert "failed" not in message.lower()
    assert CANARY not in everything(caught.value)
    assert len(sent(harness)) == 1


def test_a_connection_that_never_reached_the_server_is_a_connect_error_and_not_retried(project, harness):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)
    harness.api.routes[CREATE] = refuse
    with pytest.raises(ConnectionFailedError):
        create(project)
    assert len(sent(harness)) == 1


def test_it_does_not_start_the_project(project, harness):
    harness.api.routes[CREATE] = json_response(200, OK)
    create(project)
    assert [c for c in harness.api.calls if "start" in c or "ensure-running" in c] == []


def test_the_name_shows_up_in_connections_afterwards(project, harness):
    harness.api.routes[CREATE] = json_response(200, OK)
    harness.api.routes[LIST] = json_response(200, [{"id": "c1", "name": "warehouse", "type": "POSTGRES"}])
    create(project)
    assert Connection("warehouse", "POSTGRES") in project.connections()


def test_debug_logging_never_shows_the_credential(project, harness, caplog):
    harness.api.routes[CREATE] = json_response(200, OK)
    with caplog.at_level(logging.DEBUG):
        create(project)
        harness.api.routes[CREATE] = json_response(400, {"error": "x", "message": "m"})
        with pytest.raises(InvalidRequestError):
            create(project)
    assert CANARY not in caplog.text and "reader" not in caplog.text
