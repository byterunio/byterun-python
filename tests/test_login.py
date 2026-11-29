import dataclasses

import httpx
import pytest

from byterun import _credentials as store
from byterun.cli import main

from conftest import (
    API,
    DEVICE_CODE,
    ISSUED_BODY,
    KEY,
    NEW_KEY,
    START_BODY,
    json_response,
)

START = "POST /api/agent/device/code"
TOKEN = "POST /api/agent/device/token"
CANCEL = "POST /api/agent/device/cancel"
RESOLVE = "POST /api/agent/projects/resolve"
REVOKE = "DELETE /api/agent/keys/self"

PENDING = json_response(400, {"error": "authorization_pending"})
ISSUED = json_response(200, ISSUED_BODY)


def run(h, *argv):
    return main(["login", *argv], h.runtime)


def script(h, token, **extra):
    h.api.routes.update({START: json_response(200, START_BODY), TOKEN: token, CANCEL: httpx.Response(204)})
    h.api.routes.update(extra)


def existing(**over):
    cred = store.Credential(
        api_key=KEY, api_url=API, key_id="old", expires_at="2027-01-01T00:00:00Z",
        project_id="p-old", project_name="starter", organization_id="o-1", scopes=["exec"],
    )
    store.save(dataclasses.replace(cred, **over))


def test_happy_path_saves_the_key_and_never_prints_it(harness):
    script(harness, [PENDING, PENDING, ISSUED])
    assert run(harness) == 0
    saved = store.load()
    assert saved.api_key == NEW_KEY and saved.project_name == "starter" and saved.api_url == API
    assert saved.expires_at == "2027-02-27T10:00:00Z" and saved.key_id == ISSUED_BODY["key_id"]
    text = harness.console.text
    assert "BCDF-GHJK" in text and "https://byterun.io/device" in text
    assert "starter" in text and "2027-02-27" in text
    assert NEW_KEY not in text and DEVICE_CODE not in text
    assert harness.api.body_for(START) == [{"deviceName": "CLI on devbox"}]
    assert harness.api.body_for(TOKEN) == [{"device_code": DEVICE_CODE}] * 3
    assert harness.api.auth_for(TOKEN) == [None] * 3  # the poll never carries a credential
    assert harness.clock.sleeps == [5, 5, 5]


def test_opens_the_browser_with_the_prefilled_link_and_still_prints_it(harness):
    script(harness, ISSUED)
    run(harness)
    assert harness.opened == ["https://byterun.io/device?code=BCDF-GHJK"]
    assert "BCDF-GHJK" in harness.console.text


def test_no_browser_flag_only_prints(harness):
    script(harness, ISSUED)
    assert run(harness, "--no-browser") == 0
    assert harness.opened == []
    assert "open this URL on any device" in harness.console.text


def test_browser_that_cannot_open_falls_back_to_printing(harness):
    script(harness, ISSUED)
    harness.runtime.open_url = lambda url: False
    assert run(harness) == 0
    assert "open this URL on any device" in harness.console.text


def test_a_link_that_is_not_http_is_never_opened(harness):
    bad = dict(START_BODY, verification_uri_complete="file:///etc/passwd", verification_uri="javascript:alert(1)")
    script(harness, ISSUED)
    harness.api.routes[START] = json_response(200, bad)
    assert run(harness) == 1
    assert harness.opened == []
    assert "unexpected" in harness.console.err.getvalue()
    assert harness.api.count(TOKEN) == 0


def test_slow_down_adopts_the_servers_interval(harness):
    slow = json_response(400, {"error": "slow_down", "interval": 10})
    script(harness, [slow, PENDING, ISSUED])
    assert run(harness) == 0
    assert harness.clock.sleeps == [5, 10, 10]


def test_denied_stops_and_writes_nothing(harness):
    script(harness, json_response(400, {"error": "access_denied"}))
    assert run(harness) == 1
    assert "denied" in harness.console.err.getvalue()
    assert store.load() is None


def test_expired_by_the_server_stops(harness):
    script(harness, json_response(400, {"error": "expired_token"}))
    assert run(harness) == 1
    assert "expired" in harness.console.err.getvalue() and "byterun login" in harness.console.err.getvalue()


def test_pending_until_the_codes_lifetime_ends_is_expired(harness):
    script(harness, PENDING)
    assert run(harness) == 1
    assert "expired" in harness.console.err.getvalue()
    assert harness.clock.now <= 600 + 5
    assert store.load() is None


def test_invalid_grant_names_the_remedy_for_a_lost_key(harness):
    script(harness, json_response(400, {"error": "invalid_grant"}))
    assert run(harness) == 1
    err = harness.console.err.getvalue()
    assert "Settings" in err and "byterun login" in err


def test_rate_limited_poll_waits_retry_after_and_continues(harness):
    limited = json_response(429, {"error": "slow_down"}, {"Retry-After": "7"})
    script(harness, [limited, ISSUED])
    assert run(harness) == 0
    assert harness.clock.sleeps == [5, 7]


def test_transient_failures_are_retried_with_backoff(harness):
    script(harness, [httpx.ConnectError("down"), httpx.Response(503), ISSUED])
    assert run(harness) == 0
    assert harness.api.count(TOKEN) == 3
    assert all(s >= 5 for s in harness.clock.sleeps)


def test_sustained_network_failure_ends_with_cannot_reach(harness):
    script(harness, httpx.ConnectError("down"))
    assert run(harness) == 1
    assert "cannot reach ByteRun" in harness.console.err.getvalue()
    assert store.load() is None


def test_start_rate_limited_repeatedly_ends_clearly(harness):
    script(harness, ISSUED)
    harness.api.routes[START] = json_response(429, {"error": "slow_down"}, {"Retry-After": "2"})
    assert run(harness) == 1
    assert harness.api.count(START) == 3
    assert "too many" in harness.console.err.getvalue().lower()


def test_start_unreachable_is_cannot_reach(harness):
    script(harness, ISSUED)
    harness.api.routes[START] = httpx.ConnectError("down")
    assert run(harness) == 1
    assert "cannot reach ByteRun" in harness.console.err.getvalue()


def test_ctrl_c_cancels_the_code_and_exits_130(harness):
    script(harness, PENDING)
    harness.runtime.sleep = lambda s: (_ for _ in ()).throw(KeyboardInterrupt())
    assert run(harness) == 130
    assert harness.api.body_for(CANCEL) == [{"device_code": DEVICE_CODE}]
    assert "login cancelled" in harness.console.err.getvalue()
    assert store.load() is None


def test_a_failed_save_revokes_the_key_it_just_received(harness, monkeypatch):
    script(harness, ISSUED, **{REVOKE: httpx.Response(204)})
    monkeypatch.setattr(store, "save", lambda cred: (_ for _ in ()).throw(store.CredentialStoreError("read-only")))
    assert run(harness) == 1
    assert harness.api.auth_for(REVOKE) == [f"Bearer {NEW_KEY}"]
    assert NEW_KEY not in harness.console.text


def test_already_logged_in_makes_no_device_calls(harness):
    existing()
    harness.api.routes[RESOLVE] = json_response(200, {"id": "p-old", "name": "starter", "status": "READY"})
    assert run(harness) == 0
    assert harness.api.paths() == [RESOLVE]
    assert harness.api.auth_for(RESOLVE) == [f"Bearer {KEY}"]
    text = harness.console.text
    assert "already logged in" in text and "starter" in text and "2027-01-01" in text and "--force" in text


def test_shows_the_organization_name_when_the_server_sends_one(harness):
    script(harness, json_response(200, {**ISSUED_BODY, "organization_name": "Acme"}))
    assert run(harness) == 0
    assert "organization Acme)" in harness.console.text
    assert "org-1" not in harness.console.text
    assert store.load().organization_name == "Acme"


@pytest.mark.parametrize("name", [None, "", 7])
def test_falls_back_to_the_organization_id_without_a_usable_name(harness, name):
    script(harness, json_response(200, {**ISSUED_BODY, "organization_name": name}))
    assert run(harness) == 0
    assert "organization org-1)" in harness.console.text


def test_already_logged_in_shows_the_stored_organization_name(harness):
    existing(organization_name="Acme")
    harness.api.routes[RESOLVE] = json_response(200, {"id": "p-old", "name": "starter", "status": "READY"})
    assert run(harness) == 0
    assert "logged in as Acme/starter" in harness.console.text


@pytest.mark.parametrize("reason", ["API_KEY_REVOKED", "API_KEY_EXPIRED", "INVALID_API_KEY"])
def test_a_dead_key_triggers_a_fresh_login(harness, reason):
    existing()
    script(harness, ISSUED, **{RESOLVE: json_response(401, {"error": reason})})
    assert run(harness) == 0
    assert store.load().api_key == NEW_KEY


def test_cannot_verify_the_existing_key_without_a_network(harness):
    existing()
    harness.api.routes[RESOLVE] = httpx.ConnectError("down")
    assert run(harness) == 1
    assert "cannot reach ByteRun" in harness.console.err.getvalue()
    assert store.load().api_key == KEY  # nothing replaced


def test_force_saves_the_new_key_first_then_revokes_the_old_one(harness):
    existing()
    order = []
    script(harness, ISSUED)
    harness.api.routes[REVOKE] = lambda request: (order.append(store.load().api_key), httpx.Response(204))[1]
    assert run(harness, "--force") == 0
    assert RESOLVE not in harness.api.paths()
    assert harness.api.auth_for(REVOKE) == [f"Bearer {KEY}"]
    assert order == [NEW_KEY]  # the new key was already on disk when the old one was revoked
    assert store.load().api_key == NEW_KEY


def test_force_warns_with_the_prefix_when_the_old_key_cannot_be_revoked(harness):
    existing()
    script(harness, ISSUED, **{REVOKE: httpx.ConnectError("down")})
    assert run(harness, "--force") == 0
    text = harness.console.text
    assert "brk_ABCD1234" in text and "Settings" in text
    assert KEY not in text


def test_an_already_dead_old_key_is_not_a_warning(harness):
    existing()
    script(harness, ISSUED, **{REVOKE: json_response(401, {"error": "API_KEY_REVOKED"})})
    assert run(harness, "--force") == 0
    assert "warning" not in harness.console.text.lower()


def test_force_replaces_a_corrupt_credential_file(harness):
    existing()
    store.credentials_path().write_text("garbage")
    script(harness, ISSUED)
    assert run(harness, "--force") == 0
    assert store.load().api_key == NEW_KEY


def test_a_corrupt_file_without_force_is_reported_not_replaced(harness):
    existing()
    store.credentials_path().write_text("garbage")
    assert run(harness) == 1
    assert "--force" in harness.console.err.getvalue()
    assert harness.api.paths() == []


def test_login_uses_the_configured_api_host(harness, monkeypatch):
    monkeypatch.setenv("BYTERUN_API_URL", "https://staging.byterun.io")
    seen = []
    script(harness, ISSUED)
    harness.api.routes[START] = lambda request: (seen.append(str(request.url)), json_response(200, START_BODY))[1]
    run(harness)
    assert seen == ["https://staging.byterun.io/api/agent/device/code"]
    assert store.load().api_url == "https://staging.byterun.io"
