"""Exceptions raised by the SDK and the CLI. Messages never contain a key, a device code or your code.

"Did my code run?" is answered by the type: ExecutionBusyError, RateLimitedError, AuthenticationError,
PermissionDeniedError, NotFoundError, PlanLimitExceededError, InvalidRequestError, ProjectError,
ConflictError, ConnectionFailedError and ConfigurationError all mean no, as long as exec() raises them before the
server could have accepted the run. Once a run has been accepted, or an answer to the submit was lost, exec() raises
ExecutionOutcomeUnknownError instead, whatever went wrong afterwards (the original error is its __cause__).
ExecutionOutcomeUnknownError means we do not know. ExecutionExpiredError means it ran and the result is gone.
An ExecResult means it ran.
"""

from __future__ import annotations


class ByteRunError(Exception):
    """Base class of every error the SDK raises on purpose."""

    code = "BYTERUN_ERROR"

    def __init__(self, message: str = "", *, code: str | None = None, status_code: int | None = None,
                 request_id: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.status_code = status_code
        self.request_id = request_id

    def __str__(self) -> str:
        # The id is what to quote to support; the code says what kind of failure it was.
        if self.request_id:
            return f"{self.message} (code={self.code}, request_id={self.request_id})"
        return self.message


class ConfigurationError(ByteRunError):
    """Something on this machine is wrong; nothing was sent."""

    code = "CONFIGURATION_ERROR"


class InvalidConfigError(ConfigurationError, ValueError):
    code = "INVALID_CONFIG"


class MissingCredentialsError(ConfigurationError):
    """No key was given, none is in the environment and there is no saved login."""

    code = "NO_CREDENTIALS"


class InvalidCredentialsError(ConfigurationError):
    """The key does not look like a ByteRun key. The value is never echoed."""

    code = "MALFORMED_API_KEY"


class InvalidSourceFileError(ConfigurationError):
    """exec_file was given something that is not a readable UTF-8 .py file. Raised before any request."""

    code = "INVALID_SOURCE_FILE"


class CredentialStoreError(ConfigurationError):
    """The credentials file is corrupt, insecure, unreadable or cannot be written."""

    code = "CREDENTIAL_FILE_ERROR"


class ConnectionFailedError(ByteRunError):
    """The request was not sent (DNS, refused, TLS): safe to try again."""

    code = "CONNECTION_FAILED"


class AuthenticationError(ByteRunError):
    code = "UNAUTHENTICATED"

    def __init__(self, message: str = "", *, reason: str | None = None, credential_source: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.reason = reason  # "revoked", "expired", or what the server said (open set)
        self.credential_source = credential_source  # where the refused key came from


class PermissionDeniedError(ByteRunError):
    code = "FORBIDDEN"

    def __init__(self, message: str = "", *, missing_scope: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.missing_scope = missing_scope


class NotFoundError(ByteRunError):
    """Also what another organization's project looks like."""

    code = "NOT_FOUND"


class ConflictError(ByteRunError):
    """What is there conflicts with what was asked: a file or folder already has the name, or a project exists on other
    compute (``code="PROJECT_COMPUTE_MISMATCH"``). Nothing changed."""

    code = "CONFLICT"


class ConnectionExistsError(ConflictError):
    """A connection of this name already exists in the workspace, in this project or another one.

    Names are unique across the workspace but ``Project.connections()`` lists only this project's, so a name missing
    from that list does not prove the name is free. Nothing was created or changed."""

    code = "CONNECTION_EXISTS"


class AmbiguousProjectError(ByteRunError):
    code = "AMBIGUOUS_PROJECT"


class PlanLimitExceededError(ByteRunError):
    code = "PLAN_LIMIT_EXCEEDED"

    def __init__(self, message: str = "", *, reason: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.reason = reason


class RateLimitedError(ByteRunError):
    """Too many requests; the code did not run."""

    code = "RATE_LIMITED"

    def __init__(self, message: str = "", *, retry_after_seconds: float | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.retry_after_seconds = retry_after_seconds


class InvalidRequestError(ByteRunError):
    code = "INVALID_REQUEST"


class ProjectError(ByteRunError):
    code = "PROJECT_ERROR"


class ProjectNotRunningError(ProjectError):
    code = "PROJECT_NOT_RUNNING"

    def __init__(self, message: str = "", *, status: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.status = status


class ProjectStartFailedError(ProjectError):
    """The start failed. ``crash_reason`` is ByteRun's code for why, for example ``gpu_capacity_unavailable`` (an open
    set), and ``retryable`` whether the same project may start if asked again. Both are None when ByteRun did not say."""

    code = "PROJECT_START_FAILED"

    def __init__(self, message: str = "", *, crash_reason: str | None = None, retryable: bool | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.crash_reason = crash_reason
        self.retryable = retryable


class ProjectStartTimeoutError(ProjectError):
    """The wait ended. The start itself is not cancelled; call start() again to keep waiting."""

    code = "PROJECT_START_TIMEOUT"

    def __init__(self, message: str = "", *, last_state: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.last_state = last_state


class SandboxNotRunningError(ByteRunError):
    """The sandbox is not RUNNING, so the call did not reach it. ``status`` is its state (``PAUSED``, ``CREATING``,
    ``ENDED``...) and ``hint`` what to do; a paused sandbox is not resumed by a command: call ``resume()``."""

    code = "SANDBOX_NOT_RUNNING"

    def __init__(self, message: str = "", *, status: str | None = None, hint: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.status = status
        self.hint = hint


class SandboxCapacityError(ByteRunError):
    """ByteRun has no room for another sandbox right now. Nothing was created; try again after ``retry_after_seconds``."""

    code = "SANDBOX_CAPACITY"

    def __init__(self, message: str = "", *, retry_after_seconds: float | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.retry_after_seconds = retry_after_seconds


class ExecutionBusyError(ByteRunError):
    """Another run is in progress in this project. The code did not run."""

    code = "EXECUTION_BUSY"

    def __init__(self, message: str = "", *, retry_after_seconds: float | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.retry_after_seconds = retry_after_seconds


class ExecutionOutcomeUnknownError(ByteRunError):
    """The request may have reached the server. Do not assume the code did or did not run."""

    code = "OUTCOME_UNKNOWN"

    def __init__(self, message: str = "", *, reason: str | None = None, kernel_restarted: bool | None = None,
                 execution_id: str | None = None, idempotency_key: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.reason = reason
        self.kernel_restarted = kernel_restarted
        self.execution_id = execution_id  # None if the server never said one; use idempotency_key then
        self.idempotency_key = idempotency_key  # the key this exec() call submitted under


class ExecutionExpiredError(ByteRunError):
    """The run finished, but its result is no longer stored (``reason`` is "expired", "evicted" or "result_store_failed").

    The code did run. Submit it again with a new call if you still need the output.
    """

    code = "EXECUTION_EXPIRED"

    def __init__(self, message: str = "", *, reason: str | None = None, execution_id: str | None = None,
                 final_status: str | None = None, **kw) -> None:
        super().__init__(message, **kw)
        self.reason = reason
        self.execution_id = execution_id
        self.final_status = final_status


class ServiceError(ByteRunError):
    code = "SERVICE_ERROR"


class ProtocolError(ByteRunError):
    """An answer we cannot read (for example an HTML page from a firewall)."""

    code = "PROTOCOL_ERROR"


class LoginDeniedError(ByteRunError):
    code = "LOGIN_DENIED"


class LoginExpiredError(ByteRunError):
    code = "LOGIN_EXPIRED"
