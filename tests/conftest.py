"""Shared fakes: a scripted ByteRun API (httpx.MockTransport), a fake clock and a captured console."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field

import httpx
import pytest

from byterun._runtime import Runtime

API = "https://api.byterun.io"
DEVICE_CODE = "dc_" + "a" * 40
KEY = "brk_ABCD1234_" + "x" * 43
NEW_KEY = "brk_WXYZ9876_" + "y" * 43

START_BODY = {
    "device_code": DEVICE_CODE,
    "user_code": "BCDF-GHJK",
    "verification_uri": "https://byterun.io/device",
    "verification_uri_complete": "https://byterun.io/device?code=BCDF-GHJK",
    "interval": 5,
    "expires_in": 600,
}

ISSUED_BODY = {
    "api_key": NEW_KEY,
    "key_id": "11111111-2222-3333-4444-555555555555",
    "expires_at": "2027-02-27T10:00:00Z",
    "scopes": ["project:read", "project:lifecycle", "exec", "sql"],
    "project_id": "proj-starter",
    "project_name": "starter",
    "organization_id": "org-1",
}


def json_response(status, body=None, headers=None):
    return httpx.Response(status, json=body, headers=headers)


@dataclass
class FakeApi:
    """Answers by 'METHOD /path'. A list is consumed one answer per call (the last one repeats)."""

    routes: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    request_ids: list = field(default_factory=list)  # (route, X-Request-Id sent)
    idem: list = field(default_factory=list)
    sent: list = field(default_factory=list)  # the requests themselves

    def __call__(self, request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path}"
        request.read()
        if request.headers.get("content-type") == "application/octet-stream":
            body = request.content
        else:
            body = json.loads(request.content) if request.content else None
        self.sent.append(request)
        self.calls.append((key, body, request.headers.get("authorization")))
        self.request_ids.append((key, request.headers.get("x-request-id")))
        self.idem.append((key, request.headers.get("idempotency-key")))
        answer = self.routes.get(key)
        assert answer is not None, f"unexpected request {key}"
        if isinstance(answer, list):
            current = answer.pop(0) if len(answer) > 1 else answer[0]
        else:
            current = answer
        if isinstance(current, Exception):
            raise current
        return current(request) if callable(current) else current

    def paths(self):
        return [path for path, _, _ in self.calls]

    def count(self, key):
        return self.paths().count(key)

    def ids_for(self, key):
        return [rid for path, rid in self.request_ids if path == key]

    def keys_for(self, key):
        return [k for path, k in self.idem if path == key]

    def auth_for(self, key):
        return [auth for path, _, auth in self.calls if path == key]

    def body_for(self, key):
        return [body for path, body, _ in self.calls if path == key]


@dataclass
class Clock:
    now: float = 0.0
    sleeps: list = field(default_factory=list)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Console:
    def __init__(self):
        self.out = io.StringIO()
        self.err = io.StringIO()

    @property
    def text(self):
        return self.out.getvalue() + self.err.getvalue()


@dataclass
class Harness:
    api: FakeApi
    clock: Clock
    console: Console
    opened: list
    runtime: Runtime


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))  # what Path.home() reads on Windows
    monkeypatch.delenv("BYTERUN_API_KEY", raising=False)
    monkeypatch.delenv("BYTERUN_API_URL", raising=False)
    return tmp_path


@pytest.fixture
def harness():
    api = FakeApi()
    clock = Clock()
    console = Console()
    opened = []

    def open_url(url):
        opened.append(url)
        return True

    runtime = Runtime(
        transport=httpx.MockTransport(api),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        jitter=lambda: 0.0,
        open_url=open_url,
        hostname=lambda: "devbox",
        stdout=console.out,
        stderr=console.err,
    )
    return Harness(api, clock, console, opened, runtime)
