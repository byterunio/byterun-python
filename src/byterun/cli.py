"""The `byterun` command: login, logout, status. Exit codes: 0 ok, 1 failure, 2 usage, 130 Ctrl+C."""

from __future__ import annotations

import argparse
import signal
import sys

import byterun
from byterun import _login, _status
from byterun._runtime import Runtime
from byterun.errors import ByteRunError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="byterun", description="Command line for ByteRun (https://byterun.io/).")
    parser.add_argument("--version", action="version", version=f"byterun {byterun.__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    login = commands.add_parser("login", help="log in through your browser and save a key for this machine")
    login.add_argument("--no-browser", action="store_true", help="only print the URL and code")
    login.add_argument("--force", action="store_true", help="log in again even if already logged in")

    logout = commands.add_parser("logout", help="revoke this machine's key and delete the saved credentials")
    logout.add_argument("--local-only", action="store_true", help="only delete the file; the key stays valid")
    commands.add_parser("status", aliases=["whoami"], help="show which key is used, what it may do and when it expires")

    sandbox = commands.add_parser("sandbox", help="work with sandboxes")
    sandbox_commands = sandbox.add_subparsers(dest="sandbox_command", metavar="<command>", required=True)
    connect = sandbox_commands.add_parser("connect", help="open a shell in a sandbox, in this terminal")
    connect.add_argument("sandbox_id", metavar="SANDBOX_ID", help="the sandbox's id, sbx_...")
    return parser


def main(argv: list[str] | None = None, runtime: Runtime | None = None) -> int:
    runtime = runtime or Runtime()
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else 2
    if args.command is None:
        parser.print_usage(runtime.stderr)
        return 2
    try:
        if args.command == "login":
            return _login.login(runtime, force=args.force, open_browser=not args.no_browser)
        if args.command == "logout":
            return _login.logout(runtime, local_only=args.local_only)
        if args.command == "sandbox":
            from byterun._connect import connect

            return connect(runtime, args.sandbox_id)
        return _status.status(runtime)
    except ByteRunError as error:
        runtime.warn(f"error: {error}")
        return _login.EXIT_FAILED
    except KeyboardInterrupt:
        runtime.warn("interrupted")
        return _login.EXIT_INTERRUPTED


def run() -> None:
    _show_what_the_console_can()
    _treat_ctrl_break_as_ctrl_c()
    sys.exit(main())


def _treat_ctrl_break_as_ctrl_c() -> None:
    """On Windows, Ctrl-Break would otherwise kill the process with no message and exit code 0xC000013A; this way
    it is "interrupted" and exit code 130, as with Ctrl-C."""
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal.default_int_handler)


def _show_what_the_console_can() -> None:
    """An organization or project name a console cannot show (Windows cp1252 / cp437 with output redirected)
    is printed with '?' in its place, not as a UnicodeEncodeError traceback."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
