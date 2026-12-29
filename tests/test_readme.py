"""Docs as tests (spec N01, be#1051): the README's Python snippets compile, and the complete scripts run.

The scripts run against a fake ByteRun API whose `exec` runs the code in a local namespace, with the project's
files in a temporary folder, so what the README says each script prints is checked against what it prints.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import textwrap
import traceback
from pathlib import Path

import httpx
import pytest

import byterun
from conftest import KEY, json_response

README = Path(__file__).resolve().parent.parent / "README.md"
SNIPPETS = [textwrap.dedent(block) for block in re.findall(r"```python\n(.*?)```", README.read_text("utf-8"), re.S)]
PID = "11111111-1111-1111-1111-111111111111"


def snippet_starting(text: str) -> str:
    matches = [s for s in SNIPPETS if text in s]
    assert len(matches) == 1, f"expected one README snippet containing {text!r}, found {len(matches)}"
    return matches[0]


class LocalProject:
    """Plays the server side of one project: a kernel that keeps state and a folder of files."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.namespace: dict = {}

    def run(self, request):
        code = json.loads(request.content)["code"]
        out = io.StringIO()
        error = None
        cwd = os.getcwd()
        os.chdir(self.folder)
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(code, "<cell>", "exec"), self.namespace)
        except Exception as e:  # a Python exception is a result, as on the server
            error = {"code": "PYTHON_EXCEPTION", "name": type(e).__name__, "value": str(e),
                     "traceback": traceback.format_exception_only(e)}
        finally:
            os.chdir(cwd)
        return json_response(200, {
            "executionId": "exe_" + "a" * 26, "status": "FAILED" if error else "COMPLETED", "executionCount": 1,
            "stdout": out.getvalue(), "stderr": "", "outputs": [], "error": error, "durationMs": 1,
            "truncation": {"stdout": False, "stderr": False, "outputs": False, "outputsOmitted": 0, "error": False},
            "kernelRestarted": False,
        })

    def store(self, request):
        target = self.folder / request.url.params["path"]
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(request.content)
        return json_response(200 if existed else 201, {
            "path": request.url.params["path"], "name": target.name, "sizeBytes": len(request.content),
            "sha256": hashlib.sha256(request.content).hexdigest()})

    def fetch(self, request):
        return httpx.Response(200, content=(self.folder / request.url.params["path"]).read_bytes())


@pytest.fixture
def server(harness, tmp_path, monkeypatch):
    project = LocalProject(tmp_path / "project")
    project.folder.mkdir()
    routes = harness.api.routes
    routes["POST /api/agent/projects/resolve"] = json_response(
        200, {"id": PID, "name": "starter", "slug": "starter", "status": "STOPPED", "created": False})
    routes[f"POST /api/projects/{PID}/ensure-running"] = json_response(
        200, {"projectId": PID, "status": "RUNNING", "ready": True, "retryAfterSeconds": None})
    routes[f"POST /api/projects/{PID}/exec"] = project.run
    routes[f"POST /api/projects/{PID}/stop"] = json_response(200, {"status": "STOPPING"})
    routes[f"PUT /api/projects/{PID}/files/blob"] = project.store
    routes[f"GET /api/projects/{PID}/files/blob"] = project.fetch
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    real = byterun.ByteRun
    monkeypatch.setattr(byterun, "ByteRun", lambda *a, **kw: real(*a, runtime=harness.runtime, **kw))
    monkeypatch.chdir(tmp_path)   # a script's own local files (download to a path) land here
    return harness


def run(script: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(script, "README.md", "exec"), {"__name__": "__main__"})
    return out.getvalue()


@pytest.mark.parametrize("index", range(len(SNIPPETS)))
def test_every_python_snippet_compiles(index):
    compile(SNIPPETS[index], f"README.md snippet {index}", "exec")


def test_the_readme_has_its_snippets():
    assert len(SNIPPETS) >= 5, "the README's python blocks were not found"


def test_the_quickstart_prints_what_the_readme_says(server):
    assert run(snippet_starting('print("Hello from ByteRun!")')) == "Hello from ByteRun!\n42\n"
    assert server.api.count(f"POST /api/projects/{PID}/stop") == 1


def test_state_is_kept_and_an_exception_is_a_result(server):
    printed = run(snippet_starting("state is kept until the project stops"))
    assert printed.splitlines() == ["43", "False FAILED", "ZeroDivisionError division by zero"]


def test_files_round_trip_as_the_readme_says(server, tmp_path):
    printed = run(snippet_starting('project.upload("data/note.txt"'))
    assert printed == "b'HELLO'\n"
    assert (tmp_path / "out.txt").read_bytes() == b"HELLO"
