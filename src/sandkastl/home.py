"""The persistent home: a podman volume, its export and import."""

import os
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from sandkastl.config import HOME, Settings
from sandkastl.term import fail, log

TEMPLATE = ".sandbox-template"  # the entrypoint puts it into every home
# GNU tar instead of `podman volume export`, which skips files it cannot read and still succeeds.
# In podman's user namespace the owner is root, so the archive fits any host UID. The xattrs and
# devices are overlay's marks in the image layers of a Podman in the sandbox; file capabilities
# are left out, they have no effect in there (no-new-privileges).
TAR = ("podman", "unshare", "tar", "--numeric-owner", "--xattrs", "--xattrs-include=user.*")


def keep_args(settings: Settings) -> list[str]:
    """The keeper: never started, it only uses the volume (and the image, so it is renewed after a build)."""
    mount = f"type=volume,src={settings.volume},dst={HOME}"
    return [
        "create",
        "--name",
        settings.keeper,
        "--label",
        "keep=true",
        "--mount",
        mount,
        "--entrypoint=true",
        settings.image,
    ]


def volume_exists(volume: str) -> bool:
    return subprocess.run(["podman", "volume", "exists", volume], check=False).returncode == 0


def create_volume(volume: str) -> None:
    subprocess.run(
        ["podman", "volume", "create", "--label", "keep=true", volume], check=True, stdout=subprocess.DEVNULL
    )


def mountpoint(volume: str) -> str:
    inspect = ["podman", "volume", "inspect", "--format", "{{.Mountpoint}}", volume]
    return subprocess.run(inspect, check=True, capture_output=True, text=True).stdout.strip()


def check_unused(settings: Settings) -> None:
    using = ["podman", "ps", "--quiet", "--filter", f"volume={settings.volume}"]
    if subprocess.run(using, check=True, capture_output=True).stdout.strip():
        fail("a sandbox is running; stop it first, its files may change during the export")


def export_home(settings: Settings, archive: Path) -> None:
    """The home volume as a .tar.zst, mode 0600 (where the file system has modes): it holds logins
    and SSH keys."""
    if not volume_exists(settings.volume):
        fail(f"there is no home volume {settings.volume}")
    if archive.exists():
        fail(f"{archive} already exists")
    if not os.access(archive.parent, os.W_OK | os.X_OK):
        fail(f"{archive.parent} is not a writable directory")
    check_unused(settings)
    tar = [
        *TAR,
        "--sparse",
        "--use-compress-program=zstd --threads=0",
        "-C",
        mountpoint(settings.volume),
        "-cf",
        "-",
        ".",
    ]
    # under another name until it is complete; mkstemp makes it 0600
    with NamedTemporaryFile(dir=archive.parent, prefix=f".{archive.name}.", delete_on_close=False) as part:
        if subprocess.run(tar, stdout=part, check=False).returncode != 0:
            fail("exporting the home failed")
        check_unused(settings)  # none was started meanwhile and still runs
        if archive.exists():
            fail(f"{archive} already exists")
        part.close()
        Path(part.name).rename(archive)
    log(f"home saved to {archive}; it contains logins and SSH keys, unencrypted")


def check_rename() -> None:
    """`podman volume rename` is new in Podman 6.1; without it the import would fail only at its end."""
    version = ["podman", "version", "--format", "{{.Client.Version}}"]
    text = subprocess.run(version, check=True, capture_output=True, text=True).stdout.strip()
    if tuple(int(part) for part in text.split(".")[:2]) < (6, 1):
        fail(f"home import needs Podman 6.1 or newer, this is {text}")


def import_home(settings: Settings, archive: Path) -> None:
    """A new home volume from export_home's archive; an existing one is never touched."""
    if not archive.is_file():
        fail(f"{archive} is not a file")
    check_rename()
    if volume_exists(settings.volume):
        fail(
            f"there is already a home volume {settings.volume}; to delete it with all its data:\n"
            f"  podman rm --ignore {settings.keeper} && podman volume rm {settings.volume}"
        )
    if volume_exists(settings.import_volume):  # never removed here: it may be another import's
        fail(f"another import is running, or one was killed; then: podman volume rm {settings.import_volume}")
    create_volume(settings.import_volume)
    target = mountpoint(settings.import_volume)
    tar = [*TAR, "--use-compress-program=zstd", "-C", target, "-xpf", "-"]
    done = False
    try:
        with archive.open("rb") as f:
            unpacked = subprocess.run(tar, stdin=f, check=False).returncode == 0
        if unpacked and not Path(target, TEMPLATE).is_file():
            fail(f"{archive} is not an exported sandbox home (no {TEMPLATE})")
        if unpacked:  # the rename fails if there is a home by now
            rename = ["podman", "volume", "rename", settings.import_volume, settings.volume]
            done = subprocess.run(rename, check=False, stdout=subprocess.DEVNULL).returncode == 0
    finally:
        if not done:
            subprocess.run(["podman", "volume", "rm", settings.import_volume], check=False, stdout=subprocess.DEVNULL)
    if not done:
        fail("importing the home failed")
    log("home restored; start a sandbox once before `podman volume prune --all`: that protects it")


def ensure_volume(settings: Settings, renew_keeper: bool) -> None:
    """The home volume with the keep label, held by the keeper container."""
    if not volume_exists(settings.volume):
        log(f"creating the home volume {settings.volume}")
        create_volume(settings.volume)
    exists = subprocess.run(["podman", "container", "exists", settings.keeper], check=False).returncode == 0
    if exists and renew_keeper:
        subprocess.run(["podman", "rm", settings.keeper], check=True, stdout=subprocess.DEVNULL)
    if exists and not renew_keeper:
        return
    if subprocess.run(["podman", "image", "exists", settings.image], check=False).returncode != 0:
        log(f"pulling {settings.image}, only this first time; it can be large")
    if subprocess.run(["podman", *keep_args(settings)], check=False, stdout=subprocess.DEVNULL).returncode != 0:
        fail(f"creating the container {settings.keeper} from {settings.image} failed")
