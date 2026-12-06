"""SQL and data connections. Neither needs the project to be running, and no credential or host ever comes back."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import quote

from byterun._api import ResponseLost
from byterun._client import _error_from, _json, _request_id_of
from byterun.errors import InvalidRequestError, ProtocolError, ServiceError

_QUERY_TIMEOUT = 120.0
_CREATE_TIMEOUT = 60.0  # the gateway tries the connection before it is saved, and its own limit is 12 seconds
# The backend's rule: the name is how SQL refers to the connection.
_CONNECTION_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_MAY_HAVE_RUN = "the query may have run; it is not repeated"


@dataclass(frozen=True)
class Column:
    name: str
    type: str  # the database's own type name


@dataclass(frozen=True)
class SqlResult:
    """What the database answered. A query it refused is a result with ``ok == False``, not an exception.

    Values are the data gateway's text, or None for SQL NULL; do not rely on Python types. ``result_id``
    can be loaded in the project with ``byterun.load_result(result_id)`` inside ``exec`` for about 10 minutes.
    """

    status: str  # COMPLETED | FAILED (open set)
    columns: list[Column]
    rows: list[list[str | None]]
    row_count: int
    truncated: bool
    result_id: str | None
    connection: str
    elapsed_ms: int | None
    error: str | None
    request_id: str | None

    @property
    def ok(self) -> bool:
        return self.status == "COMPLETED"


@dataclass(frozen=True)
class Connection:
    name: str
    type: str  # for example POSTGRES or S3 (open set)


@dataclass(frozen=True)
class Schema:
    tables: dict[str, dict[str, list[Column]]]  # schema name -> table name -> columns
    truncated: bool  # the listing is partial: the gateway stopped at its column limit


def sql(client, project_id: str, connection: str, query: str, limit: int | None) -> SqlResult:
    _text("connection", connection)
    _text("query", query)
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive whole number")
    body = {"connection": connection, "sql": query}
    if limit is not None:
        body["limit"] = limit
    try:
        response = client._once("POST", f"/api/projects/{project_id}/sql", json=body, timeout=_QUERY_TIMEOUT)
    except ResponseLost as lost:
        raise ServiceError(f"no answer to the query ({lost.reason}); {_MAY_HAVE_RUN}", request_id=lost.request_id) from None
    if response.status_code != 200:
        error = _error_from(response)
        if response.status_code >= 500 and not _never_ran(response):
            raise ServiceError(f"{error.message}; {_MAY_HAVE_RUN}", status_code=error.status_code, request_id=error.request_id)
        if response.status_code >= 500:
            raise ServiceError(error.message, status_code=error.status_code, request_id=error.request_id)
        raise error
    data = _json(response)
    try:
        return SqlResult(
            status=_string(data["status"]), columns=_columns(data["columns"]),
            rows=[[None if value is None else str(value) for value in row] for row in data["rows"]],
            row_count=int(data["rowCount"]), truncated=bool(data["truncated"]),
            result_id=data.get("resultId"), connection=str(data.get("connection") or connection),
            elapsed_ms=data.get("elapsedMs"), error=data.get("error"), request_id=_request_id_of(response))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ProtocolError("ByteRun answered the query with something unexpected; " + _MAY_HAVE_RUN) from None


def connections(client, project_id: str) -> list[Connection]:
    data = client._call("GET", f"/api/projects/{project_id}/data-connections", safe=True)
    try:
        if not isinstance(data, list):
            raise TypeError
        return [Connection(_string(item["name"]), _string(item["type"])) for item in data]
    except (KeyError, TypeError):
        raise ProtocolError("ByteRun answered the connection list with something unexpected") from None


def schema(client, project_id: str, connection: str) -> Schema:
    _text("connection", connection)
    if connection in (".", "..") or "/" in connection or "\\" in connection:
        raise InvalidRequestError("that is not a connection name", code="INVALID_CONNECTION")
    data = client._call("GET", f"/api/projects/{project_id}/data-connections/{quote(connection, safe='')}/schema", safe=True)
    try:
        tables = {name: {table: _columns(columns) for table, columns in found.items()}
                  for name, found in data["schemas"].items()}
        return Schema(tables, bool(data.get("truncated")))
    except (KeyError, TypeError, AttributeError):
        raise ProtocolError("ByteRun answered the schema with something unexpected") from None


def _never_ran(response) -> bool:
    body = _json(response)
    return isinstance(body, dict) and body.get("reason") == "DISABLED"


def _text(name: str, value) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _string(value) -> str:
    if not isinstance(value, str):
        raise TypeError
    return value


def _columns(items) -> list[Column]:
    return [Column(_string(item["name"]), str(item.get("type") or "")) for item in items]


def create_connection(client, project_id: str, name, type, coordinates, username, credential) -> Connection:
    """Add a data connection, private to this project. Write-only: nothing about it comes back but name and type.

    Sent once and never repeated. Everything that can be checked without the network is checked first, so a bad name
    or a wrong-typed coordinate never costs a request.
    """
    if not isinstance(name, str) or not _CONNECTION_NAME.fullmatch(name):
        raise InvalidRequestError(
            "a connection name is letters, digits and underscores, starting with a letter (at most 63 characters), "
            "because it is how SQL refers to the connection", code="INVALID_CONNECTION")
    _text("type", type)
    if not isinstance(coordinates, dict) or not coordinates:
        raise InvalidRequestError("coordinates must be a non-empty dict of text keys to text values, for example "
                                  "{'host': 'db.example.com', 'port': '5432', 'database': 'analytics'}", code="INVALID_COORDINATES")
    for key, value in coordinates.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise InvalidRequestError(f"coordinates must be text: {key!r} is not (write the port as '5432')", code="INVALID_COORDINATES")
    if username is not None and not isinstance(username, str):
        raise InvalidRequestError("username must be text", code="INVALID_CONNECTION")
    secret = _credential_text(credential)

    body: dict = {"name": name, "type": type, "coordinates": dict(coordinates)}
    if username is not None:
        body["username"] = username
    if secret is not None:
        body["credential"] = secret
    hidden = [value for value in (secret, username) if value]
    try:
        response = client._once("POST", f"/api/projects/{project_id}/data-connections", json=body, timeout=_CREATE_TIMEOUT)
    except ResponseLost as lost:
        raise ServiceError(
            f"no answer to the request ({lost.reason}); the connection may have been created. If {name!r} appears in "
            "project.connections() it was; if it does not, the outcome is unknown (the name may also belong to another "
            "project), so check the workspace's data connections in Settings",
            request_id=lost.request_id) from None
    if response.status_code != 200:
        error = _error_from(response)
        _scrub(error, hidden)
        raise error
    data = _json(response)
    try:
        return Connection(_string(data["name"]), _string(data["type"]))
    except (KeyError, TypeError):
        raise ProtocolError("ByteRun answered with something unexpected; the connection may have been created, "
                            "check project.connections()") from None


def _credential_text(credential) -> str | None:
    """The credential as the wire's text: a string as is, a dict (for example a service-account key) as JSON."""
    if credential is None:
        return None
    if callable(getattr(credential, "get_secret_value", None)):  # pydantic.SecretStr, without importing it
        credential = credential.get_secret_value()
    if isinstance(credential, dict):
        try:
            return json.dumps(credential)  # a copy: the caller's dict is never changed
        except (TypeError, ValueError):
            raise InvalidRequestError("credential must be text or JSON-serialisable", code="INVALID_CONNECTION") from None
    if isinstance(credential, str):
        return credential
    raise InvalidRequestError("credential must be text, a dict or a secret string", code="INVALID_CONNECTION")


def _scrub(error: Exception, hidden: list[str]) -> None:
    """Whatever the server said, never repeat the username or credential that was sent."""
    message = getattr(error, "message", "")
    for value in hidden:
        message = message.replace(value, "***")
    error.message = message
    error.args = (message,)
