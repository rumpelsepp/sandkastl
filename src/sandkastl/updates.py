"""The weekly checks for a newer image and a newer sandkastl."""

import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from importlib.metadata import distribution
from pathlib import Path

from sandkastl.project import state_dir
from sandkastl.term import PROG, confirm, log, warn

INTERVAL = 7 * 24 * 60 * 60
TIMEOUT = 30  # seconds for the server to answer


def check_file(source: str) -> Path:
    """Its mtime is the time of the last check of the source, an image or a git URL."""
    return state_dir() / "update-checks" / hashlib.sha256(source.encode()).hexdigest()


def due(source: str) -> bool:
    """Whether there is a user to tell and the last check is a week ago."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    file = check_file(source)
    return not file.exists() or time.time() - file.stat().st_mtime >= INTERVAL


def checked(source: str) -> None:
    file = check_file(source)
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    file.touch()


def warn_unchecked(source: str, error: OSError | subprocess.SubprocessError) -> None:
    reason = str(error)
    if isinstance(error, subprocess.TimeoutExpired):
        reason = "the server does not answer"
    elif isinstance(error, subprocess.CalledProcessError):
        reason = error.stderr.strip()
    warn(f"no check for updates of {source}: {reason}")


def local_digests(image: str) -> str | None:
    """The digests the local image has in its registry; None if there is no such image."""
    inspect = ["podman", "image", "inspect", "--format", "{{json .RepoDigests}}", image]
    result = subprocess.run(inspect, check=False, capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def remote_digest(image: str) -> str:
    """The digest in the registry. A temporary manifest list, because podman manifest inspect does
    not take a single image; podman loads no layers for it."""
    name = f"sandkastl-check-{secrets.token_hex(4)}"
    create = ["podman", "manifest", "create", name, f"docker://{image}"]
    inspect = ["podman", "manifest", "inspect", name]
    try:
        subprocess.run(create, check=True, capture_output=True, text=True, timeout=TIMEOUT)
        output = subprocess.run(inspect, check=True, capture_output=True, text=True).stdout
    finally:  # a failed create leaves an empty list behind
        subprocess.run(["podman", "manifest", "rm", name], check=False, capture_output=True)
    digest: str = json.loads(output)["manifests"][0]["digest"]
    return digest


def offer_update(image: str) -> bool:
    """Pull a newer image if there is one and the user wants it; asks the registry once a week.
    True if one was pulled. No failure keeps the sandbox from starting with the image it has."""
    registry = image.partition("/")[0]
    if not ("." in registry or ":" in registry) or "@" in image:  # local, a short name or pinned
        return False
    if not due(image):
        return False
    local = local_digests(image)
    if local is None:  # the first start pulls it
        return False
    log(f"checking for an update of {image}")
    pulled = False
    try:
        if remote_digest(image) not in local and confirm(f"There is an update of {image}. Pull it now?"):
            pulled = subprocess.run(["podman", "pull", image], check=False).returncode == 0
            if not pulled:
                warn(f"pulling {image} failed, starting with the old one")
                return False  # asks again at the next start
    except subprocess.SubprocessError as e:
        warn_unchecked(image, e)
    checked(image)  # also after a failed check: offline, not every start should wait for the timeout
    return pulled


def installed_commit() -> tuple[str, str] | None:
    """Git URL and commit of an installation with uv tool that uv tool upgrade can update; None for
    another one (a package manager, a checkout) and for a fixed revision."""
    if not Path(sys.prefix, "uv-receipt.toml").is_file():
        return None
    origin = json.loads(distribution(PROG).read_text("direct_url.json") or "{}")
    vcs = origin.get("vcs_info")
    if not vcs or "requested_revision" in vcs:
        return None
    return origin["url"], vcs["commit_id"]


def remote_commit(url: str) -> str:
    # not in the project: git would read its config, which a sandbox can write and which can run commands
    ls_remote = ["git", "ls-remote", url, "HEAD"]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(ls_remote, check=True, capture_output=True, text=True, timeout=TIMEOUT, cwd="/", env=env)
    return result.stdout.partition("\t")[0]


def notify_update() -> None:
    """Say when there is a newer sandkastl; asks its git server once a week."""
    installed = installed_commit()
    if installed is None:
        return
    url, commit = installed
    if not due(url):
        return
    try:
        if remote_commit(url) != commit:
            log(f"there is an update of {PROG}: uv tool upgrade {PROG}", "yellow")
    except (OSError, subprocess.SubprocessError) as e:  # OSError: no git
        warn_unchecked(PROG, e)
    checked(url)
