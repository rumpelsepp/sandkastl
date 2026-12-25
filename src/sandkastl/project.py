"""The project's own files: .sandkastl.toml and .env.

The sandbox can write to the project, and it may come from somebody else. The config, and the
names of the variables, therefore count only once the user has allowed them on the host. Neither
file may be a symlink: it could lead to any file of the host, whose content would then get into
the sandbox or on the screen.
"""

import difflib
import errno
import hashlib
import os
import stat
import sys
from collections.abc import Iterable
from io import StringIO
from pathlib import Path

from dotenv import dotenv_values
from platformdirs import user_state_path

from sandkastl.config import Layer, env_name, parse, single_line
from sandkastl.term import PROG, confirm, fail, log, printable, warn

CONFIG = ".sandkastl.toml"
DOTENV = ".env"


def state_dir() -> Path:
    """The approved configs. An agent must not get at them (container.check_project)."""
    return user_state_path(PROG)


def find_root(cwd: Path, home: Path) -> Path | None:
    """The git root (not asking git, which would read the repository's config), else cwd; None in
    the home or above it."""
    outside = (home, *home.parents)
    if cwd in outside:
        return None
    for path in (cwd, *cwd.parents):
        if path in outside:
            break
        if (path / ".git").exists():
            return path
    return cwd


def read(path: Path) -> str | None:
    """A regular file; None if there is none. Checked on the open file, so it cannot be swapped."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        reason = (
            "is a symlink, which is not followed (the sandbox could have made it)"
            if e.errno == errno.ELOOP
            else e.strerror
        )
        fail(f"{path} {reason}")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            fail(f"{path} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read()
    finally:
        os.close(fd)
    try:
        return data.decode()
    except UnicodeDecodeError:
        fail(f"{path} is not UTF-8")


def allowed(kind: str, path: Path) -> Path:
    """The file with what the user allowed for the path."""
    return state_dir() / kind / hashlib.sha256(os.fsencode(path)).hexdigest()


def load_allowed(file: Path) -> str:
    return file.read_text(encoding="utf-8", newline="") if file.exists() else ""


def ask(what: str, lines: Iterable[str], file: Path, text: str) -> None:
    """Show the lines, and remember the text in the file if the user allows it."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        fail(f"{what}; run sandkastl there in a terminal to review it")
    log(f"{what}:")
    print("\n".join(f"  {printable(line)}" for line in lines), file=sys.stderr)
    if not confirm("Allow it?"):
        fail("not allowed")
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file.open("w", encoding="utf-8", newline="") as f:
        f.write(text)


def approve(path: Path, text: str) -> None:
    """Ask for a config that is new, has changed or is gone ("") since it was allowed. Gone counts
    too: it may have kept the sandbox away from the common home."""
    file = allowed("projects", path)
    old = load_allowed(file)
    if old == text:
        return
    # not splitlines(): it knows more line ends than TOML, so a comment could look like a setting
    before, after = old.split("\n"), text.split("\n")
    if not old:
        ask(f"{path} is new", after, file, text)
    else:
        # the whole file as context: a line means nothing without its table
        diff = difflib.unified_diff(before, after, lineterm="", n=len(before) + len(after))
        ask(f"{path} {'has changed' if text else 'is gone'}", list(diff)[3:], file, text)


def approve_other_root(root: Path, cwd: Path, home: Path) -> None:
    """Ask when an allowed config around cwd does not apply, because the root is another one: a new
    .git directory would be enough for that."""
    for path in (cwd, *cwd.parents):
        if path == home or path in home.parents:
            break
        other = path / CONFIG
        if path != root and load_allowed(allowed("projects", other)):
            file = allowed("roots", root)
            if load_allowed(file) != str(other):
                ask(f"{root} is a project of its own", [f"{other} does not apply"], file, str(other))
            break


def load_project(root: Path, cwd: Path, home: Path) -> Layer | None:
    path = root / CONFIG
    text = read(path)
    config = parse(text, path, base=root) if text else None  # first: nobody has to review a broken one
    if config and config.secret:
        fail(f"{path}: the commands in [secret] run on the host, so only your own config can have them")
    approve(path, text or "")
    if not config:  # else the user has just seen what applies here
        approve_other_root(root, cwd, home)
    return Layer(str(path), config) if config else None


def load_dotenv(cwd: Path) -> dict[str, str]:
    """The variables in cwd's .env. The user is asked for new names, because some can take over every
    program in the sandbox (PATH, LD_PRELOAD, ANTHROPIC_BASE_URL). Only in cwd: the sandbox sees
    that file anyway, one further up it would not. No interpolation, ${NAME} would take the host's
    variables."""
    path = cwd / DOTENV
    text = read(path)
    if text is None:
        return {}
    env: dict[str, str] = {}
    for name, value in dotenv_values(stream=StringIO(text), interpolate=False).items():
        if value is None:
            continue
        try:
            env_name(name)
        except ValueError as e:
            warn(f"{path}: {printable(name)} {e}, skipped")
            continue
        if single_line(value):
            env[name] = value
        else:
            warn(f"{path}: {name} has more than one line, skipped")
    file = allowed("dotenv", path)
    known = set(load_allowed(file).split())
    if new := sorted(env.keys() - known):
        what = f"{path} sets new variables in the sandbox (--no-dotenv starts without them)"
        ask(what, new, file, "\n".join(sorted(known | env.keys())))
    return env
