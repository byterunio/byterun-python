"""sql(), connections() and schema(): no project start, names and types only, and SQL is never repeated."""

import httpx
import pytest

from byterun import ByteRun, Column, Connection
from byterun.errors import (
    ConnectionFailedError, InvalidRequestError, NotFoundError, PermissionDeniedError, RateLimitedError, ServiceError,
)

from conftest import KEY, json_response

PID = "11111111-1111-1111-1111-111111111111"
RESOLVE = "POST /api/agent/projects/resolve"
SQL = f"POST /api/projects/{PID}/sql"
LIST = f"GET /api/projects/{PID}/data-connections"
SCHEMA = f"GET /api/projects/{PID}/data-connections/warehouse/schema"
RESOLVED = {"id": PID, "name": "Analysis", "slug": "analysis", "status": "STOPPED", "created": False}
DONE = {"status": "COMPLETED", "resultId": "r-1", "connection": "warehouse",
        "columns": [{"name": "id", "type": "int8"}, {"name": "email", "type": "text"}],
        "rows": [["1", "a@x.com"], ["2", None]], "rowCount": 2, "truncated": True, "error": None, "elapsedMs": 12}
FAILED = {"status": "FAILED", "resultId": None, "connection": "warehouse", "columns": [], "rows": [], "rowCount": 0,
          "truncated": False, "error": 'relation "userz" does not exist', "elapsedMs": 0}
CONNECTIONS = [{"id": "conn-1", "name": "warehouse", "type": "POSTGRES",
                "coordinates": {"host": "db.internal", "port": "5432"}, "createdAt": "2026-09-01T00:00:00Z"}]


@pytest.fixture
def project(harness):
    harness.api.routes[RESOLVE] = json_response(200, RESOLVED)
    client = ByteRun(api_key=KEY, runtime=harness.runtime)
    yield client.project()
    client.close()


def test_a_query_returns_columns_and_rows_without_starting_anything(project, harness):
    harness.api.routes[SQL] = json_response(200, DONE)
    result = project.sql("warehouse", "select id, email from users", limit=50)
    assert result.ok and result.columns == [Column("id", "int8"), Column("email", "text")]
    assert result.rows == [["1", "a@x.com"], ["2", None]]
    assert (result.row_count, result.truncated, result.result_id, result.connection, result.elapsed_ms, result.error) == \
        (2, True, "r-1", "warehouse", 12, None)
    assert result.request_id == harness.api.ids_for(SQL)[0]
    assert harness.api.body_for(SQL) == [{"connection": "warehouse", "sql": "select id, email from users", "limit": 50}]
    assert harness.api.paths() == [RESOLVE, SQL]


def test_no_limit_leaves_it_to_the_server(project, harness):
    harness.api.routes[SQL] = json_response(200, DONE)
    project.sql("warehouse", "select 1")
    assert "limit" not in harness.api.body_for(SQL)[0]


def test_a_query_the_database_refused_is_a_result(project, harness):
    harness.api.routes[SQL] = json_response(200, FAILED)
    result = project.sql("warehouse", "select * from userz")
    assert not result.ok and result.status == "FAILED" and "userz" in result.error and result.result_id is None


@pytest.mark.parametrize("connection, query, limit, error", [
    ("", "select 1", None, ValueError), (None, "select 1", None, ValueError), ("w", "  ", None, ValueError),
    ("w", "select 1", 0, ValueError), ("w", "select 1", True, ValueError), ("w", "select 1", 1.5, ValueError),
])
def test_bad_arguments_are_refused_before_any_request(project, harness, connection, query, limit, error):
    with pytest.raises(error):
        project.sql(connection, query, limit=limit)
    assert harness.api.paths() == [RESOLVE]


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("slow"), json_response(504, {}), json_response(500, {"error": "internal_error"}),
                                    json_response(502, {"error": "data_gateway_unavailable", "reason": "GATEWAY", "message": "no answer"})])
def test_a_query_is_never_repeated_and_says_it_may_have_run(project, harness, answer):
    harness.api.routes[SQL] = answer
    with pytest.raises(ServiceError) as raised:
        project.sql("warehouse", "delete from t")
    assert harness.api.count(SQL) == 1 and "may have run" in str(raised.value)
    assert raised.value.request_id == harness.api.ids_for(SQL)[0]


def test_a_query_that_never_left_is_connection_failed(project, harness):
    harness.api.routes[SQL] = httpx.ConnectError("refused")
    with pytest.raises(ConnectionFailedError):
        project.sql("warehouse", "select 1")


@pytest.mark.parametrize("status, body, error", [
    (404, {"error": "data_connection_not_found", "message": "No such connection"}, NotFoundError),
    (403, {"error": "FORBIDDEN", "missing_scope": "sql"}, PermissionDeniedError),
    (400, {"error": "invalid_argument", "message": "keeps 1 to 10000 rows"}, InvalidRequestError),
    (409, {"error": "data_gateway_unavailable", "reason": "NOT_SUPPORTED", "message": "'lake' is S3."}, InvalidRequestError),
    (429, {"error": "RATE_LIMITED", "message": "slow down"}, RateLimitedError),
    (503, {"error": "data_gateway_unavailable", "reason": "DISABLED", "message": "not enabled"}, ServiceError),
])
def test_a_refused_query_has_its_own_error(project, harness, status, body, error):
    harness.api.routes[SQL] = json_response(status, body)
    with pytest.raises(error) as raised:
        project.sql("warehouse", "select 1")
    assert harness.api.count(SQL) == 1 and "may have run" not in str(raised.value)


def test_connections_are_names_and_types_only(project, harness):
    harness.api.routes[LIST] = json_response(200, CONNECTIONS)
    found = project.connections()
    assert found == [Connection("warehouse", "POSTGRES")]
    assert "db.internal" not in repr(found)


def test_a_project_without_connections_has_an_empty_list(project, harness):
    harness.api.routes[LIST] = json_response(200, [])
    assert project.connections() == []


def test_the_connection_list_is_retried(project, harness):
    harness.api.routes[LIST] = [json_response(503, {}), json_response(200, CONNECTIONS)]
    assert len(project.connections()) == 1


def test_a_schema_is_schema_table_columns(project, harness):
    harness.api.routes[SCHEMA] = json_response(200, {"schemas": {"public": {"users": [{"name": "id", "type": "int8"}]}},
                                                     "truncated": True, "extra": 1})
    schema = project.schema("warehouse")
    assert schema.tables == {"public": {"users": [Column("id", "int8")]}} and schema.truncated is True


def test_a_connection_without_a_schema_says_why(project, harness):
    harness.api.routes[SCHEMA] = json_response(409, {"error": "data_gateway_unavailable", "reason": "NOT_SUPPORTED",
                                                     "message": "'warehouse' is S3."})
    with pytest.raises(InvalidRequestError) as raised:
        project.schema("warehouse")
    assert raised.value.code == "NOT_SUPPORTED" and "S3" in str(raised.value)


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b"])
def test_a_name_that_would_change_the_path_is_refused(project, harness, name):
    with pytest.raises((InvalidRequestError, ValueError)):
        project.schema(name)
    assert harness.api.paths() == [RESOLVE]


@pytest.mark.parametrize("answer", [json_response(200, ["x"]), json_response(200, {"schemas": []})])
def test_an_unreadable_answer_is_a_protocol_error(project, harness, answer):
    from byterun.errors import ProtocolError
    harness.api.routes[SCHEMA] = answer
    with pytest.raises(ProtocolError):
        project.schema("warehouse")
