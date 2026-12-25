# ByteRun Python SDK

**Run Python code and AI agents on managed cloud infrastructure from your Python application.**

The official Python SDK for [ByteRun](https://byterun.io/). ByteRun provides remote execution
environments for Python, SQL and AI agents, so you can build your workloads instead of provisioning
and managing the infrastructure they run on. See the [platform overview](https://byterun.io/platform).

> **Early preview.** Versions `0.0.x` are previews: the API may still change between releases. Try ByteRun
> in the [playground on byterun.io](https://byterun.io/), and follow the
> [roadmap](https://byterun.io/roadmap) for what comes next.

## Quickstart

You need a [ByteRun account](https://byterun.io/) and Python 3.10 or newer, on macOS, Linux or Windows
([notes for Windows](#windows)). Running code and starting projects
needs an active trial or plan: once a free trial has ended, `exec()` and `start()` raise
`PlanLimitExceededError`.

**1. Install**

```bash
pip install byterun
python -c "import byterun; print(byterun.__version__)"
```

**2. Log in.** This opens your browser; approve the request and a key is saved on this machine.

```bash
byterun login
byterun status        # shows the key, its permissions and your remaining compute hours
```

**3. Run code.** Save as `hello.py` and run `python hello.py`:

```python
from byterun import ByteRun

with ByteRun() as client:
    project = client.project()                  # the key's default project
    result = project.exec('print("Hello from ByteRun!"); print(6 * 7)')
    print(result.stdout, end="")                # Hello from ByteRun!  /  42
    project.stop()                              # a running project uses compute hours
```

`exec()` starts the project if it is stopped and waits until it is ready. A Python exception comes back
as a result, not a raised error: check `result.ok` and `result.error`.

Leaving the `with` block only closes connections; it never stops the project, so call `project.stop()` yourself.

> **Security.** A key lets code run in your project's container with that project's privileges, including the
> tokens in its environment. ByteRun is not a sandbox for untrusted code: treat the key like a password, and
> revoke it in Settings on byterun.io (or with `byterun logout`) if it leaks. Revoking a key refuses its next
> request; a run already in progress is not stopped, so stop the project too. More in
> [Logging in from the command line](#logging-in-from-the-command-line).

### What this SDK is for

This SDK is meant to be the single Python entry point to ByteRun, so you can work with the
platform from your own code, scripts and services. AI agent execution comes first; other
platform capabilities will be added to the same package rather than split into separate ones.

Available today: projects (start, stop, status), running Python code in them, uploading and
downloading files, SQL on your data connections, and checking what a key is. Planned, in no fixed
order and subject to change: headless jobs, workflows and inference.

### Authentication

`ByteRun()` finds a key in this order: the `api_key=` argument, then the `BYTERUN_API_KEY`
environment variable, then the key `byterun login` saved. For CI, servers and containers, create a
key in Settings, API keys on byterun.io and set `BYTERUN_API_KEY`.

Each feature needs a permission on the key:

| Feature | Permission | In a `byterun login` key |
| ------- | ---------- | ------------------------ |
| `exec`, `exec_file` | `exec` | yes |
| `start`, `stop`, `status` | `project:lifecycle` | yes |
| SQL | `sql` | yes |
| `upload`, `download` | `files` | yes (log in again with `byterun login --force` if you logged in before) |
| Creating projects, choosing compute | `project:create` | no: create a key in Settings |

## Running code

```python
from byterun import ByteRun

with ByteRun() as client:
    project = client.project()
    project.exec("x = 6 * 7; print(x)")
    print(project.exec("print(x + 1)").stdout, end="")  # 43: state is kept until the project stops
    result = project.exec("1 / 0")
    print(result.ok, result.status)                 # False FAILED: a Python exception is a result
    print(result.error.name, result.error.message)  # ZeroDivisionError division by zero
    project.stop()
```

- `exec()` starts the project if it is stopped and waits until it is ready (`auto_start=False` to
  refuse instead). A Python exception or a timeout comes back as a result: check `result.ok`,
  `result.status` and `result.error`. Problems with the request itself raise `ByteRunError`.
- `exec_file("script.py")` runs one local file's text as `exec(text)`; nothing else is uploaded.
- `client.project("name")` picks a project by name, and creates it if the key may create projects.
  Pass `create=False` to get an error instead of a new project when the name does not exist (for
  example, to catch a typo).
- `project.start()`, `project.stop()` and `project.status()` manage the project. `stop()` is never
  done for you: a running project uses your plan's compute hours.

### Timeouts and progress

```python
def show(status):
    print("project is", status)

result = project.exec(
    "train()",
    timeout=600,          # seconds the run itself may take (default 60)
    start_timeout=120,    # seconds to wait for a stopped project to boot (default 300)
    on_status=show,       # called with the project's status while it starts
)
```

- `timeout` limits the run, not the boot. A run that exceeds it comes back as a result with
  `result.ok == False`, not as an exception.
- `start_timeout` limits how long `exec()`, `exec_file()` and `start()` wait for the project to
  become ready. Running out of time raises `ProjectStartTimeoutError`; the start itself carries on, so
  calling `start()` again keeps waiting.
- `on_status` is optional and works on `exec()`, `exec_file()` and `start()`. Use it to show progress
  during a cold start.

### Reliability

- A run is safe to wait for. `exec()` submits it with a key made for that call and polls until it
  finishes, so a dropped connection, a rate limit or a gateway error is retried without running your
  code twice. If the SDK cannot tell whether the code ran, it raises `ExecutionOutcomeUnknownError`
  instead of an error that would say "did not run": the backend restarted mid-run (`reason="lost"`),
  nothing answered before the deadline, the run was accepted but reading its result failed
  (`reason="poll_failed"`), or the answer to the submit was lost and every retry then failed
  (`reason="submit_unconfirmed"`). The original error is its `__cause__`. If the run
  finished but its result is no longer stored, you get `ExecutionExpiredError`.
- Handle an unknown outcome before you run the same work again. It carries `execution_id` (`None` only if
  the server never named one) and `idempotency_key`, the key that call submitted under:

  ```python
  from byterun import ExecutionOutcomeUnknownError

  try:
      result = project.exec("charge_card(customer, 49)")
  except ExecutionOutcomeUnknownError as unknown:
      # The code may have run. Do not just call exec() again.
      print(unknown.reason, unknown.execution_id, unknown.idempotency_key)
  ```
- Ctrl-C asks ByteRun to cancel the run, then raises `KeyboardInterrupt` as usual with a note saying
  whether the run may still be going. `cancel_on_interrupt=False` leaves the run alone.

### Cancelling a run

A project runs one execution at a time, so a run nobody wants blocks every later `exec()` until it
ends. `project.cancel()` stops it from anywhere: another thread, a web request, another process.

```python
import uuid

key = str(uuid.uuid4())            # choose the key first and save it with the task
pool.submit(project.exec, code, timeout=600, idempotency_key=key)
...
outcome = project.cancel(idempotency_key=key)   # or project.cancel(execution_id)
if not outcome.matched:
    ...    # no run of yours under this key (see below)
elif not outcome.finished:
    ...    # asked, but the code has not stopped yet
```

- **What it does.** The kernel gets a `KeyboardInterrupt`, as if you pressed Stop in a notebook. Variables,
  files and side effects up to that point stay; nothing is undone and the kernel is not restarted.
  Cancel never starts a project and never runs code, and it is safe to call again.
- **`execution_id` or `idempotency_key`, exactly one.** An `execution_id` works for anyone who may run code
  in the project. An `idempotency_key` works only with the API key that submitted the run. Pass your own
  key to `exec(..., idempotency_key=key)` (1 to 64 of `A-Za-z0-9._-`, not starting with `srv_`) so you can
  cancel from the first instant, even before the run has an id. Calling `exec` again with the same key and
  the same code returns the recorded result and runs nothing.
- **`matched=False`** means no run of yours was found under that key: a mistyped key, a run submitted with
  another API key, or a run not submitted yet. It never means a run stopped, so check it first. ByteRun
  leaves a marker, so a later `exec` with that key returns `CANCELLED` and runs nothing: the key is
  spent, so use a new one. To stop someone else's run, use its `execution_id`.
- **`wait`** (default 5 seconds) is how long `cancel()` waits for the run to end; it never limits the run.
  Ordinary code stops in well under a second. `wait=0` asks once and returns, usually with
  `status="RUNNING"`.
- **Still running after the wait** (`finished=False`, no exception) means the code has not stopped, for
  example because it catches `KeyboardInterrupt`. It then ends at its `timeout`: ByteRun interrupts it
  again, waits 10 seconds and restarts the kernel, so the run ends `LOST`, its variables are gone, and the
  waiting `exec()` raises `ExecutionOutcomeUnknownError`. `stop()` is the faster hard stop; it also loses
  the kernel's state.
- **The waiting `exec()`** returns a result with `status="CANCELLED"`, `ok=False`, the output produced
  so far and `error.name == "KeyboardInterrupt"`. Code that catches the interrupt and returns ends
  `COMPLETED` instead.
- **Run again right after.** The next `exec` can get one `ExecutionBusyError` while the server releases
  the project. The code did not run: wait `retry_after_seconds` and call it again.
- **Errors.** A connection failure, rate limit or gateway error is retried three times, then raises an
  error saying the cancel is not confirmed. A cancel that was accepted but whose status could not be read
  returns `status="RUNNING"`. Cancelling an asyncio task that wraps `exec`, `SystemExit` and SIGTERM do
  not cancel the run; only Ctrl-C does it for you.


## Choosing the compute

```python
from byterun import ByteRun

with ByteRun() as client:
    project = client.project("training", template="deeplearning-gpu", flavor="gpu_starter")
    print(project.template, project.flavor, project.template_version)
```

- `flavor` is the machine size (`"small"`, `"medium"`, `"gpu_starter"`) and `template` the software image. Both are
  optional and need a project name; leave them out for the default Python project on `small`. A GPU template on
  its own gets its GPU flavor.
- `template_version` picks a version of the template image; leave it out and ByteRun chooses one.
- They apply when the project is created. An existing project is never changed: asking for different compute is a
  `ConflictError` (`code="PROJECT_COMPUTE_MISMATCH"`).
- GPU and `medium` machines need a paid plan (`PlanLimitExceededError`, `reason="gpu_not_allowed"` or
  `"flavor_not_allowed"`). Creating needs the key's `project:create` permission, which `byterun login` keys do not
  include: create such a key in Settings.

## Errors

Every exception can be imported from `byterun`, and they all subclass `ByteRunError`.

```python
from byterun import ByteRun, ProjectStartFailedError

with ByteRun() as client:
    try:
        client.project().start()
    except ProjectStartFailedError as error:
        print(error.crash_reason, error.retryable)   # for example: gpu_capacity_unavailable True
```

`crash_reason` is one of `gpu_capacity_unavailable`, `image_unavailable`, `jupyter_not_ready`,
`too_many_starts`, `start_interrupted` or `launch_failed`; new ones may appear. A failed start is not billed.

## Files

Needs the `files` permission. A `byterun login` key has it; if you logged in before it was added, run
`byterun login --force`. Files do not need the project to be running.

```python
from byterun import ByteRun

with ByteRun() as client:
    project = client.project()
    project.upload("data/note.txt", b"hello", overwrite=True)   # pass bytes, or a pathlib.Path to stream from disk
    project.exec("open('out.txt', 'w').write(open('data/note.txt').read().upper())")
    print(project.download("out.txt"))                 # b'HELLO': the bytes
    project.download("out.txt", "out.txt", overwrite=True)      # or write a local file
```

- Paths are relative to the project's workspace, which is where your code runs. One file per call.
- Nothing is overwritten unless you say `overwrite=True`: a taken name is a `ConflictError` on upload and a
  `FileExistsError` for the local file on download. A download is complete or not there at all.
- Accepted types are common data, text, image and archive formats; notebooks, pickles and executables
  are refused. Size and storage limits depend on your plan (`PlanLimitExceededError` when storage is full).
  They are checked on uploads; files your code writes in the project are not capped by them.

## SQL

Connections are set up in ByteRun. List yours first, then use one of those names in place of `warehouse` below:

```python
from byterun import ByteRun

with ByteRun() as client:
    project = client.project()
    for connection in project.connections():
        print(connection.name, connection.type)
    print(project.schema("warehouse").tables)        # schema -> table -> columns
    result = project.sql("warehouse", "select region, count(*) from sales group by 1", limit=100)
    print(result.columns, result.rows, result.truncated)
    project.exec(f"df = byterun.load_result('{result.result_id}')")   # within about 10 minutes
```

A query returns at most 10,000 rows and about 50 MB (`result.truncated` says when it was cut) and may run
60 seconds. A project runs at most 5 queries at once; past that, or when ByteRun is busy, `sql()` raises
`RateLimitedError`, whose `retry_after_seconds` says when to try again.

- Data connections are set up in ByteRun. The SDK reads their names and types, never hosts or credentials.
- **Connections are read-only by default**, also for code you run with `project.exec()`: query them there with
  `byterun.sql("warehouse", "SELECT ...")`, which returns a pandas DataFrame of at most 10,000 rows. A workspace
  manager can allow direct connections for a connection, and then `exec` has all the rights of its database user,
  including changing and deleting data. An API key cannot turn that on. Connect with a database user that has read
  access only, above all if an AI agent holds `exec`.
- SQL does not need the project to be running. A query the database refuses is a result with
  `ok == False` and `error`. A query is never repeated; if no answer comes back, `ServiceError` says
  it may have run.
- Values are text. SQL `NULL` is `None`, and an empty string stays `""`.

### Creating a connection (for the app that sets a project up)

A key with the `connections:write` permission can add a data connection, private to its project. Give that key to
the application that provisions the project, never to an agent: the agent keeps only `exec` and `sql`.

```python
import os
from byterun import ByteRun, ConnectionExistsError

with ByteRun(api_key=os.environ["PROVISIONER_KEY"]) as client:
    project = client.project()
    try:
        project.create_connection(
            "warehouse", "POSTGRES",
            coordinates={"host": "db.example.com", "port": "5432", "database": "analytics"},  # text, port too
            username="reader", credential=os.environ["WAREHOUSE_PASSWORD"],
        )
    except ConnectionExistsError:
        ...   # the name is taken in this workspace (maybe by another project)
```

- Write-only: you get the name and type back, and the credential is never shown in a message or log.
  ByteRun tries the connection before saving it; one it cannot use is not saved (`InvalidRequestError`,
  code `CONNECTION_UNREACHABLE`). Only the manager of the project's workspace may add one.
- Names are letters, digits and underscores, starting with a letter. They are unique across the whole workspace.
- It is sent once and never repeated. If no answer comes back, a name in `project.connections()` means it was
  created; a name that is missing means unknown (it may belong to another project), so check the workspace's data
  connections in Settings.
- There is no update or delete here. Change or remove a connection in Settings.

## What is my key?

```python
me = ByteRun().whoami()
me.require_scopes("exec", "sql")       # fail early, with the missing permission named
print(me.org_id, sorted(me.scopes), me.expires_at, me.allowance)
```

`byterun status` (or `byterun whoami`) prints the same, says which key is used, and warns when it is
about to expire or when `BYTERUN_API_KEY` overrides your saved login.

## Logging in from the command line

```bash
byterun login     # opens your browser; approve the request, and a key is saved on this machine
byterun logout    # revokes this machine's key and deletes the saved credentials
```

`byterun login` prints a short code and a link, opens the link in your browser and waits. Check
that the code on the page matches the one in your terminal before you approve, and only approve a
login you started. Each machine gets its own key (limited to your starter project, 90 days), so
revoking one never affects another. You can see and revoke keys in Settings on byterun.io. A revoked
key is refused from its next request on; code it already started keeps running until it finishes or the
project stops.

- `--no-browser` only prints the link, for SSH and headless machines: open it on any device.
- `--force` logs in again even if this machine is already logged in. The new key is saved first,
  then the old one is revoked.
- `byterun logout --local-only` only deletes the local file; the key stays valid until revoked.
- Exit codes: `0` success, `1` failure (denied, expired, network), `2` usage error, `130` Ctrl+C.

The key is stored in `~/.config/byterun/credentials.json` (or under `$XDG_CONFIG_HOME`) and is never
printed. On macOS and Linux it is a `0600` file in a `0700` directory. On Windows the file is
`C:\Users\<you>\.config\byterun\credentials.json` and gets your profile folder's permissions: you,
SYSTEM and administrators can read it, other standard users cannot. The SDK talks to `https://api.byterun.io`; set
`BYTERUN_API_URL` (or `ByteRun(base_url=...)`) only to point at another deployment. A key is accepted
on the API host only. The key is looked up in this order: `ByteRun(api_key=...)`, `BYTERUN_API_KEY`,
then the file `byterun login` saved; `client.credential_source` tells you which one was used.

> A key lets code run in your project's container with that project's privileges. ByteRun is not a
> sandbox for untrusted code: treat the key like a password.

## Windows

The SDK and the `byterun` command work on Windows 10 and 11 in PowerShell, cmd.exe and Windows Terminal,
installed with `pip` in a virtual environment (`.venv\Scripts\Activate.ps1` or `activate.bat`) or with
`pipx`. Differences from macOS and Linux:

- **Credentials file:** protected by your profile folder's permissions, not by `0600` (see above). If you set
  `XDG_CONFIG_HOME` to a shared folder, other users of that folder may be able to read the key.
- **A file another program has open** (an antivirus scan, Excel, a second `byterun`) cannot be replaced on
  Windows. `byterun login` and `download(..., overwrite=True)` then fail with a message saying so: close the
  program and try again.
- **Remote paths** may use `\`: `upload("data\\in.csv", ...)` stores `data/in.csv`.
- **`exec_file()`** sends the file with `\n` line endings, as Python itself reads it.
- **Ctrl+Break** stops `byterun login` like Ctrl+C (exit code `130`).
- **Tracebacks** in `ExecError.traceback` keep the kernel's colour codes. Windows Terminal shows colours;
  cmd.exe and Windows PowerShell 5.1 may show the codes as text.
- **Paths longer than 260 characters** work only if
  [long paths are enabled](https://learn.microsoft.com/windows/win32/fileio/maximum-file-path-limitation)
  in Windows.
- **Company proxies:** `HTTPS_PROXY` is honoured. The SDK trusts the certificates that come with Python's
  `certifi` package, not the Windows certificate store: behind a proxy that inspects TLS, set `SSL_CERT_FILE`
  to a file holding your company's root certificate.

## Feedback and contributions

Questions, ideas and bug reports are welcome as
[GitHub issues](https://github.com/byterunio/byterun-python/issues). The API is still being
designed, so please open an issue to discuss before sending a large pull request.

## Links

- Website: <https://byterun.io/>
- Platform: <https://byterun.io/platform>
- Roadmap: <https://byterun.io/roadmap>
- PyPI: <https://pypi.org/project/byterun/>
- Source: <https://github.com/byterunio/byterun-python>

## Naming

| Where                  | Name             |
| ---------------------- | ---------------- |
| PyPI package           | `byterun`        |
| Python import          | `byterun`        |
| GitHub repository      | `byterun-python` |

## License

Copyright 2026 ByteRun.io. Licensed under the [Apache License, Version 2.0](LICENSE). Unless required by applicable law
or agreed to in writing, the software is distributed on an "AS IS" basis, without warranties or
conditions of any kind.
