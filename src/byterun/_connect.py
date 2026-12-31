"""``byterun sandbox connect <id>``: this terminal, in raw mode, joined to a sandbox's shell until the shell ends."""

from __future__ import annotations

import os
import shutil
import sys
import threading
from contextlib import contextmanager
from typing import Callable, Iterator

from byterun._runtime import Runtime
from byterun.errors import ConfigurationError

_RESIZE_CHECK = 0.5  # seconds between looks at this terminal's size
_READ = 4096


class Console:
    """This machine's terminal: raw keystrokes in, the sandbox's output out."""

    def interactive(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def size(self) -> "tuple[int, int]":
        size = shutil.get_terminal_size((120, 32))
        return max(1, min(size.columns, 1000)), max(1, min(size.lines, 1000))

    def read(self) -> bytes:
        """Blocks for the next keystrokes; b"" at end of input."""
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        out = sys.stdout.buffer
        out.write(data)
        out.flush()

    @contextmanager
    def raw(self) -> Iterator[None]:
        yield


class _PosixConsole(Console):
    def read(self) -> bytes:
        return os.read(sys.stdin.fileno(), _READ)

    @contextmanager
    def raw(self) -> Iterator[None]:
        import termios
        import tty

        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        tty.setraw(fd)  # Ctrl+C, Ctrl+Z and the rest go to the sandbox's shell, as keystrokes
        try:
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


class _WindowsConsole(Console):
    _VT_INPUT, _VT_OUTPUT, _NO_AUTO_RETURN = 0x0200, 0x0004, 0x0008
    _LINE, _ECHO, _PROCESSED = 0x0002, 0x0004, 0x0001

    def __init__(self) -> None:
        import codecs

        # A UTF-8 character may be split between two pieces of output; the console converts each write on its own.
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        self._kernel = None
        self._half_pair = ""  # a UTF-16 high surrogate whose low half comes in the next read

    def read(self) -> bytes:
        """The console's own reader, not Python's: Python takes a leading Ctrl+Z as end of input and drops the rest
        of the read, where here Ctrl+Z is a keystroke (suspend). b"" only once the console input has gone."""
        import ctypes
        from ctypes import wintypes

        if self._kernel is None:
            self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel.GetStdHandle.restype = wintypes.HANDLE
            self._stdin = self._kernel.GetStdHandle(-10)
        buffer, count = ctypes.create_unicode_buffer(_READ), wintypes.DWORD()
        while True:
            if not self._kernel.ReadConsoleW(self._stdin, buffer, _READ, ctypes.byref(count), None):
                return b""
            if count.value:  # 0 is a read cut short (Ctrl+Break and the like): nothing was typed
                return self._keys_of(buffer[:count.value])

    def _keys_of(self, typed: str) -> bytes:
        text = self._half_pair + typed
        self._half_pair = text[-1] if "\ud800" <= text[-1] <= "\udbff" else ""
        whole = text[:-1] if self._half_pair else text
        return whole.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")

    def write(self, data: bytes) -> None:
        text = self._decoder.decode(data)
        if text:  # whole characters, as bytes: the text layer would turn each \n into \r\n
            out = sys.stdout.buffer
            out.write(text.encode("utf-8"))
            out.flush()

    @contextmanager
    def raw(self) -> Iterator[None]:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.restype = wintypes.HANDLE
        stdin, stdout = kernel.GetStdHandle(-10), kernel.GetStdHandle(-11)
        saved_in, saved_out = wintypes.DWORD(), wintypes.DWORD()
        if not (kernel.GetConsoleMode(stdin, ctypes.byref(saved_in))
                and kernel.GetConsoleMode(stdout, ctypes.byref(saved_out))):
            raise ConfigurationError("byterun sandbox connect needs a Windows console")
        # Keys arrive as the escape sequences a Linux shell expects; Ctrl+C is a keystroke, not a signal here.
        # Output is passed as it is: a bare \n moves down a line and keeps the column, as on Linux.
        raw_in = (saved_in.value | self._VT_INPUT) & ~(self._LINE | self._ECHO | self._PROCESSED)
        raw_out = saved_out.value | self._VT_OUTPUT | self._NO_AUTO_RETURN
        if not kernel.SetConsoleMode(stdin, raw_in):
            raise ConfigurationError("this console cannot pass keys through to a terminal: use Windows Terminal, or "
                                     "Windows 10 version 1809 or later")
        if not kernel.SetConsoleMode(stdout, raw_out):
            kernel.SetConsoleMode(stdin, saved_in.value)
            raise ConfigurationError("this console cannot show a terminal: use Windows Terminal, or Windows 10 "
                                     "version 1809 or later")
        try:
            yield
        finally:
            kernel.SetConsoleMode(stdin, saved_in.value)
            kernel.SetConsoleMode(stdout, saved_out.value)


def this_console() -> Console:
    return _WindowsConsole() if sys.platform == "win32" else _PosixConsole()


def connect(runtime: Runtime, sandbox_id: str, *, console: Console | None = None,
            client_factory: Callable[[Runtime], object] | None = None) -> int:
    """Joins this terminal to the sandbox's shell. Returns the shell's exit code."""
    from byterun._client import ByteRun

    console = console or this_console()
    if not console.interactive():
        runtime.warn("byterun sandbox connect needs an interactive terminal")
        return 2
    with (client_factory or (lambda r: ByteRun(runtime=r)))(runtime) as client:
        try:
            sandbox = client.sandbox.get(sandbox_id)
        except ValueError as malformed:  # an id that is not a sandbox id
            runtime.warn(f"error: {malformed}")
            return 2
        cols, rows = console.size()
        with sandbox.pty(cols=cols, rows=rows) as terminal:
            runtime.warn(f"connected to {sandbox.id}; exit the shell to leave")
            with console.raw():
                _relay(terminal, console, runtime)
            if terminal.exit_code is None:
                runtime.warn("the terminal ended without the shell's exit code")
                return 1
            return terminal.exit_code


def _relay(terminal, console: Console, runtime: Runtime) -> None:
    """Output is written here, on the calling thread, until the terminal ends; keystrokes and size changes go the
    other way from two helper threads, which stop with the process (they block on reads that cannot be cancelled)."""
    ended = threading.Event()

    def keystrokes() -> None:
        while not ended.is_set():
            data = console.read()
            if not data:
                break
            try:
                terminal.send(data)
            except Exception:  # the terminal ended meanwhile; the output side says why
                break

    def sizes() -> None:
        last = console.size()
        while not ended.wait(_RESIZE_CHECK):
            now = console.size()
            if now != last:
                last = now
                try:
                    terminal.resize(*now)
                except Exception:
                    break

    for work in (keystrokes, sizes):
        threading.Thread(target=work, name=f"byterun-{work.__name__}", daemon=True).start()
    try:
        for piece in terminal:
            console.write(piece)
    finally:
        ended.set()
