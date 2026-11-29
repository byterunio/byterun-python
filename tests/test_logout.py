import dataclasses
import subprocess
import sys

import httpx
import pytest

import byterun
from byterun import _credentials as store
from byterun.cli import main

from conftest import API, KEY, json_response

REVOKE = "DELETE /api/agent/keys/self"


def logged_in(**over):
    cred = store.Credential(
        api_key=KEY, api_url=API, key_id="k", expires_at="2027-01-01T00:00:00Z",
        project_id="p", project_name="starter", organization_id="o", scopes=["exec"],
    )
    store.save(dataclasses.replace(cred, **over))


def logout(h, *argv):
    return main(["logout", *argv], h.runtime)


def test_logout_revokes_with_the_key_then_deletes_the_file(harness):
    logged_in()
    harness.api.routes[REVOKE] = httpx.Response(204)
    assert logout(harness) == 0
    assert harness.api.auth_for(REVOKE) == [f"Bearer {KEY}"]
    assert store.load() is None
    assert "revoked" in harness.console.text and KEY not in harness.console.text


@pytest.mark.parametrize("reason", ["API_KEY_REVOKED", "API_KEY_EXPIRED", "INVALID_API_KEY"])
def test_a_key_the_server_already_rejects_counts_as_done(harness, reason):
    logged_in()
    harness.api.routes[REVOKE] = json_response(401, {"error": reason})
    assert logout(harness) == 0
    assert store.load() is None
    assert "already" in harness.console.text or "no longer valid" in harness.console.text


def test_network_failure_keeps_the_file_and_fails(harness):
    logged_in()
    harness.api.routes[REVOKE] = httpx.ConnectError("down")
    assert logout(harness) == 1
    assert store.load().api_key == KEY
    err = harness.console.err.getvalue()
    assert "could not revoke the key" in err and "Settings" in err and "--local-only" in err


def test_rate_limit_waits_retry_after_once_and_retries(harness):
    logged_in()
    limited = json_response(429, {"error": "RATE_LIMITED"}, {"Retry-After": "12"})
    harness.api.routes[REVOKE] = [limited, httpx.Response(204)]
    assert logout(harness) == 0
    assert harness.clock.sleeps == [12]
    assert store.load() is None


def test_retry_after_is_capped_at_a_minute(harness):
    logged_in()
    limited = json_response(429, {}, {"Retry-After": "3600"})
    harness.api.routes[REVOKE] = [limited, httpx.Response(204)]
    assert logout(harness) == 0
    assert harness.clock.sleeps == [60]


def test_a_second_rate_limit_says_the_key_may_still_be_live(harness):
    logged_in()
    harness.api.routes[REVOKE] = json_response(429, {}, {"Retry-After": "1"})
    assert logout(harness) == 1
    assert harness.api.count(REVOKE) == 2
    assert store.load().api_key == KEY
    assert "may still be" in harness.console.err.getvalue()


def test_server_error_keeps_the_file(harness):
    logged_in()
    harness.api.routes[REVOKE] = httpx.Response(500)
    assert logout(harness) == 1
    assert store.load() is not None


def test_logout_without_credentials_is_a_no_op(harness):
    assert logout(harness) == 0
    assert "not logged in" in harness.console.text
    assert harness.api.paths() == []


def test_logout_mentions_an_environment_key_it_does_not_touch(harness, monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    assert logout(harness) == 0
    text = harness.console.text
    assert "BYTERUN_API_KEY" in text and "still valid" in text and KEY not in text


def test_local_only_deletes_the_file_without_a_request(harness):
    logged_in()
    assert logout(harness, "--local-only") == 0
    assert harness.api.paths() == []
    assert store.load() is None
    assert "remains valid" in harness.console.text


def test_local_only_also_removes_a_corrupt_file(harness):
    logged_in()
    store.credentials_path().write_text("garbage")
    assert logout(harness, "--local-only") == 0
    assert not store.credentials_path().exists()


def test_a_corrupt_file_points_to_local_only(harness):
    logged_in()
    store.credentials_path().write_text("garbage")
    assert logout(harness) == 1
    assert "--local-only" in harness.console.err.getvalue()


def test_logout_goes_to_the_host_the_key_was_issued_by(harness):
    logged_in(api_url="https://staging.byterun.io")
    seen = []
    harness.api.routes[REVOKE] = lambda r: (seen.append(str(r.url)), httpx.Response(204))[1]
    assert logout(harness) == 0
    assert seen == ["https://staging.byterun.io/api/agent/keys/self"]


def test_no_command_is_a_usage_error(harness):
    assert main([], harness.runtime) == 2


def test_unknown_command_and_flag_are_usage_errors(harness):
    assert main(["frobnicate"], harness.runtime) == 2
    assert main(["login", "--nope"], harness.runtime) == 2


def test_module_entry_point_prints_help():
    result = subprocess.run([sys.executable, "-m", "byterun", "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "login" in result.stdout and "logout" in result.stdout


def test_version_flag():
    result = subprocess.run([sys.executable, "-m", "byterun", "--version"], capture_output=True, text=True)
    assert byterun.__version__ in result.stdout
