"""ByteRun: the official Python SDK for the ByteRun platform (https://byterun.io/).

``byterun login`` / ``byterun logout`` are the command line. In code::

    from byterun import ByteRun
    with ByteRun() as client:
        print(client.project().exec("1 + 1").stdout)
"""

from byterun._client import (
    Allowance, ByteRun, CancelResult, Column, Connection, ExecError, ExecResult, Identity, Output, Project, Schema, SqlResult,
    UploadResult,
)
from byterun.errors import (
    AmbiguousProjectError,
    AuthenticationError,
    ByteRunError,
    ConfigurationError,
    ConflictError,
    ConnectionExistsError,
    ConnectionFailedError,
    CredentialStoreError,
    ExecutionBusyError,
    ExecutionExpiredError,
    ExecutionOutcomeUnknownError,
    InvalidConfigError,
    InvalidCredentialsError,
    InvalidRequestError,
    InvalidSourceFileError,
    LoginDeniedError,
    LoginExpiredError,
    MissingCredentialsError,
    NotFoundError,
    PermissionDeniedError,
    PlanLimitExceededError,
    ProjectError,
    ProjectNotRunningError,
    ProjectStartFailedError,
    ProjectStartTimeoutError,
    ProtocolError,
    RateLimitedError,
    ServiceError,
)

__version__ = "0.0.13"

__all__ = ["ByteRun", "Project", "ExecResult", "ExecError", "Output", "CancelResult", "UploadResult",
           "SqlResult", "Column", "Connection", "Schema", "Identity", "Allowance", "__version__",
           # Every exception, so that `from byterun import ExecutionBusyError` works; byterun.errors has them too.
           "AmbiguousProjectError",
           "AuthenticationError",
           "ByteRunError",
           "ConfigurationError",
           "ConflictError", "ConnectionExistsError",
           "ConnectionFailedError",
           "CredentialStoreError",
           "ExecutionBusyError",
           "ExecutionExpiredError",
           "ExecutionOutcomeUnknownError",
           "InvalidConfigError",
           "InvalidCredentialsError",
           "InvalidRequestError",
           "InvalidSourceFileError",
           "LoginDeniedError",
           "LoginExpiredError",
           "MissingCredentialsError",
           "NotFoundError",
           "PermissionDeniedError",
           "PlanLimitExceededError",
           "ProjectError",
           "ProjectNotRunningError",
           "ProjectStartFailedError",
           "ProjectStartTimeoutError",
           "ProtocolError",
           "RateLimitedError",
           "ServiceError"]
