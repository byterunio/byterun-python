"""Exceptions raised by the SDK and the CLI. Messages never contain a key or a device code."""

from __future__ import annotations


class ByteRunError(Exception):
    """Base class of every error the SDK raises on purpose."""

    code = "BYTERUN_ERROR"


class InvalidConfigError(ByteRunError, ValueError):
    code = "INVALID_CONFIG"


class CredentialStoreError(ByteRunError):
    """The credentials file is corrupt, insecure, unreadable or cannot be written."""

    code = "CREDENTIAL_FILE_ERROR"


class NotLoggedInError(ByteRunError):
    """No key was given, none is in the environment and there is no saved login."""

    code = "NOT_LOGGED_IN"


class ConnectionFailedError(ByteRunError):
    code = "CONNECTION_FAILED"


class RateLimitedError(ByteRunError):
    code = "RATE_LIMITED"


class LoginDeniedError(ByteRunError):
    code = "LOGIN_DENIED"


class LoginExpiredError(ByteRunError):
    code = "LOGIN_EXPIRED"
