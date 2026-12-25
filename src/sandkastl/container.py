"""The podman command line of a sandbox."""

import hashlib
import os
import secrets
import shlex
import subprocess
from collections.abc import Container, Iterable, Mapping, Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

from platformdirs import user_config_path

from sandkastl.config import HOME, NOT_MOUNTABLE, Mount, Settings, config_file, mountable, single_line
from sandkastl.project import find_root, state_dir
from sandkastl.term import fail

RUNTIME_DIR = "/run/user/1000"  # XDG_RUNTIME_DIR in the container, with gui
# with gui: toolkits use Wayland; no DISPLAY, so nothing falls back to X11
WAYLAND_ENV = {
    "WAYLAND_DISPLAY": "wayland-0",
    "XDG_RUNTIME_DIR": RUNTIME_DIR,
    "XDG_SESSION_TYPE": "wayland",
    "GDK_BACKEND": "wayland",
    "QT_QPA_PLATFORM": "wayland",
    "SDL_VIDEODRIVER": "wayland",
    "MOZ_ENABLE_WAYLAND": "1",
    "ELECTRON_OZONE_PLATFORM_HINT": "wayland",
}
# prints the public keys only; making one is up to you
SSH_KEY = """shopt -s nullglob; keys=(~/.ssh/*.pub)
if ((${#keys[@]})); then cat "${keys[@]}"; exit; fi
echo "no SSH key in the sandbox: make one with sandkastl run ssh-keygen" >&2; exit 1
"""
# the login shell named by $1, if the image has it, else bash
LOGIN_SHELL = 'exec "$(command -v "$1" || echo bash)" -l'
# $1: how to install the command, then the command; installs it into the home if it is missing
INSTALL = """set -e; install=$1; shift
if ! command -v -- "$1" >/dev/null; then
    echo "sandkastl: installing $1" >&2
    bash -euo pipefail -c "$install"
fi
exec "$@"
"""


def env_defaults(values: Mapping[str, str], env: Container[str]) -> list[str]:
    """--env for values that the user's own, in env, replace: --env would win over --env-file."""
    return [f"--env={name}={value}" for name, value in values.items() if name not in env]


def podman_args(
    settings: Settings,
    cwd: Path | None,
    command: tuple[str, ...],
    *,
    tty: bool,
    mounts: Sequence[str] = (),
    env: Container[str] = (),
) -> list[str]:
    """cwd: the project (None: none); mounts: more arguments; env: names of variables that are set
    otherwise."""
    args = [
        "run",
        "--rm",
        "--interactive",
        *(["--tty"] if tty else []),
        "--init",  # catatonit as PID 1: reaps orphaned children, so no zombies pile up
        # unique per container: a PID only means something together with the host it is on
        f"--hostname=sandbox-{secrets.token_hex(3)}",
        # own network namespace: --network=host would expose the host's localhost services and
        # abstract unix sockets (X11, D-Bus) to the sandbox
        # map-guest-addr: Podman would map an address to the host's own one, and with it every service
        # that does not listen on localhost only
        "--network=pasta:--map-guest-addr,none",
        "--http-proxy=false",  # the host's proxy variables may hold a password; pass-env passes them
        # the host user is the container's agent (1000): files in cwd stay the user's
        "--userns=keep-id:uid=1000,gid=1000",
        "--user=1000:1000",
        "--cap-drop=all",
        "--security-opt=no-new-privileges",
        # no SELinux relabelling of the mounted host directories (would change their labels)
        "--security-opt=label=disable",
        "--tz=local",
        "--log-driver=none",  # the terminal shows it all; the journal needs none of it
        *env_defaults({"TERM": os.environ.get("TERM") or "xterm-256color"}, env),
        *env_defaults({"COLORTERM": c} if (c := os.environ.get("COLORTERM")) else {}, env),
        "--mount",
        f"type=volume,src={settings.volume},dst={HOME}",
        # scratch space that goes with the container: an anonymous volume on disk, --rm removes it
        "--mount",
        "type=volume,dst=/ephemeral,U=true",
    ]
    if cwd is not None:
        args += ["--mount", f"type=bind,src={cwd},dst={cwd}", f"--workdir={cwd}"]
    return [*args, *mounts, settings.image, *command]


def walk(path: Path) -> tuple[list[Path], Path]:
    """Every symlink on the way, at any hop, and where the path ends."""
    current, rest = Path("/"), list(reversed(path.parts[1:]))
    links: list[Path] = []
    while rest and len(links) < 100:  # a loop
        part = rest.pop()
        if part == "..":
            current = current.parent
        elif (step := current / part).is_symlink():
            links.append(step)
            target = step.readlink()
            current = Path("/") if target.is_absolute() else current
            rest += reversed(target.parts[1:] if target.is_absolute() else target.parts)
        else:
            current = step
    return links, current


def leaves(path: Path, root: Path) -> bool:
    """Whether the path leaves the project by a symlink in it."""
    links, target = walk(path)
    return any(link.is_relative_to(root) for link in links) and not target.is_relative_to(root)


def check_source(src: Path, root: Path | None) -> Path:
    """The source without symlinks. It must not leave the project by one: an agent could have put it
    there, and it could lead to any file of the host."""
    try:
        target = src.resolve(strict=True)
    except OSError as e:
        fail(f"mount: {src}: {e.strerror}")
    if not mountable(target):
        fail(f"mount: {target} {NOT_MOUNTABLE}")
    if root and leaves(src, root):
        fail(f"mount: {src} leads out of the project by a symlink, to {target}")
    return target


def guarded() -> list[Path]:
    """The config and state of sandkastl and the config of git, with every symlink on the way: who
    can write there can run commands on the host or give the next sandbox more access."""
    config = config_file()
    paths = (config, config.parent, state_dir(), user_config_path("git") / "config", Path.home() / ".gitconfig")
    found: list[Path] = []
    for path in paths:
        links, target = walk(path)
        found += [path, *links, target]
    return found


def overlaps(path: Path, others: Iterable[Path]) -> bool:
    return any(path.is_relative_to(other) or other.is_relative_to(path) for other in others)


def content_file(content: str) -> Path:
    """The content as a file of the host, named by its hash: running sandboxes keep theirs when the
    config changes. In the state directory, which no sandbox gets."""
    data = content.encode()
    path = state_dir() / "files" / hashlib.sha256(data).hexdigest()
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as f:
            f.write(data)
            f.close()
            Path(f.name).rename(path)  # never a half-written one
    return path


def mount_args(mounts: Sequence[Mount], root: Path | None = None) -> list[str]:
    """The mounts of the config; root: the project."""
    args: list[str] = []
    for mount in mounts:
        options = "" if mount.writable else ",ro=true"
        src = check_source(mount.src, root) if mount.src else content_file(mount.content or "").resolve()
        if mount.writable and overlaps(src, guarded()):
            fail(f"mount: {src} must not be writable, it has the config of sandkastl or git")
        args += ["--mount", f"type=bind,src={src},dst={mount.dst}{options}"]
    return args


def pass_env_args(names: Iterable[str]) -> list[str]:
    """--env for the host variables that are set. Podman takes the values from its environment: on
    the command line, other users could see them."""
    return [f"--env={name}" for name in names if name in os.environ]


def read_secrets(settings: Settings, home: Path) -> dict[str, str]:
    """The variables of env-secret: what the commands print, e.g. from a password manager. They run
    on the host, in the home: in the project, a tool could read settings that an agent wrote (git,
    for one, does)."""
    env: dict[str, str] = {}
    for name, secret in settings.env_secret.items():
        command = settings.secrets.get(secret)
        if command is None:
            fail(f"env-secret {name}: your config has no secret {secret}")
        try:
            result = subprocess.run(command, cwd=home, stdout=subprocess.PIPE, text=True, check=False)
        except OSError as e:
            fail(f"secret {secret}: {command[0]}: {e.strerror}")
        if result.returncode != 0:
            fail(f"secret {secret}: {command[0]} failed with exit code {result.returncode}")
        value = result.stdout.rstrip("\n")
        if not value or not single_line(value):
            fail(f"secret {secret}: {command[0]} must print one line")
        env[name] = value
    return env


def env_file_args(env: Mapping[str, str]) -> list[str]:
    """The variables as a file in memory that podman inherits: not on the command line, where other
    users could see them, and no file to clean up. Any --env wins over it."""
    if not env:
        return []
    fd = os.memfd_create("sandkastl-env", 0)  # no MFD_CLOEXEC
    with open(fd, "w", encoding="utf-8", closefd=False) as f:
        f.writelines(f"{name}={value}\n" for name, value in env.items())
    os.lseek(fd, 0, os.SEEK_SET)
    return [f"--env-file=/dev/fd/{fd}"]


def wayland_socket() -> Path | None:
    """The host's Wayland socket (WAYLAND_DISPLAY: a name in XDG_RUNTIME_DIR or a path), None
    without a Wayland session (e.g. over SSH)."""
    display = os.environ.get("WAYLAND_DISPLAY")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not display or not (runtime or display.startswith("/")):
        return None
    socket = Path(display) if display.startswith("/") else Path(runtime or "") / display
    if not socket.is_socket():
        return None
    if not mountable(socket):
        fail(f"Wayland socket {socket} {NOT_MOUNTABLE}")
    return socket


def gui_args(socket: Path, env: Container[str] = ()) -> list[str]:
    """Wayland and the GPU: a private runtime dir with only the Wayland socket in it."""
    args = [
        "--mount",
        f"type=tmpfs,dst={RUNTIME_DIR},tmpfs-mode=0700,U=true",
        "--mount",
        f"type=bind,src={socket},dst={RUNTIME_DIR}/{WAYLAND_ENV['WAYLAND_DISPLAY']}",
        *env_defaults(WAYLAND_ENV, env),
    ]
    # only the render nodes: the others can also control the screen
    return [*args, *(f"--device={node}" for node in sorted(Path("/dev/dri").glob("renderD*")))]


def podman_in_podman_args() -> list[str]:
    """What Podman in the sandbox needs: /proc unmasked (to mount a proc for the inner
    containers), CAP_SYS_CHROOT (the seccomp profile allows chroot only with it; image layers
    are unpacked in a chroot), a tun device (pasta, the inner network), and /var/tmp on a
    volume (buildah puts an overlay there, which does not work on the container's overlay)."""
    return [
        "--security-opt=unmask=ALL",
        "--cap-add=SYS_CHROOT",
        "--device=/dev/net/tun",
        "--mount",
        "type=volume,dst=/var/tmp,U=true",
    ]


# not for projects: system files, devices and sockets (D-Bus, X11, Podman)
SYSTEM = ("/dev", "/etc", "/proc", "/run", "/sys", "/usr", "/boot")
REMOVABLE = "/run/media"


def check_project(cwd: Path, home: Path) -> None:
    """Only a project directory, because it is writable in the sandbox. The home has the user's keys,
    its hidden directories programs, settings and logins, with which an agent could run code on the
    host or give itself more access."""
    if cwd == home or cwd in home.parents:
        fail("run it in a project directory, not in your home or above it")
    if cwd.is_relative_to(home) and cwd.relative_to(home).parts[0].startswith("."):
        fail(f"run it in a project directory; {cwd} is in a hidden directory of your home")
    if any(cwd.is_relative_to(d) for d in SYSTEM) and Path(REMOVABLE) not in cwd.parents:
        fail(f"run it in a project directory; {cwd} belongs to the system")
    if cwd == Path("/tmp") or (cwd.is_relative_to("/tmp") and cwd.parts[2].startswith(".")):
        fail(f"run it in a project directory; {cwd} has sockets of the host")
    if overlaps(cwd, guarded()):
        fail(f"run it in a project directory; {cwd} has the config of sandkastl or git")
    if not mountable(cwd):
        fail(f"{cwd} {NOT_MOUNTABLE}")


def check_way(cwd: Path, home: Path) -> None:
    """The shell's way to cwd must not leave a repository by a symlink in it: `cd frontend` could lead
    out of it, to where an agent or the repository's author wants the next sandbox to be."""
    way = Path(os.environ.get("PWD", ""))
    if not way.is_absolute() or way == cwd or not way.exists() or not way.samefile(cwd):
        return
    for link in walk(way)[0]:
        root = find_root(link.parent, home)
        if root and (root / ".git").exists() and not cwd.is_relative_to(root):
            fail(f"{link} is a symlink in {root} that leads out of it; to start there: cd {cwd}")


def clean_path(root: Path | None) -> None:
    """No programs of the project for podman, systemctl and the commands of secrets, e.g. from its
    virtual environment: they run on the host."""
    directories = [Path(d) for d in os.environ.get("PATH", os.defpath).split(os.pathsep)]
    kept = [
        d
        for d in directories
        if d.is_absolute() and not (root and (d.is_relative_to(root) or d.resolve().is_relative_to(root)))
    ]
    os.environ["PATH"] = os.pathsep.join(map(str, kept))


# $1: destination (relative: to the home; a trailing / makes the directory), then the sources
IMPORT = """set -e; dest=$1; shift
[[ $dest == /* ]] || dest=$HOME/$dest
if [[ $dest == */ ]]; then mkdir -p -- "$dest"; fi
cp -rv --preserve=mode,timestamps {update} -- "$@" "$dest"
"""


def import_args(
    sources: Sequence[Path], dest: str, force: bool, root: Path | None = None
) -> tuple[list[str], tuple[str, ...]]:
    """Read-only mounts of the host sources and the cp command that copies them into the home."""
    mounts: list[str] = []
    targets: list[str] = []
    for i, src in enumerate(sources):
        if not mountable(src):
            fail(f"{src} {NOT_MOUNTABLE}")
        target = f"/import/{i}/{src.name}"  # the name stays the source's, as with cp
        mounts += ["--mount", f"type=bind,src={check_source(src, root)},dst={target},ro=true"]
        targets.append(target)
    script = IMPORT.format(update="" if force else "--update=none-fail")
    return mounts, ("bash", "-c", script, "import", dest, *targets)


def shell_command(host_shell: str | None) -> tuple[str, ...]:
    """The host's $SHELL (by name, e.g. fish) as an interactive login shell, falling back to bash."""
    name = Path(host_shell).name if host_shell else "bash"
    return ("/bin/sh", "-c", LOGIN_SHELL, "sh", name)


def profile_command(settings: Settings, args: Sequence[str]) -> tuple[str, ...]:
    command = (*(settings.command or ()), *args)
    return ("bash", "-c", INSTALL, "sandkastl", settings.install, *command) if settings.install else command


def update_command(profiles: Iterable[Settings]) -> tuple[str, ...]:
    """Updates what is in the home, not what the image has. One that fails does not stop the others,
    but shows in the exit code."""
    updates = [(p.command[0], p.update) for p in profiles if p.command and p.update]
    lines = [
        f"if [[ $(command -v {shlex.quote(name)}) == ~/* ]]; then bash -c {shlex.quote(update)} || status=1; fi"
        for name, update in [*updates, ("rustup", "rustup update")]
    ]
    return ("bash", "-c", "\n".join(["status=0", *lines, "exit $status"]))
