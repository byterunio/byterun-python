"""Which key and API host the client uses: argument, then environment, then the saved login."""

from __future__ import annotations

import os
from dataclasses import dataclass

from byterun import _credentials
from byterun._config import api_url as checked_api_url
from byterun.errors import InvalidConfigError, InvalidCredentialsError, MissingCredentialsError

__all__ = ["Resolved", "resolve"]

_KEY_PREFIX = "brk_"


@dataclass(frozen=True)
class Resolved:
    api_key: str
    api_url: str
    source: str  # "argument", "environment" or "file" (the saved `byterun login`)

    def __repr__(self) -> str:
        return f"Resolved(api_key={self.api_key[:12]}..., api_url={self.api_url!r}, source={self.source!r})"


def _checked_key(key: str, where: str) -> str:
    key = key.strip()
    if not key.startswith(_KEY_PREFIX):
        # Never echo the value: it may be a pasted secret of another kind.
        raise InvalidCredentialsError(f"{where} is not a ByteRun API key (keys start with {_KEY_PREFIX})")
    return key


def resolve(api_key: str | None = None, api_url: str | None = None) -> Resolved:
    """Pick the credential. An explicit argument wins, then BYTERUN_API_KEY, then ``byterun login``.

    A key from the argument or the environment goes to ``api_url``, then BYTERUN_API_URL, then
    production. A saved login key is tied to the host that issued it and is never sent anywhere else.
    """
    if api_key is not None:
        return Resolved(_checked_key(api_key, "api_key"), checked_api_url(api_url), "argument")
    from_env = os.environ.get("BYTERUN_API_KEY", "").strip()
    if from_env:
        return Resolved(_checked_key(from_env, "BYTERUN_API_KEY"), checked_api_url(api_url), "environment")
    saved = _credentials.load()
    if saved is None:
        raise MissingCredentialsError(
            "no ByteRun credentials: run `byterun login`, set BYTERUN_API_KEY, or pass api_key="
        )
    wanted = checked_api_url(api_url) if (api_url is not None or os.environ.get("BYTERUN_API_URL")) else None
    if wanted is not None and wanted != saved.api_url.rstrip("/"):
        raise InvalidConfigError(
            f"the saved login is for {saved.api_url}, not {wanted}; set BYTERUN_API_KEY to use a key there"
        )
    return Resolved(saved.api_key, saved.api_url.rstrip("/"), "file")
