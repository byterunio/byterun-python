"""client.whoami() and `byterun whoami` / `byterun status`."""

from datetime import datetime, timezone

import pytest

from byterun import ByteRun, _credentials
from byterun.cli import main
from byterun.errors import AuthenticationError, PermissionDeniedError, RateLimitedError

from conftest import API, KEY, NEW_KEY, json_response

WHOAMI = "GET /api/agent/whoami"
NO_ALLOWANCE = {"onAllowance": False, "grantedHours": None, "usedHours": None, "remainingHours": None,
                "grantedAt": None, "expiresAt": None, "expired": None, "canStart": None}
ALLOWANCE = {"onAllowance": True, "grantedHours": 30, "usedHours": 1.25, "remainingHours": 28.75,
             "grantedAt": "2026-12-01T00:00:00Z", "expiresAt": "2027-01-30T00:00:00.123456789Z", "expired": False, "canStart": True}
ME = {"key_id": "k-1", "key_prefix": "ABCD1234", "org_id": "org-1", "scopes": ["exec", "sql"], "project_ids": ["p-1"],
      "default_project_id": "p-1", "expires_at": "2027-03-01T10:00:00Z", "created_at": "2026-12-01T10:00:00.5Z",
      "last_used_at": None, "allowance": NO_ALLOWANCE, "something_new": 1}
NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)


def client(harness):
    return ByteRun(api_key=KEY, runtime=harness.runtime)


def test_whoami_parses_the_key(harness):
    harness.api.routes[WHOAMI] = json_response(200, ME)
    me = client(harness).whoami()
    assert (me.key_id, me.key_prefix, me.org_id, me.default_project_id) == ("k-1", "ABCD1234", "org-1", "p-1")
    assert me.scopes == frozenset({"exec", "sql"}) and me.project_ids == ("p-1",)
    assert me.expires_at == datetime(2027, 3, 1, 10, tzinfo=timezone.utc)
    assert me.created_at.microsecond == 500000 and me.last_used_at is None and me.allowance is None


def test_an_unrestricted_key_without_organization_or_allowance_object(harness):
    harness.api.routes[WHOAMI] = json_response(200, {**{k: v for k, v in ME.items() if k != "allowance"},
                                                     "org_id": None, "project_ids": None, "default_project_id": None})
    me = client(harness).whoami()
    assert me.org_id is None and me.project_ids is None and me.default_project_id is None and me.allowance is None


def test_an_allowance_is_parsed(harness):
    harness.api.routes[WHOAMI] = json_response(200, {**ME, "allowance": ALLOWANCE})
    allowance = client(harness).whoami().allowance
    assert (allowance.granted_hours, allowance.used_hours, allowance.remaining_hours) == (30, 1.25, 28.75)
    assert allowance.expires_at.microsecond == 123456 and allowance.expired is False and allowance.can_start is True


def test_nothing_is_cached(harness):
    harness.api.routes[WHOAMI] = json_response(200, ME)
    c = client(harness)
    c.whoami()
    c.whoami()
    assert harness.api.count(WHOAMI) == 2


@pytest.mark.parametrize("code, reason", [("API_KEY_REVOKED", "revoked"), ("API_KEY_EXPIRED", "expired"), ("API_KEY_NEW", "API_KEY_NEW")])
def test_a_dead_key_is_told_why_and_where_it_came_from(harness, code, reason):
    harness.api.routes[WHOAMI] = json_response(401, {"error": code, "message": "no"})
    with pytest.raises(AuthenticationError) as raised:
        client(harness).whoami()
    assert raised.value.reason == reason and raised.value.credential_source == "argument"


def test_a_rate_limit_is_retried_then_raised(harness):
    harness.api.routes[WHOAMI] = json_response(429, {"error": "RATE_LIMITED"}, headers={"Retry-After": "1"})
    with pytest.raises(RateLimitedError):
        client(harness).whoami()
    assert harness.api.count(WHOAMI) == 3


def test_require_scopes_names_the_first_missing_one_and_asks_nothing(harness):
    harness.api.routes[WHOAMI] = json_response(200, ME)
    me = client(harness).whoami()
    me.require_scopes("exec", "sql")
    assert me.has_scope("sql") and not me.has_scope("files")
    with pytest.raises(PermissionDeniedError) as raised:
        me.require_scopes("exec", "files", "project:delete")
    assert raised.value.missing_scope == "files" and harness.api.count(WHOAMI) == 1


@pytest.mark.parametrize("command", ["status", "whoami"])
def test_the_command_prints_the_key(harness, monkeypatch, command):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    harness.runtime.now = lambda: NOW
    harness.api.routes[WHOAMI] = json_response(200, {**ME, "allowance": ALLOWANCE})
    assert main([command], harness.runtime) == 0
    out = harness.console.out.getvalue()
    for expected in ("environment", "org-1", "exec, sql", "p-1", "2027-03-01", "28.75 of 30 hours", "2027-01-30"):
        assert expected in out
    assert KEY not in harness.console.text and "expires in" not in out


def test_the_command_says_all_projects_warns_before_expiry_and_has_no_allowance_line(harness, monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    harness.runtime.now = lambda: NOW
    harness.api.routes[WHOAMI] = json_response(200, {**ME, "project_ids": None, "expires_at": "2026-12-08T12:00:00Z"})
    assert main(["whoami"], harness.runtime) == 0
    out = harness.console.text
    assert "all projects you can open" in out and "allowance" not in out.lower()
    assert "this key expires in 3 days; run byterun login" in out


def test_the_command_warns_when_the_environment_overrides_the_saved_login(harness, monkeypatch):
    _credentials.save(_credentials.Credential(NEW_KEY, API, "k-2", "2027-03-01T00:00:00Z", "p-9", "starter", "org-9", []))
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    harness.runtime.now = lambda: NOW
    harness.api.routes[WHOAMI] = json_response(200, ME)
    assert main(["status"], harness.runtime) == 0
    out = harness.console.text
    assert "overrid" in out and NEW_KEY not in out and harness.api.auth_for(WHOAMI) == [f"Bearer {KEY}"]


@pytest.mark.parametrize("expires, said", [("2026-12-05T23:59:00Z", "in less than a day;"), ("2026-12-06T01:00:00Z", "in 1 day;")])
def test_the_last_day_is_worded(harness, monkeypatch, expires, said):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    harness.runtime.now = lambda: NOW
    harness.api.routes[WHOAMI] = json_response(200, {**ME, "expires_at": expires})
    assert main(["status"], harness.runtime) == 0 and said in harness.console.text


@pytest.mark.parametrize("setup", ["none", "dead"])
def test_the_command_fails_with_exit_1(harness, monkeypatch, setup):
    if setup == "dead":
        monkeypatch.setenv("BYTERUN_API_KEY", KEY)
        harness.api.routes[WHOAMI] = json_response(401, {"error": "API_KEY_REVOKED", "message": "revoked"})
    assert main(["status"], harness.runtime) == 1
