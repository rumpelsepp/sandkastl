"""The podman command line, the limits and the home."""

import os
import shutil
from argparse import ArgumentTypeError
from pathlib import Path

import pytest

from sandkastl.config import BUILTIN, HOME, Layer, resolve
from sandkastl.container import (
    check_project,
    check_way,
    clean_path,
    gui_args,
    import_args,
    podman_args,
    podman_in_podman_args,
    shell_command,
)
from sandkastl.home import TEMPLATE, ensure_volume, export_home, import_home, keep_args
from sandkastl.limits import MEMORY, SLICE, limit_command, memory_size

CONFIG = resolve([Layer("built-in", BUILTIN)])
IMAGE_DIR = Path(__file__).parent.parent / "image"
CONTAINERFILE = IMAGE_DIR / "Containerfile"


def test_env_replaces_defaults(tmp_path: Path) -> None:
    assert any(a.startswith("--env=TERM=") for a in podman_args(CONFIG, None, ("x",), tty=False))
    args = podman_args(CONFIG, None, ("x",), tty=False, env={"TERM": "x"})
    assert not any(a.startswith("--env=TERM") for a in args)
    assert "--env=GDK_BACKEND=wayland" not in gui_args(tmp_path / "w", {"GDK_BACKEND": "x"})


def test_way_out_of_a_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, private = tmp_path / "repo", tmp_path / "private"
    (repo / ".git").mkdir(parents=True)
    (repo / "real").mkdir()
    private.mkdir()
    (repo / "frontend").symlink_to(private)
    (repo / "inside").symlink_to("real")
    (tmp_path / "work").symlink_to(repo)
    for way, cwd in ((repo / "inside", repo / "real"), (tmp_path / "work", repo), (private, private), ("", private)):
        monkeypatch.setenv("PWD", str(way))
        check_way(cwd, tmp_path)
    monkeypatch.setenv("PWD", str(repo / "frontend"))
    with pytest.raises(SystemExit):
        check_way(private, tmp_path)


def test_no_programs_of_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "p/bin").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "p/bin")
    monkeypatch.setenv("PATH", f"{tmp_path}/p/bin:{tmp_path}/link:.::bin:/usr/bin:{tmp_path}")
    clean_path(tmp_path / "p")
    assert os.environ["PATH"] == f"/usr/bin:{tmp_path}"


def test_args(tmp_path: Path) -> None:
    project = tmp_path / "project"
    args = podman_args(CONFIG, project, ("claude", "-c"), tty=True)
    assert args[0] == "run"
    assert "--tty" in args
    assert "--network=pasta:--map-guest-addr,none" in args  # no way to the host's services
    assert "--http-proxy=false" in args
    assert "--log-driver=none" in args
    assert "--init" in args  # reaps zombies
    assert f"type=volume,src={CONFIG.volume},dst={HOME}" in args
    assert "type=volume,dst=/ephemeral,U=true" in args  # anonymous: removed with --rm
    assert sum("type=bind" in a for a in args) == 1  # only the project; the rest is up to the config
    assert f"type=bind,src={project},dst={project}" in args
    assert f"--workdir={project}" in args
    assert args[-3:] == [CONFIG.image, "claude", "-c"]


def test_no_project() -> None:
    args = podman_args(CONFIG, None, ("bash",), tty=False)
    assert "--tty" not in args
    assert not any(a.startswith("--workdir") for a in args)
    assert args[-2:] == [CONFIG.image, "bash"]


@pytest.mark.parametrize(
    "cwd",
    [
        "/",
        "/home",
        "/home/user",
        "/tmp",
        "/run",
        "/run/dbus",
        "/etc/x",
        "/dev/shm",
        "/tmp/.X11-unix",
        "/home/user/.local/bin",
        "/home/user/.claude",
        "/run/user/1000",
        "/home/user/.ssh",
        "/home/user/.config",
        "/home/user/.config/sandkastl/claude",
        "/home/user/.local",
        "/home/user/.local/state/sandkastl/projects",
    ],
)
def test_not_a_project(cwd: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/user")
    with pytest.raises(SystemExit):
        check_project(Path(cwd), Path("/home/user"))


def test_not_the_config_by_symlink(tmp_path: Path) -> None:
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    (dotfiles / "sandkastl.toml").touch()
    (tmp_path / ".config/sandkastl").mkdir(parents=True)
    (tmp_path / ".config/sandkastl/config.toml").symlink_to(dotfiles / "sandkastl.toml")
    with pytest.raises(SystemExit):
        check_project(dotfiles, tmp_path)
    check_project(tmp_path / "project", tmp_path)


@pytest.mark.parametrize("name", [".config/sandkastl/config.toml", ".gitconfig"])
def test_not_a_hop_of_the_config(tmp_path: Path, name: str) -> None:
    for directory in ("dotfiles", "elsewhere", "project", ".config/sandkastl"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "elsewhere/c").touch()
    (tmp_path / "dotfiles/c").symlink_to("../elsewhere/c")
    (tmp_path / name).symlink_to(tmp_path / "dotfiles/c")
    for directory in ("dotfiles", "elsewhere"):
        with pytest.raises(SystemExit):
            check_project(tmp_path / directory, tmp_path)
    check_project(tmp_path / "project", tmp_path)


def test_project_ok() -> None:
    for cwd in (
        "/home/user/project",
        "/home/user/project/.claude/worktrees/x",
        "/run/media/user/disk",
        "/tmp/x",
        "/srv/x",
    ):
        check_project(Path(cwd), Path("/home/user"))


def test_limits() -> None:
    args = limit_command(1.5, "8G", {})
    assert args[:5] == ["systemctl", "--user", "set-property", "--runtime", SLICE]
    assert "CPUQuota=150%" in args
    assert "MemoryMax=8G" in args
    assert "-" not in SLICE  # systemd would put a-b.slice below a.slice, away from CPUWeight's siblings
    limited = {"CPUQuotaPerSecUSec": "4s", "MemoryMax": "8589934592"}
    kept = limit_command(None, None, limited)  # a start without flags keeps the limits
    assert not any(a.startswith(("CPUQuota=", "MemoryMax=")) for a in kept)
    assert "CPUQuota=200%" in limit_command(2, None, limited)
    unlimited = {"CPUQuotaPerSecUSec": "infinity", "MemoryMax": "infinity"}
    assert f"MemoryMax={MEMORY}" in limit_command(None, None, unlimited)


def test_memory_size() -> None:
    assert memory_size("8g") == "8G"
    assert memory_size("50%") == "50%"
    for value in ("8", "0G", "infinity"):  # systemd would take 8 as bytes
        with pytest.raises(ArgumentTypeError):
            memory_size(value)


def test_keeper_holds_the_volume() -> None:
    args = keep_args(CONFIG)
    assert args[0] == "create"
    assert f"type=volume,src={CONFIG.volume},dst={HOME}" in args
    assert args[-1] == CONFIG.image


def test_import(tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text("{}")
    (tmp_path / "skills").mkdir()
    mounts, command = import_args([tmp_path / "settings.json", tmp_path / "skills"], ".claude/", force=False)
    assert mounts == [
        "--mount",
        f"type=bind,src={tmp_path}/settings.json,dst=/import/0/settings.json,ro=true",
        "--mount",
        f"type=bind,src={tmp_path}/skills,dst=/import/1/skills,ro=true",
    ]
    assert command[:2] == ("bash", "-c")
    assert "--update=none-fail" in command[2]
    assert command[3:] == ("import", ".claude/", "/import/0/settings.json", "/import/1/skills")
    _, forced = import_args([tmp_path / "settings.json"], ".claude/", force=True)
    assert "--update" not in forced[2]


def test_import_missing(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        import_args([tmp_path / "missing"], ".claude/", force=False)


# a podman whose volumes are directories in $FAKE_VOLUMES
FAKE_PODMAN = """#!/bin/bash
cd "$FAKE_VOLUMES"
case "$1 $2" in
    "volume exists") [[ -d $3 ]] ;;
    "volume create") mkdir "${@: -1}" ;;
    "volume rm") rm -r "$3" ;;
    "volume rename") [[ ! -e $4 ]] && mv "$3" "$4" ;;
    "volume inspect") echo "$PWD/${@: -1}" ;;
    "unshare tar") shift; "$@" && eval "${FAKE_AFTER_TAR:-}" ;;
    "version --format") echo "${FAKE_VERSION:-6.1.0}" ;;
    "container exists") false ;;
    "create --name") exit 125 ;;
    "ps --quiet") if [[ -e running ]]; then echo 0123abcd; fi ;;
    *) exit 99 ;;
esac
"""


@pytest.fixture
def volumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if shutil.which("zstd") is None:
        pytest.skip("needs zstd")
    podman = tmp_path / "bin/podman"
    podman.parent.mkdir()
    podman.write_text(FAKE_PODMAN)
    podman.chmod(0o755)
    volumes = tmp_path / "volumes"
    (volumes / CONFIG.volume).mkdir(parents=True)
    (volumes / CONFIG.volume / TEMPLATE).touch()
    (volumes / CONFIG.volume / "file").write_text("content")
    (volumes / CONFIG.volume / "file").chmod(0o600)
    (volumes / CONFIG.volume / "link").symlink_to("file")
    os.setxattr(volumes / CONFIG.volume / "file", "user.test", b"value")
    monkeypatch.setenv("PATH", f"{podman.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_VOLUMES", str(volumes))
    return volumes


def test_export_import_home(volumes: Path, tmp_path: Path) -> None:
    archive = tmp_path / "home-12:00.tar.zst"
    export_home(CONFIG, archive)
    assert archive.stat().st_mode & 0o777 == 0o600
    with pytest.raises(SystemExit):  # never overwritten
        export_home(CONFIG, archive)
    with pytest.raises(SystemExit):  # the home exists
        import_home(CONFIG, archive)
    assert (volumes / CONFIG.volume / "file").exists()
    shutil.rmtree(volumes / CONFIG.volume)
    import_home(CONFIG, archive)
    assert [p.name for p in volumes.iterdir()] == [CONFIG.volume]
    file = volumes / CONFIG.volume / "file"
    assert sorted(p.name for p in file.parent.iterdir()) == sorted([TEMPLATE, "file", "link"])
    assert file.read_text() == "content"
    assert file.stat().st_mode & 0o777 == 0o600
    assert os.getxattr(file, "user.test") == b"value"
    assert (volumes / CONFIG.volume / "link").readlink() == Path("file")


@pytest.mark.parametrize("after_tar", ["exit 2", "touch running"])  # a sandbox started meanwhile
def test_export_home_fails(volumes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_tar: str) -> None:
    monkeypatch.setenv("FAKE_AFTER_TAR", after_tar)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(SystemExit):
        export_home(CONFIG, out / "home.tar.zst")
    assert not list(out.iterdir())
    assert (volumes / CONFIG.volume / "file").exists()


def test_export_home_keeps_new_file(volumes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = volumes / "home.tar.zst"
    monkeypatch.setenv("FAKE_AFTER_TAR", "echo other > home.tar.zst")
    with pytest.raises(SystemExit):
        export_home(CONFIG, archive)
    assert archive.read_text() == "other\n"
    with pytest.raises(SystemExit):
        export_home(CONFIG, tmp_path / "missing/home.tar.zst")


@pytest.mark.parametrize("damage", ["empty", "junk", "truncated", "not a home"])
def test_import_home_broken(volumes: Path, tmp_path: Path, damage: str) -> None:
    archive = tmp_path / "home.tar.zst"
    if damage == "not a home":
        (volumes / CONFIG.volume / TEMPLATE).unlink()
    export_home(CONFIG, archive)
    if damage != "not a home":
        content = {"empty": b"", "junk": b"not an archive", "truncated": archive.read_bytes()[:-10]}[damage]
        archive.write_bytes(content)
    shutil.rmtree(volumes / CONFIG.volume)
    with pytest.raises(SystemExit):
        import_home(CONFIG, archive)
    assert not list(volumes.iterdir())  # no half-filled home


def test_import_home_concurrent(volumes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / "home.tar.zst"
    export_home(CONFIG, archive)
    shutil.rmtree(volumes / CONFIG.volume)
    (volumes / CONFIG.import_volume).mkdir()  # another import
    with pytest.raises(SystemExit):
        import_home(CONFIG, archive)
    assert [p.name for p in volumes.iterdir()] == [CONFIG.import_volume]
    (volumes / CONFIG.import_volume).rmdir()
    monkeypatch.setenv(
        "FAKE_AFTER_TAR", f"mkdir {CONFIG.volume}; touch {CONFIG.volume}/new"
    )  # a sandbox started meanwhile
    with pytest.raises(SystemExit):
        import_home(CONFIG, archive)
    assert [p.name for p in volumes.iterdir()] == [CONFIG.volume]
    assert [p.name for p in (volumes / CONFIG.volume).iterdir()] == ["new"]


def test_import_home_old_podman(volumes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / "home.tar.zst"
    export_home(CONFIG, archive)
    shutil.rmtree(volumes / CONFIG.volume)
    monkeypatch.setenv("FAKE_VERSION", "5.7.0")
    with pytest.raises(SystemExit):
        import_home(CONFIG, archive)
    assert not list(volumes.iterdir())


@pytest.mark.usefixtures("volumes")
def test_first_start_without_image() -> None:
    with pytest.raises(SystemExit):  # a message, no traceback
        ensure_volume(CONFIG, renew_keeper=False)


def test_gui(tmp_path: Path) -> None:
    args = gui_args(tmp_path / "wayland-1")
    assert "type=tmpfs,dst=/run/user/1000,tmpfs-mode=0700,U=true" in args
    assert f"type=bind,src={tmp_path}/wayland-1,dst=/run/user/1000/wayland-0" in args
    assert "--env=WAYLAND_DISPLAY=wayland-0" in args
    assert not any("DISPLAY=:" in a or "X11" in a for a in args)  # never X11


def test_shell_command() -> None:
    interactive = shell_command("/usr/bin/fish")
    assert interactive[:2] == ("/bin/sh", "-c")
    assert interactive[-1] == "fish"
    assert shell_command(None)[-1] == "bash"


def test_opencode_plugin() -> None:
    plugin = "opencode/plugins/wl-paste"
    parts = [f"{plugin}/index.ts", f"{plugin}/tui.ts"]
    assert all(IMAGE_DIR.joinpath(part).is_file() for part in parts)
    containerfile = CONTAINERFILE.read_text(encoding="utf-8")
    assert f"COPY --chmod=0644 {' '.join(parts)} /etc/{plugin}/\n" in containerfile


def test_podman_in_podman() -> None:
    args = podman_in_podman_args()
    assert "--cap-add=SYS_CHROOT" in args
    assert "type=volume,dst=/var/tmp,U=true" in args
    assert not any("podman.sock" in a for a in args)  # never the host's Podman
    containerfile = CONTAINERFILE.read_text()
    assert "/etc/subuid" in containerfile  # one UID: no subordinate IDs for agent
    for name in ("storage.conf", "containers.conf", "registries.conf"):
        assert (IMAGE_DIR / "podman" / name).is_file()
        assert f"podman/{name}" in containerfile
