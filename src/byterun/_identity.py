"""What the key in use is: ``GET /api/agent/whoami``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from byterun.errors import PermissionDeniedError, ProtocolError


@dataclass(frozen=True)
class Allowance:
    """The organization's free allowance, the same numbers the usage page shows."""

    granted_hours: int
    used_hours: float
    remaining_hours: float
    granted_at: datetime
    expires_at: datetime
    expired: bool
    can_start: bool


@dataclass(frozen=True)
class Identity:
    key_id: str
    key_prefix: str  # the 8 characters after brk_; never the secret
    org_id: str | None
    scopes: frozenset[str]
    project_ids: tuple[str, ...] | None  # None: not restricted to projects
    default_project_id: str | None
    expires_at: datetime  # timezone-aware UTC, as are the others
    created_at: datetime
    last_used_at: datetime | None
    allowance: Allowance | None  # None: not on the free allowance

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def require_scopes(self, *scopes: str) -> None:
        """PermissionDeniedError for the first scope the key lacks, so a script can fail before it starts. No request."""
        for scope in scopes:
            if scope not in self.scopes:
                raise PermissionDeniedError(f"this key does not have the '{scope}' permission", missing_scope=scope)


def whoami(client) -> Identity:
    data = client._call("GET", "/api/agent/whoami", safe=True)
    try:
        projects = data.get("project_ids")
        allowance = data.get("allowance")
        return Identity(
            key_id=str(data["key_id"]), key_prefix=str(data["key_prefix"]), org_id=data.get("org_id"),
            scopes=frozenset(data["scopes"]), project_ids=None if projects is None else tuple(projects),
            default_project_id=data.get("default_project_id"), expires_at=_time(data["expires_at"]),
            created_at=_time(data["created_at"]),
            last_used_at=None if data.get("last_used_at") is None else _time(data["last_used_at"]),
            allowance=_allowance(allowance) if allowance and allowance.get("onAllowance") else None)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ProtocolError("ByteRun answered whoami with something unexpected") from None


def _allowance(data: dict) -> Allowance:
    return Allowance(int(data["grantedHours"]), float(data["usedHours"]), float(data["remainingHours"]),
                     _time(data["grantedAt"]), _time(data["expiresAt"]), bool(data["expired"]), bool(data["canStart"]))


def _time(text: str) -> datetime:
    """An ISO-8601 instant. Python 3.10 reads neither ``Z`` nor a fraction that is not 3 or 6 digits."""
    text = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), text.replace("Z", "+00:00"))
    parsed = datetime.fromisoformat(text)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
