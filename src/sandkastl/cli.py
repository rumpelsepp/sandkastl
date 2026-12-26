"""Run a command, a shell or an AI agent in a Podman container of its own.

  sandkastl shell                         your $SHELL
  sandkastl run make test                 a command
  sandkastl profile claude --continue     an agent; everything after its name is its own
  sandkastl wrapper claude                print a script that runs the profile
  sandkastl home copy SRC... DEST         copy files into the sandbox home
  sandkastl config                        what is set, and where

Options for the sandbox go before the subcommand: sandkastl --gui run firefox

The sandbox has its own persistent home. From the host it sees only the current directory
(read-write) and what the config mounts: yours
(~/.config/sandkastl/config.toml) and, once you allowed it, the project's (.sandkastl.toml in
the git root). Details: README.md.
"""

import argparse
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from pydantic import ValidationError

from sandkastl.config import BUILTIN, Config, Layer, Settings, create_user, load_user, problems, profiles, resolve
from sandkastl.container import (
    SSH_KEY,
    check_project,
    check_way,
    clean_path,
    env_file_args,
    gui_args,
    import_args,
    mount_args,
    pass_env_args,
    podman_args,
    podman_in_podman_args,
    profile_command,
    read_secrets,
    shell_command,
    update_command,
    wayland_socket,
)
from sandkastl.home import ensure_volume, export_home, import_home, volume_exists
from sandkastl.limits import (
    MEMORY,
    SLICE,
    cpu_count,
    current_limits,
    default_cpus,
    limit_command,
    memory_size,
    set_limits,
)
from sandkastl.project import find_root, load_dotenv, load_project
from sandkastl.term import PROG, exec_program, fail, log, printable, require, warn
from sandkastl.updates import notify_update, offer_update


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    p.add_argument("-n", "--dry-run", action="store_true", help="print the podman command, start nothing")
    p.add_argument("--image", metavar="IMAGE", help="another image")
    p.add_argument("--volume", metavar="NAME", help="another home (a podman volume, made when missing)")
    flag = argparse.BooleanOptionalAction
    p.add_argument("--gui", action=flag, help="pass in Wayland and the GPU (clipboard, windows)")
    p.add_argument("--podman", action=flag, help="let Podman run in the sandbox (less isolation)")
    p.add_argument("--dotenv", action=flag, help="set the variables of ./.env")
    p.add_argument("--limit", action=flag, default=True, help="limit CPU and memory of all sandboxes together")
    p.add_argument(
        "--cpus", type=cpu_count, metavar="N", help=f"CPUs for all sandboxes together (initially {default_cpus()})"
    )
    p.add_argument(
        "--memory",
        type=memory_size,
        metavar="SIZE",
        help=f"RAM for all sandboxes together, e.g. 16G (initially {MEMORY}%)",
    )
    actions = p.add_subparsers(dest="action", metavar="SUBCOMMAND", title="subcommands")
    actions.add_parser("shell", help="run your $SHELL")
    run = actions.add_parser("run", help="run a command")
    run.add_argument("command", metavar="CMD")
    run.add_argument("args", nargs=argparse.REMAINDER, metavar="ARGS")
    profile = actions.add_parser("profile", help="run a profile, e.g. an agent; without NAME: list them")
    profile.add_argument("name", nargs="?", metavar="NAME")
    profile.add_argument("args", nargs=argparse.REMAINDER, metavar="ARGS")
    wrapper = actions.add_parser("wrapper", help="print a script that runs a profile")
    wrapper.add_argument("name", metavar="NAME")
    actions.add_parser("update", help="pull the image, update the home")
    config = actions.add_parser("config", help="show what is set, and where")
    config.add_argument("name", nargs="?", metavar="PROFILE")
    home = actions.add_parser("home", help="the persistent home")
    parts = home.add_subparsers(dest="part", metavar="SUBCOMMAND", required=True)
    copy = parts.add_parser("copy", help="copy host files into the home (DEST/ makes the directory)")
    copy.add_argument("-f", "--force", action="store_true", help="replace what exists there")
    copy.add_argument("sources", nargs="+", metavar="SRC")
    copy.add_argument("dest", metavar="DEST")
    parts.add_parser("ssh-key", help="print its public SSH keys")
    export = parts.add_parser("export", help="save the home as FILE (.tar.zst)")
    export.add_argument("file", type=Path, metavar="FILE")
    import_ = parts.add_parser("import", help="make the home from an exported FILE")
    import_.add_argument("file", type=Path, metavar="FILE")
    argv = sys.argv[1:] if argv is None else argv
    args = p.parse_args(argv)
    # argparse drops a -- in front of the remaining arguments, but it is the command's
    if args.action in ("run", "profile") and argv[-len(args.args) - 1] == "--":
        args.args.insert(0, "--")
    if args.action is None:
        p.print_help()
        p.exit()
    if args.dry_run and args.action == "home" and args.part in ("export", "import"):
        p.error("--dry-run does not work with home export and home import")
    if args.action == "wrapper" and argv[0] != "wrapper":  # they would silently be missing in the script
        p.error("wrapper takes no options; set them for the profile in the config")
    return args


def load_layers(args: argparse.Namespace, home: Path, cwd: Path, root: Path | None) -> list[Layer]:
    try:
        flags = Config(image=args.image, volume=args.volume, gui=args.gui, podman=args.podman, dotenv=args.dotenv)
    except ValidationError as e:
        fail(f"command line:\n{problems(e)}")
    layers = [Layer("built-in", BUILTIN), load_user(), load_project(root, cwd, home) if root else None]
    return [*(layer for layer in layers if layer), Layer("command line", flags)]


def resolve_profile(layers: Sequence[Layer], name: str) -> Settings:
    settings = resolve(layers, name)
    if name not in profiles(layers):
        fail(f"there is no profile {name}, only {', '.join(profiles(layers))}")
    if settings.command is None:
        fail(f"the profile {name} has no command")
    return settings


def table(rows: Sequence[tuple[str, ...]]) -> str:
    rows = [tuple(map(printable, row)) for row in rows]
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return "\n".join("  ".join(f"{c:{w}}" for c, w in zip(row, widths, strict=True)).rstrip() for row in rows)


def move_home(args: argparse.Namespace, settings: Settings) -> None:
    require("podman", "tar", "zstd")
    for sig in (signal.SIGTERM, signal.SIGHUP):  # clean up as on Ctrl+C
        signal.signal(sig, lambda signum, _: sys.exit(128 + signum))
    if args.part == "export":
        export_home(settings, args.file)
    else:
        import_home(settings, args.file)


def pull(image: str) -> None:
    """The newest image; one built locally has no registry to ask."""
    if image.startswith("localhost/"):
        log(f"{image} is a local image, not pulled")
    elif subprocess.run(["podman", "pull", image], check=False).returncode != 0:
        fail(f"pulling {image} failed")


def update(layers: Sequence[Layer], extra: Sequence[str], dry_run: bool) -> int:
    """Every image, and every home that a profile has of its own."""
    general = resolve(layers)
    homes: dict[tuple[str, str], list[Settings]] = {(general.image, general.volume): []}
    for name in profiles(layers):
        settings = resolve(layers, name)
        homes.setdefault((settings.image, settings.volume), []).append(settings)
    if not dry_run:
        for image in dict.fromkeys(image for image, _ in homes):
            pull(image)
    status = 0
    for (_, volume), members in homes.items():
        settings = members[0] if members else general
        cmd = podman_args(settings, None, update_command(members), tty=False, mounts=extra)
        if dry_run:
            print(shlex.join(["podman", *cmd]))
        elif volume == general.volume or volume_exists(volume):  # else the profile was never used
            ensure_volume(settings, renew_keeper=True)
            status |= subprocess.run(["podman", *cmd], check=False).returncode != 0
    return int(status)


def project_args(settings: Settings, env: Mapping[str, str], root: Path | None) -> list[str]:
    """What only a sandbox with a project gets."""
    args = [
        *mount_args(settings.mount, root),
        *env_file_args(env),
        *pass_env_args(settings.pass_env),
    ]
    if settings.gui:
        if socket := wayland_socket():
            args += gui_args(socket, env)
        else:
            warn("no Wayland session, starting without clipboard and GPU")
    if settings.podman:
        args += podman_in_podman_args()
    return args


def main() -> int:
    args = parse_args()
    home, cwd = Path.home().resolve(), Path.cwd().resolve()
    in_project = args.action in ("shell", "run") or (args.action == "profile" and args.name)
    if in_project:
        check_way(cwd, home)
        check_project(cwd, home)
    root = find_root(cwd, home)
    clean_path(root)
    if in_project and not args.dry_run:
        create_user()
    # these are about the user's homes and profiles, not about the project the user happens to be in
    layers = load_layers(args, home, cwd, None if args.action in ("update", "home", "wrapper") else root)
    if args.action == "config":
        settings = resolve_profile(layers, args.name) if args.name else resolve(layers)
        print(table([(name, value, f"# {origin}") for name, value, origin in settings.describe()]))
        return 0
    if args.action == "profile" and not args.name:
        print(table([(name, shlex.join(resolve(layers, name).command or ())) for name in profiles(layers)]))
        return 0
    settings = resolve_profile(layers, args.name) if args.action in ("profile", "wrapper") else resolve(layers)
    if args.action == "wrapper":
        print(f'#!/bin/sh\nexec {PROG} profile {shlex.quote(args.name)} "$@"')
        return 0
    if args.action == "home" and args.part in ("export", "import"):
        move_home(args, settings)
        return 0
    if not args.dry_run:
        require("podman")
    limit = limit_command(args.cpus, args.memory, current_limits()) if args.limit else None
    if limit and args.dry_run:
        print(shlex.join(limit))
    elif limit:
        set_limits(limit)
    extra = [f"--cgroup-parent={SLICE}"] if args.limit else []
    if args.action == "update":
        return update(layers, extra, args.dry_run)
    command: tuple[str, ...]
    if args.action == "home" and args.part == "copy":
        mounts, command = import_args([Path(s).absolute() for s in args.sources], args.dest, args.force, root)
        extra += mounts
    elif args.action == "home":
        command = ("bash", "-c", SSH_KEY)
    elif args.action == "profile":
        command = profile_command(settings, args.args)
    elif args.action == "run":
        command = (args.command, *args.args)
    else:
        command = shell_command(os.environ.get("SHELL"))
    env = {**(load_dotenv(cwd) if in_project and settings.dotenv else {}), **settings.env}
    if in_project and not args.dry_run:
        notify_update()
    if not args.dry_run:
        updated = bool(in_project) and offer_update(settings.image)
        ensure_volume(settings, renew_keeper=updated)  # the old keeper would hold the old image
    if in_project and args.dry_run and settings.env_secret:
        log(f"secrets are not read for {', '.join(settings.env_secret)}")
    elif in_project:
        env |= read_secrets(settings, home)
    if in_project and root and (root != cwd or (root / ".git").is_file()):
        warn(f"the sandbox sees only {cwd}; git needs files outside of it and will not work")
    # The checks of paths come last, right before podman mounts them: until then a sandbox that
    # already runs in the project could exchange a directory for a symlink.
    if in_project:
        extra += project_args(settings, env, root)
    tty = bool(in_project) and sys.stdin.isatty() and sys.stdout.isatty()
    cmd = podman_args(settings, cwd if in_project else None, command, tty=tty, mounts=extra, env=env)
    if args.dry_run:
        print(shlex.join(["podman", *cmd]))
        return 0
    if cwd.is_symlink() or not cwd.samefile(Path()):
        fail(f"{cwd} was replaced meanwhile")
    exec_program("podman", *cmd)


def entry() -> int:
    """main, ending on Ctrl+C without a traceback, but killed by SIGINT, so that the calling shell
    knows and stops a running loop."""
    try:
        return main()
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        sys.stderr.flush()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
        return 130  # not reached


if __name__ == "__main__":
    raise SystemExit(entry())
