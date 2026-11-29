"""Where things live: the API host and the credentials file."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from byterun.errors import InvalidConfigError

# API keys are accepted on the API host only. byterun.io is the web UI: it answers a key with a
# redirect to sign-in. The approval page (verification_uri) is on byterun.io; every SDK call is not.
DEFAULT_API_URL = "https://api.byterun.io"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def api_url(override: str | None = None) -> str:
    """The API base URL: argument, then BYTERUN_API_URL, then production. https, or http for loopback."""
    value = override if override is not None else (os.environ.get("BYTERUN_API_URL") or DEFAULT_API_URL)
    parts = urlsplit(value)
    secure = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK)
    if not secure or not parts.hostname:
        raise InvalidConfigError("the ByteRun API URL must start with https:// (http:// only for localhost)")
    return value.rstrip("/")


def credentials_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "byterun" / "credentials.json"
