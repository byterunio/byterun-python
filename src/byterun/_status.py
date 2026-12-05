"""`byterun status` (alias `byterun whoami`): which key is used, and what it is."""

from __future__ import annotations

from byterun import _credentials
from byterun._client import ByteRun
from byterun._runtime import Runtime
from byterun.errors import ByteRunError

_SOURCES = {"environment": "the BYTERUN_API_KEY environment variable", "file": "the saved `byterun login`",
            "argument": "an argument"}
_WARN_DAYS = 7


def status(runtime: Runtime) -> int:
    with ByteRun(runtime=runtime) as client:
        source = client.credential_source
        runtime.say(f"Key from      {_SOURCES.get(source, source)}")
        if source == "environment":
            _override_note(runtime)
        me = client.whoami()
    runtime.say(f"Key           brk_{me.key_prefix}")
    runtime.say(f"Organization  {me.org_id or 'none yet'}")
    runtime.say(f"Permissions   {', '.join(sorted(me.scopes)) or 'none'}")
    runtime.say(f"Projects      {'all projects you can open' if me.project_ids is None else ', '.join(me.project_ids) or 'none'}")
    runtime.say(f"Default       {me.default_project_id or 'none'}")
    runtime.say(f"Expires       {me.expires_at:%Y-%m-%d %H:%M} UTC")
    if me.allowance is not None:
        a = me.allowance
        ended = "ended" if a.expired else "ends"
        runtime.say(f"Allowance     {a.remaining_hours:g} of {a.granted_hours} hours left, {ended} {a.expires_at:%Y-%m-%d}")
    days = (me.expires_at - runtime.now()).days  # whole days left
    if days < _WARN_DAYS:
        left = "less than a day" if days < 1 else f"{days} day{'' if days == 1 else 's'}"
        runtime.warn(f"warning: this key expires in {left}; run byterun login")
    return 0


def _override_note(runtime: Runtime) -> None:
    try:
        saved = _credentials.load()
    except ByteRunError as error:
        runtime.warn(f"warning: BYTERUN_API_KEY overrides the saved login, which cannot be read: {error}")
        return
    if saved is not None:
        runtime.warn(f"warning: BYTERUN_API_KEY overrides the saved login ({saved.key_prefix}, project {saved.project_name})")
