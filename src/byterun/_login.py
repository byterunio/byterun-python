"""`byterun login` (RFC 8628-shaped device flow) and `byterun logout`.

The device code and the issued key are secrets: neither is ever printed or put in an error message.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from byterun import _credentials as store
from byterun._api import Api, error_code, retry_after
from byterun._config import api_url
from byterun._runtime import Runtime
from byterun.errors import (
    ByteRunError,
    ConnectionFailedError,
    CredentialStoreError,
    LoginDeniedError,
    LoginExpiredError,
    RateLimitedError,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INTERRUPTED = 130

_START_ATTEMPTS = 3
_MAX_BACKOFF = 60.0
_DASHBOARD_HINT = "Settings > API keys on byterun.io"


@dataclass(frozen=True)
class _Started:
    device_code: str
    user_code: str
    url: str
    interval: float
    expires_in: float


def _unexpected(what: str, response: httpx.Response | None = None) -> ByteRunError:
    status = f" (HTTP {response.status_code})" if response is not None else ""
    return ByteRunError(f"unexpected response from ByteRun: {what}{status}")


def _is_web_url(value: object) -> bool:
    return isinstance(value, str) and urlsplit(value).scheme in ("http", "https") and bool(urlsplit(value).hostname)


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        raise _unexpected("not JSON", response) from None
    if not isinstance(body, dict):
        raise _unexpected("not an object", response)
    return body


# ---------------------------------------------------------------- start and poll


def _start(api: Api, runtime: Runtime) -> _Started:
    device_name = f"CLI on {runtime.hostname()[:64]}"
    for attempt in range(_START_ATTEMPTS):
        response = api.request("POST", "/api/agent/device/code", json={"deviceName": device_name})
        if response.status_code == 429:
            if attempt + 1 < _START_ATTEMPTS:
                runtime.sleep(retry_after(response, 5.0))
            continue
        if response.status_code != 200:
            raise _unexpected("could not start a login", response)
        body = _json(response)
        url = body.get("verification_uri_complete") or body.get("verification_uri")
        if not _is_web_url(url) or not isinstance(body.get("device_code"), str) or not isinstance(body.get("user_code"), str):
            raise _unexpected("the login code or its link is malformed")
        interval, expires_in = body.get("interval", 5), body.get("expires_in", 600)
        if not all(isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0 for n in (interval, expires_in)):
            raise _unexpected("the polling interval is malformed")
        return _Started(body["device_code"], body["user_code"], url, float(interval), float(expires_in))
    raise RateLimitedError("too many login requests from this network; wait a few minutes and run `byterun login` again")


def _poll(api: Api, runtime: Runtime, started: _Started) -> dict:
    """Poll until the key is issued. Returns the issued-key body; raises on denial, expiry or no network."""
    deadline = runtime.monotonic() + started.expires_in
    interval = started.interval
    wait = interval
    failures = 0
    unreachable: ConnectionFailedError | None = None
    while True:
        if runtime.monotonic() >= deadline:
            if unreachable is not None:
                raise ConnectionFailedError(
                    f"{unreachable} - gave up before the code expired. If you approved the login in the "
                    f"browser, a key may have been created: check {_DASHBOARD_HINT}."
                )
            raise LoginExpiredError("the login code expired; run `byterun login` again")
        runtime.sleep(wait)
        wait = interval
        try:
            response = api.request("POST", "/api/agent/device/token", json={"device_code": started.device_code})
        except ConnectionFailedError as error:
            unreachable = error
            failures += 1
            wait = min(interval * 2**failures, _MAX_BACKOFF)
            continue
        status = response.status_code
        if status >= 500:
            unreachable = ConnectionFailedError(f"cannot reach ByteRun at {api.host} (HTTP {status})")
            failures += 1
            wait = min(interval * 2**failures, _MAX_BACKOFF)
            continue
        unreachable, failures = None, 0
        if status == 200:
            return _json(response)
        if status == 429:
            wait = retry_after(response, interval)
            continue
        if status != 400:
            raise _unexpected("could not check the login", response)
        code = error_code(response)
        if code == "authorization_pending":
            continue
        if code == "slow_down":
            asked = _json(response).get("interval")
            interval = float(asked) if isinstance(asked, (int, float)) and asked > interval else interval + 5
            wait = interval
        elif code == "expired_token":
            raise LoginExpiredError("the login code expired; run `byterun login` again")
        elif code == "access_denied":
            raise LoginDeniedError("login was denied")
        elif code == "invalid_grant":
            raise LoginExpiredError(
                "this login code can no longer be used. If you approved it but nothing was saved, an unused "
                f"key may be listed in {_DASHBOARD_HINT}; revoke it, then run `byterun login` again"
            )
        else:
            raise _unexpected("unknown login state", response)


def _credential_from(issued: dict, base_url: str) -> store.Credential:
    try:
        text = {k: issued[k] for k in ("api_key", "key_id", "expires_at", "project_id", "project_name", "organization_id")}
        scopes = issued.get("scopes", [])
    except KeyError as missing:
        raise _unexpected(f"the issued key has no {missing.args[0]}") from None
    if not all(isinstance(v, str) and v for v in text.values()) or not isinstance(scopes, list):
        raise _unexpected("the issued key is malformed")
    name = issued.get("organization_name")  # optional: servers before this field omit it, and it can be null
    return store.Credential(
        api_url=base_url, scopes=scopes, organization_name=name if isinstance(name, str) else "", **text
    )


# ---------------------------------------------------------------- revoke


def _revoke(api: Api, key: str) -> httpx.Response:
    return api.request("DELETE", "/api/agent/keys/self", key=key)


def _revoke_best_effort(runtime: Runtime, base_url: str, key: str) -> bool:
    """True when the key is certainly dead (204, or the server already refuses it)."""
    api = Api(base_url, runtime)
    try:
        return _revoke(api, key).status_code in (204, 401)
    except ConnectionFailedError:
        return False
    finally:
        api.close()


# ---------------------------------------------------------------- login


def _already_logged_in(runtime: Runtime, current: store.Credential) -> bool:
    api = Api(current.api_url, runtime)
    try:
        response = api.request("POST", "/api/agent/projects/resolve", json={}, key=current.api_key)
    finally:
        api.close()
    if response.status_code == 200:
        runtime.say(
            f"You are already logged in as {current.organization_label}/{current.project_name}, key expires "
            f"{current.expires_at[:10]}; use --force to log in again."
        )
        return True
    if response.status_code == 401:
        runtime.say("The saved key is no longer valid; logging in again.")
        return False
    raise _unexpected("could not check the saved key", response)


def login(runtime: Runtime, *, force: bool = False, open_browser: bool = True) -> int:
    current = None
    try:
        current = store.load()
    except CredentialStoreError as error:
        if not force:
            raise CredentialStoreError(f"{error}. Fix it, or run `byterun login --force` to replace it.") from None
    if current is not None and not force and _already_logged_in(runtime, current):
        return EXIT_OK

    base_url = api_url()
    api = Api(base_url, runtime)
    try:
        started = _start(api, runtime)
        _show(runtime, started, open_browser)
        try:
            issued = _poll(api, runtime, started)
        except KeyboardInterrupt:
            _cancel(api, started)
            runtime.warn("login cancelled")
            return EXIT_INTERRUPTED
        credential = _credential_from(issued, base_url)
        _save_or_revoke(runtime, credential)
    finally:
        api.close()

    runtime.say(
        f"Logged in. Project {credential.project_name} (organization {credential.organization_label}); "
        f"key expires {credential.expires_at[:10]}."
    )
    if force and current is not None and current.key_id != credential.key_id:
        if not _revoke_best_effort(runtime, current.api_url, current.api_key):
            runtime.warn(
                f"warning: could not revoke the previous key ({current.key_prefix}). "
                f"Revoke it in {_DASHBOARD_HINT}."
            )
    return EXIT_OK


def _show(runtime: Runtime, started: _Started, open_browser: bool) -> None:
    runtime.say(f"Your login code is  {started.user_code}")
    opened = open_browser and runtime.open_url(started.url)
    if opened:
        runtime.say(f"Opening {started.url} in your browser. Check the code matches, then approve.")
    else:
        runtime.say(f"To sign in, open this URL on any device: {started.url}")
    runtime.say("Only approve if you started this login. Waiting for approval (Ctrl+C to cancel)...")


def _cancel(api: Api, started: _Started) -> None:
    try:
        api.request("POST", "/api/agent/device/cancel", json={"device_code": started.device_code})
    except ByteRunError:
        pass  # best effort: the code expires on its own


def _save_or_revoke(runtime: Runtime, credential: store.Credential) -> None:
    try:
        store.save(credential)
    except CredentialStoreError as error:
        if _revoke_best_effort(runtime, credential.api_url, credential.api_key):
            raise CredentialStoreError(f"{error}. The new key was revoked; nothing was saved.") from None
        raise CredentialStoreError(
            f"{error}. The new key ({credential.key_prefix}) could not be revoked; revoke it in {_DASHBOARD_HINT}."
        ) from None


# ---------------------------------------------------------------- logout


def _env_note(runtime: Runtime) -> None:
    if os.environ.get("BYTERUN_API_KEY"):
        runtime.say(
            "BYTERUN_API_KEY is set. Logout does not touch environment variables; that key is still valid."
        )


def logout(runtime: Runtime, *, local_only: bool = False) -> int:
    if local_only:
        if store.delete():
            runtime.say("Removed the local credentials. The key remains valid until you revoke it in "
                        f"{_DASHBOARD_HINT}.")
        else:
            runtime.say("You are not logged in (there is no credentials file).")
        _env_note(runtime)
        return EXIT_OK

    try:
        current = store.load()
    except CredentialStoreError as error:
        raise CredentialStoreError(f"{error}. Run `byterun logout --local-only` to delete the file.") from None
    if current is None:
        runtime.say("You are not logged in (there is no credentials file).")
        _env_note(runtime)
        return EXIT_OK

    outcome = _revoke_with_retry(runtime, current)
    store.delete()
    runtime.say(f"{outcome} Removed the local credentials.")
    _env_note(runtime)
    return EXIT_OK


def _revoke_with_retry(runtime: Runtime, current: store.Credential) -> str:
    """Revoke the key with itself. Done on 204 or when the server already refuses the key."""
    failure = "the key may still be valid"
    api = Api(current.api_url, runtime)
    try:
        for attempt in range(2):
            try:
                response = _revoke(api, current.api_key)
            except ConnectionFailedError as error:
                raise _revoke_failed(f"{error}") from None
            if response.status_code == 204:
                return f"The key ({current.key_prefix}) was revoked."
            if response.status_code == 401:
                return {
                    "API_KEY_REVOKED": "The key was already revoked.",
                    "API_KEY_EXPIRED": "The key had already expired.",
                }.get(error_code(response) or "", "The key is no longer valid on the server.")
            if response.status_code == 429 and attempt == 0:
                runtime.sleep(retry_after(response, 5.0))
                continue
            raise _revoke_failed(f"ByteRun answered HTTP {response.status_code}")
    finally:
        api.close()
    raise _revoke_failed(failure)  # pragma: no cover - the loop always returns or raises


def _revoke_failed(reason: str) -> ByteRunError:
    return ByteRunError(
        f"could not revoke the key ({reason}). The key may still be valid and the local file is kept. "
        f"Try again, revoke it in {_DASHBOARD_HINT}, or run `byterun logout --local-only` to only delete the file."
    )
