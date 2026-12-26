"""Messages on the terminal (stderr) and running other programs."""

import os
import shutil
import signal
import sys
from typing import NoReturn

import vtkit.confirm
from vtkit.errors import InputCancelledError, TerminalError
from vtkit.style import style

PROG = "sandkastl"


def colors() -> bool:
    """Colors only on a terminal and not with NO_COLOR (https://no-color.org)."""
    return sys.stderr.isatty() and not os.environ.get("NO_COLOR")


def printable(text: str) -> str:
    """Control and other invisible characters escaped, so a text cannot hide a part of itself or
    control the terminal."""
    return "".join(c if c.isprintable() or c == "\t" else c.encode("unicode_escape").decode() for c in text)


def log(msg: str, *styles: str) -> None:
    """Status output goes to stderr, so stdout stays free for results."""
    # by \n only: splitlines() knows more line ends, which would then not be escaped
    msg = "\n".join(map(printable, msg.split("\n")))
    if styles and colors():
        msg = style(msg, *styles, bold=True)
    print(f"{PROG}: {msg}", file=sys.stderr, flush=True)


def warn(msg: str) -> None:
    log(f"warning: {msg}", "yellow")


def fail(msg: str, code: int = 1) -> NoReturn:
    log(msg, "red")
    raise SystemExit(code)


def confirm(question: str) -> bool:
    """Yes/no question on the terminal; anything but yes means no. vtkit discards what was typed
    before the question: it is no answer to it."""
    try:
        return vtkit.confirm.confirm(printable(question), default=False)
    except InputCancelledError:  # Escape or Ctrl+D
        return False
    except (OSError, TerminalError) as e:
        warn(f"no answer: {e}")
        return False


def require(*programs: str) -> None:
    """Stop with a clear message if one of the programs is not installed."""
    if missing := [p for p in programs if shutil.which(p) is None]:
        fail(f"required program not found: {', '.join(missing)}")


def exec_program(program: str, *args: str) -> NoReturn:
    """Replace this process with the program (it gets the terminal and the exit code).

    Two things os.execv does not do on its own: Python's output buffers are flushed (they
    would be lost), and SIGPIPE/SIGXFSZ, which Python ignores, get their default back;
    ignored signals are inherited, so e.g. `yes | head` would fail with EPIPE instead of
    ending quietly. subprocess does the same with restore_signals=True.
    """
    path = shutil.which(program)
    if path is None:
        fail(f"required program not found: {program}")
    sys.stdout.flush()
    sys.stderr.flush()
    for sig in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(sig, signal.SIG_DFL)
    os.execv(path, [program, *args])
