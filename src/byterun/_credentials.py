"""The credentials file: version 1, written atomically, never printed. 0600 in a 0700 directory on macOS and Linux;
on Windows it keeps the permissions of the profile folder it is in (the user, SYSTEM and administrators)."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from byterun._config import credentials_path
from byterun.errors import CredentialStoreError

__all__ = ["Credential", "CredentialStoreError", "credentials_path", "delete", "load", "save"]

_VERSION = 1


@dataclass(frozen=True)
class Credential:
    api_key: str
    api_url: str
    key_id: str
    expires_at: str
    project_id: str
    project_name: str
    organization_id: str
    scopes: list
    organization_name: str = ""  # display only; empty when the server did not send one

    @property
    def organization_label(self) -> str:
        """What to show for the organization: its name, or the id when there is no name."""
        return self.organization_name or self.organization_id

    @property
    def key_prefix(self) -> str:
        """The part of the key that is safe to show: 'brk_' plus the 8-character identifier."""
        return self.api_key[:12]


def _fail(path: Path, problem: str) -> CredentialStoreError:
    return CredentialStoreError(f"credentials file {path}: {problem}")


def load() -> Credential | None:
    """The stored credential, or None when there is no file. Refuses a corrupt or readable-by-others file."""
    path = credentials_path()
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _fail(path, f"cannot be read ({error.strerror})") from None
    if sys.platform != "win32" and mode & 0o077:
        raise _fail(path, f"is readable by other users (mode {mode:04o}); run: chmod 600 {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _fail(path, "is not valid JSON") from None
    if not isinstance(data, dict) or data.get("version") != _VERSION:
        raise _fail(path, "has an unsupported format")
    try:
        values = {f.name: data[f.name] for f in fields(Credential) if f.name != "organization_name"}
    except KeyError as missing:
        raise _fail(path, f"is missing {missing.args[0]!r}") from None
    text_fields_ok = all(isinstance(v, str) for name, v in values.items() if name != "scopes")
    if not text_fields_ok or not isinstance(values["scopes"], list):
        raise _fail(path, "has fields of the wrong type")
    name = data.get("organization_name", "")
    if not isinstance(name, str):
        raise _fail(path, "has fields of the wrong type")
    return Credential(organization_name=name, **values)


def save(credential: Credential) -> None:
    """Write the credential: temp file (0600 on macOS and Linux) in the same directory, fsync, then rename over it."""
    path = credentials_path()
    temp = None
    try:
        if not path.parent.exists():
            path.parent.mkdir(parents=True)
            if sys.platform != "win32":
                path.parent.chmod(0o700)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".credentials-")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": _VERSION, **asdict(credential)}, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError as error:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass
        raise _fail(path, f"cannot be written ({error.strerror or error}){_remedy(error)}") from None


def delete() -> bool:
    """Remove the file. False when there was none."""
    path = credentials_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise _fail(path, f"cannot be deleted ({error.strerror}){_remedy(error)}") from None
    return True


def _remedy(error: OSError) -> str:
    """What the user can do about a refused write or delete. On Windows a file another program has open, or one
    marked read-only, cannot be replaced or removed."""
    if not isinstance(error, PermissionError):
        return ""
    return "; close any program that has it open (another byterun, an antivirus scan), clear its read-only flag, then try again"
