"""Questions on the terminal."""

import os
import pty
import select
import subprocess
import sys

import pytest

# exits with 11 for yes and 10 for no; an error would be 1
ASK = "from sandkastl.term import confirm; raise SystemExit(10 + confirm('Sure\\x1b[2J?'))"


@pytest.mark.parametrize(
    ("before", "after", "yes"),
    [
        (b"", b"y", True),
        (b"", b"n", False),
        (b"", b"\r", False),
        (b"", b"\x04", False),  # Ctrl+D
        (b"", b"\xff", False),  # not UTF-8
        (b"y", b"n", False),  # typed before the question
        (b"y\n", b"\r", False),
    ],
)
def test_confirm(before: bytes, after: bytes, yes: bool) -> None:
    terminal, child = pty.openpty()
    output = b""
    # setsid: /dev/tty is the pseudo-terminal
    command = ["setsid", "--ctty", "--wait", sys.executable, "-c", ASK]
    try:
        os.write(terminal, before)
        with subprocess.Popen(command, stdin=child, stdout=child, stderr=child) as process:
            try:
                while b"[y/N] " not in output:
                    assert select.select([terminal], [], [], 10)[0], output
                    output += os.read(terminal, 1024)
                os.write(terminal, after)
                assert process.wait(timeout=10) == 10 + yes
            finally:
                process.kill()
    finally:
        os.close(terminal)
        os.close(child)
    assert b"Sure\\x1b[2J?" in output  # escaped


def test_confirm_without_terminal() -> None:
    result = subprocess.run(
        [sys.executable, "-c", ASK], check=False, capture_output=True, start_new_session=True, stdin=subprocess.DEVNULL
    )
    assert result.returncode == 10  # no
    assert b"no answer" in result.stderr
