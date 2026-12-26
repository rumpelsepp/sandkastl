"""The weekly check for a newer image."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sandkastl import cli, updates
from sandkastl.updates import INTERVAL, check_file, installed_commit, notify_update, offer_update, remote_commit

IMAGE = "ghcr.io/example/image:latest"
# logs its calls; the registry has the digest $FAKE_REMOTE, or cannot be reached without one
FAKE_PODMAN = """#!/bin/bash
echo "$1 $2" >> "$FAKE_LOG"
case "$1 $2" in
    "image inspect") [[ -n $FAKE_LOCAL ]] && echo "[\\"ghcr.io/example/image@$FAKE_LOCAL\\"]" ;;
    "manifest create") sleep "${FAKE_DELAY:-0}"; [[ -n $FAKE_REMOTE ]] || { echo "no such host" >&2; exit 125; } ;;
    "manifest inspect") echo "{\\"manifests\\": [{\\"digest\\": \\"$FAKE_REMOTE\\"}]}" ;;
    "manifest rm" | "volume exists" | "container exists" | "rm "* | "create --name") ;;
    "image exists") ;;
    "pull "*) exit "${FAKE_PULL:-0}" ;;
    *) exit 99 ;;
esac
"""


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The log of a podman whose registry has a newer image, on a terminal where the user says yes."""
    podman = tmp_path / "bin/podman"
    podman.parent.mkdir()
    podman.write_text(FAKE_PODMAN)
    podman.chmod(0o755)
    log = tmp_path / "calls"
    log.touch()
    monkeypatch.setenv("PATH", f"{podman.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("FAKE_LOCAL", "sha256:old")
    monkeypatch.setenv("FAKE_REMOTE", "sha256:new")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(updates, "confirm", lambda _: True)
    return log


def test_once_a_week(calls: Path) -> None:
    assert offer_update(IMAGE)
    assert "manifest rm" in calls.read_text()
    assert f"pull {IMAGE}" in calls.read_text()
    calls.write_text("")
    assert not offer_update(IMAGE)
    assert not calls.read_text()
    week_ago = time.time() - INTERVAL
    os.utime(check_file(IMAGE), (week_ago, week_ago))
    assert offer_update(IMAGE)


def test_declined(calls: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "confirm", lambda _: False)
    assert not offer_update(IMAGE)
    assert "pull" not in calls.read_text()
    assert check_file(IMAGE).exists()  # asks again in a week


@pytest.mark.usefixtures("calls")
def test_up_to_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_REMOTE", "sha256:old")
    assert not offer_update(IMAGE)
    assert check_file(IMAGE).exists()


def test_unreachable(calls: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("FAKE_REMOTE", "")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)  # capsys has replaced it
    assert not offer_update(IMAGE)
    assert "no such host" in capsys.readouterr().err
    assert "manifest rm" in calls.read_text()
    assert check_file(IMAGE).exists()


def test_not_pulled_yet(calls: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_LOCAL", "")
    assert not offer_update(IMAGE)
    assert "manifest" not in calls.read_text()
    assert not check_file(IMAGE).exists()


@pytest.mark.parametrize("image", ["localhost/image:latest", "image", f"{IMAGE}@sha256:old"])
def test_nothing_to_ask(calls: Path, image: str) -> None:
    assert not offer_update(image)
    assert not calls.read_text()


def test_no_terminal(calls: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert not offer_update(IMAGE)
    assert not calls.read_text()


def test_timeout(calls: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_DELAY", "1")
    monkeypatch.setattr(updates, "TIMEOUT", 0.1)
    assert not offer_update(IMAGE)
    assert "manifest rm" in calls.read_text()
    assert check_file(IMAGE).exists()


def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> bool:
    """Whether main gets to the start of the sandbox."""
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    monkeypatch.chdir(project)
    started: list[str] = []
    monkeypatch.setattr(cli, "exec_program", lambda *args: started.extend(args))
    monkeypatch.setattr(sys, "argv", ["sandkastl", "--no-limit", "--image", IMAGE, *argv])
    cli.main()
    return bool(started)


def test_main_renews_keeper(calls: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert start(tmp_path, monkeypatch, "run", "make")
    log = calls.read_text()
    assert log.index("pull ") < log.index("rm sandkastl-home-keep") < log.index("create --name")


def test_main_failed_pull(calls: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PULL", "125")
    assert start(tmp_path, monkeypatch, "run", "make")  # with the old image
    assert "rm sandkastl-home-keep" not in calls.read_text()
    assert not check_file(IMAGE).exists()  # asks again at the next start


@pytest.mark.parametrize("argv", [("-n", "run", "make"), ("home", "ssh-key")])
def test_main_does_not_ask(calls: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]) -> None:
    start(tmp_path, monkeypatch, *argv)
    assert "manifest" not in calls.read_text()


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The git repository sandkastl was installed from, on a terminal."""
    for name in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{name}_NAME", "x")
        monkeypatch.setenv(f"{name}_EMAIL", "x@example.com")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    repo = tmp_path / "remote"
    subprocess.run(["git", "init", "--quiet", repo], check=True)
    commit(repo)
    return repo


def commit(repo: Path) -> str:
    subprocess.run(["git", "-C", repo, "commit", "--quiet", "--allow-empty", f"--message={repo}"], check=True)
    head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return head.stdout.strip()


def test_notify_update(remote: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)  # capsys has replaced it
    url = str(remote)
    old = remote_commit(url)
    monkeypatch.setattr(updates, "installed_commit", lambda: (url, old))
    notify_update()
    assert not capsys.readouterr().err  # up to date
    commit(remote)
    notify_update()
    assert not capsys.readouterr().err  # only once a week
    check_file(url).unlink()
    notify_update()
    assert "uv tool upgrade sandkastl" in capsys.readouterr().err


def test_notify_update_unreachable(
    remote: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    url = str(remote / "missing")
    monkeypatch.setattr(updates, "installed_commit", lambda: (url, "0" * 40))
    notify_update()
    assert "no check for updates of sandkastl" in capsys.readouterr().err
    assert check_file(url).exists()


def test_remote_commit_ignores_the_project(remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    other = tmp_path / "other"
    for repo in (project, other):
        subprocess.run(["git", "init", "--quiet", repo], check=True)
    commit(other)
    subprocess.run(["git", "-C", project, "config", f"url.{other}.insteadOf", str(remote)], check=True)
    monkeypatch.chdir(project)
    head = commit(remote)
    assert remote_commit(str(remote)) == head


@pytest.mark.parametrize(
    ("receipt", "origin", "expected"),
    [
        (True, {"url": "u", "vcs_info": {"vcs": "git", "commit_id": "c"}}, ("u", "c")),
        (False, {"url": "u", "vcs_info": {"vcs": "git", "commit_id": "c"}}, None),  # a package manager
        (True, {"url": "u", "vcs_info": {"vcs": "git", "commit_id": "c", "requested_revision": "v1"}}, None),
        (True, {"url": "file:///x", "dir_info": {"editable": True}}, None),
        (True, None, None),  # from PyPI
    ],
)
def test_installed_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt: bool,
    origin: dict[str, object] | None,
    expected: tuple[str, str] | None,
) -> None:
    if receipt:
        (tmp_path / "uv-receipt.toml").touch()
    text = json.dumps(origin) if origin else None
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(updates, "distribution", lambda _: SimpleNamespace(read_text=lambda _: text))
    assert installed_commit() == expected
