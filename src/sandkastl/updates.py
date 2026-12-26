"""The weekly question whether to pull a newer image."""

import hashlib
import json
import secrets
import subprocess
import sys
import time
from pathlib import Path

from sandkastl.project import state_dir
from sandkastl.term import confirm, log, warn

INTERVAL = 7 * 24 * 60 * 60
TIMEOUT = 30  # seconds for the registry to answer


def check_file(image: str) -> Path:
    """Its mtime is the time of the last check."""
    return state_dir() / "update-checks" / hashlib.sha256(image.encode()).hexdigest()


def due(image: str) -> bool:
    file = check_file(image)
    return not file.exists() or time.time() - file.stat().st_mtime >= INTERVAL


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
    if not (sys.stdin.isatty() and sys.stderr.isatty()) or not due(image):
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
    except subprocess.TimeoutExpired:
        warn(f"no check for updates of {image}: the registry does not answer")
    except subprocess.CalledProcessError as e:
        warn(f"no check for updates of {image}: {e.stderr.strip()}")
    # also after a failed check: offline, not every start should wait for the timeout
    file = check_file(image)
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    file.touch()
    return pulled
