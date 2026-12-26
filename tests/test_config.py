"""Config files, their layers, the project's files and the subcommands."""

import io
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from sandkastl import cli, project
from sandkastl.cli import parse_args
from sandkastl.config import (
    BUILTIN,
    HOME,
    Config,
    Layer,
    Settings,
    config_file,
    create_user,
    parse,
    resolve,
    template,
)
from sandkastl.container import (
    env_file_args,
    mount_args,
    pass_env_args,
    profile_command,
    read_secrets,
    update_command,
)
from sandkastl.project import approve, find_root, load_dotenv, load_project, read
from sandkastl.term import printable

BUILTIN_LAYER = Layer("built-in", BUILTIN)


def layer(name: str, text: str, base: Path | None = None) -> Layer:
    return Layer(name, parse(text, Path(name), base))


def settings(text: str, profile: str | None = None) -> Settings:
    return resolve([BUILTIN_LAYER, layer("user", text)], profile)


USER = """
gui = true
pass-env = ["TOKEN"]
[env]
A = "user"
B = "user"
[[mount]]
src = "/user"
dst = "/etc/x"
[profile.claude]
volume = "claude-home"
env = { A = "user profile" }
"""
PROJECT = """
gui = false
env = { B = "project", TOKEN = "fixed" }
[[mount]]
src = "../data"
dst = "/etc/x"
[[mount]]
src = "/y"
dst = "/y"
writable = true
[profile.claude]
image = "localhost/x"
"""


def test_layers() -> None:
    layers = [BUILTIN_LAYER, layer("user", USER), layer("project", PROJECT, Path("/src/p"))]
    general, claude = resolve(layers), resolve(layers, "claude")
    assert general.image == BUILTIN.image
    assert general.command is None
    assert not general.gui
    assert not general.dotenv  # only when asked for
    assert general.env == {"A": "user", "B": "project", "TOKEN": "fixed"}
    assert general.pass_env == ()  # replaced by the later fixed value
    assert [(str(m.src), str(m.dst), m.writable) for m in general.mount] == [
        ("/src/data", "/etc/x", False),  # the same dst: replaced
        ("/y", "/y", True),
    ]
    assert claude.command == ("claude",)  # the built-in profile, extended
    assert claude.install
    assert (claude.image, claude.volume, claude.keeper) == ("localhost/x", "claude-home", "claude-home-keep")
    assert claude.env["A"] == "user profile"
    origins = {name: origin for name, _, origin in claude.describe()}
    assert origins["volume"] == "user, profile claude"
    assert origins["image"] == "project, profile claude"
    assert origins["gui"] == "project"
    assert origins["mount /etc/x"] == "project"
    assert origins["command"] == "built-in, profile claude"


@pytest.mark.parametrize(
    "text",
    [
        "gui = ",
        "unknown = 1",
        '[[mount]]\nsrc = "relative"\ndst = "/x"',
        '[[mount]]\nsrc = "/x"\ndst = "relative"',
        '[[mount]]\nsrc = "/x,ro=false"\ndst = "/x"',
        '[[mount]]\nsrc = "/x"\ndst = "/x\\n"',
        "[[mount]]\nsrc = '/x\"'\ndst = '/x'",
        '[[mount]]\ndst = "/x"',
        '[[mount]]\nsrc = "/x"\ncontent = "x"\ndst = "/x"',
        '[[mount]]\ncontent = "x"\ndst = "/x"\nwritable = true',
        "[profile.x]\ncommand = []",
        'image = "--privileged"',
        'image = "oci-archive:/project/x.tar"',
        'volume = "/home/user"',
        'volume = "x,dst=/y"',
        'pass-env = ["AWS_*"]',
        '[env]\nA = "1\\n2"',
    ],
)
def test_config_errors(text: str) -> None:
    with pytest.raises(SystemExit):
        settings(text)


def test_mounts(tmp_path: Path) -> None:
    root, secret = tmp_path / "project", tmp_path / "secret"
    root.mkdir()
    secret.mkdir()
    (root / "data").mkdir()
    (root / "link").symlink_to(secret)
    (tmp_path / "alias").symlink_to(root)

    def args(src: str) -> list[str]:
        return mount_args(resolve([layer("p", f'[[mount]]\nsrc = "{src}"\ndst = "/x"', root)]).mount, root)

    assert args("data") == ["--mount", f"type=bind,src={root}/data,dst=/x,ro=true"]
    assert args("../secret") == ["--mount", f"type=bind,src={secret},dst=/x,ro=true"]
    # an agent could have made the link; also by a path that only leads through the project
    # also at a later hop, from outside: ~/.gitconfig -> ~/dotfiles/gitconfig -> ~/.ssh/id
    (tmp_path / "hop").symlink_to(root / "link")
    for src in ("link", f"{tmp_path}/alias/link", f"{tmp_path}/hop", "missing"):
        with pytest.raises(SystemExit):
            args(src)


def test_writable_mount_of_the_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".config/sandkastl").mkdir(parents=True)
    text = f"[[mount]]\nsrc = '{tmp_path}/.config'\ndst = '/x'\nwritable = "
    assert mount_args(settings(text + "false").mount)
    with pytest.raises(SystemExit):
        mount_args(settings(text + "true").mount)


def test_mount_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    config = settings("[[mount]]\ndst = '/etc/x'\ncontent = '''\n# Hä\n- x\n'''")
    for _ in range(2):
        [_, arg] = mount_args(config.mount)
        assert arg.endswith(",dst=/etc/x,ro=true")
        assert Path(arg.split(",")[1].removeprefix("src=")).read_text(encoding="utf-8") == "# Hä\n- x\n"
    [file] = (tmp_path / "state/sandkastl/files").iterdir()
    assert file.stat().st_mode & 0o777 == 0o600
    assert ("mount /etc/x", "content, 2 lines", "user") in config.describe()


def test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SET", "secret")
    monkeypatch.delenv("UNSET", raising=False)
    assert pass_env_args(["SET", "UNSET"]) == ["--env=SET"]  # never the value
    assert env_file_args({}) == []
    [arg] = env_file_args({"A": 'x "y" #z', "B": ""})
    path = arg.removeprefix("--env-file=")
    # inherited by the program that replaces this one
    out = subprocess.run(["cat", path], check=True, capture_output=True, text=True, close_fds=False).stdout
    assert out == 'A=x "y" #z\nB=\n'
    os.close(int(path.rpartition("/")[2]))


SECRETS = "[secret]\nhere = ['pwd']\ntoken = ['printf', 'a b']\n"


def test_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user = layer("user", "env = { A = 'x' }\nenv-secret = { A = 'here' }\n" + SECRETS)
    repo = layer("project", "env-secret = { B = 'token' }")
    config = resolve([BUILTIN_LAYER, user, repo])
    assert config.env == {}  # the secret wins
    assert ("env-secret B", "token: printf 'a b'", "project") in config.describe()
    monkeypatch.chdir("/")
    assert read_secrets(config, tmp_path) == {"A": str(tmp_path), "B": "a b"}  # never in the project
    later = resolve([BUILTIN_LAYER, user, layer("project", "env = { A = 'y' }")])
    assert (later.env, later.env_secret) == ({"A": "y"}, {})
    unknown = resolve([BUILTIN_LAYER, user, layer("project", "env-secret = { A = 'other' }")])
    assert ("env-secret A", "other: not defined", "project") in unknown.describe()
    with pytest.raises(SystemExit):
        read_secrets(unknown, tmp_path)


@pytest.mark.parametrize("command", ["'false'", "'true'", "'missing-command'", "'printf', '1\\n2'"])
def test_secret_fails(tmp_path: Path, command: str) -> None:
    with pytest.raises(SystemExit):
        read_secrets(settings(f"env-secret = {{ A = 'x' }}\n[secret]\nx = [{command}]"), tmp_path)


def test_no_secret_command_of_a_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / ".sandkastl.toml").write_text(SECRETS)
    err = answer(monkeypatch, yes=True)
    with pytest.raises(SystemExit):
        load_project(tmp_path, tmp_path, tmp_path.parent)
    assert "Allow it?" not in err.getvalue()  # not even asked


def test_home_in_the_container() -> None:
    text = "".join(f"[[mount]]\nsrc = '/x'\ndst = '{dst}'\n" for dst in ("~/.config/git", "~", "/a/~"))
    assert [str(m.dst) for m in parse(text, Path("x")).mount] == ["/home/agent/.config/git", "/home/agent", "/a/~"]
    with pytest.raises(SystemExit):
        parse("[[mount]]\nsrc = '/x'\ndst = '~other/x'", Path("x"))


def test_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    err = answer(monkeypatch, yes=True)
    monkeypatch.setenv("HOST_SECRET", "secret")
    assert load_dotenv(tmp_path) == {}
    env = tmp_path / ".env"
    env.write_text("# x\nexport A='1 2'\nB=${HOST_SECRET}\nHOST_SECRET\nAWS_*=x\nKEY=\"a\nb\"\nC=3 # c\n")
    assert load_dotenv(tmp_path) == {"A": "1 2", "B": "${HOST_SECRET}", "C": "3"}
    assert "KEY has more than one line" in err.getvalue()
    assert "Allow it?" in err.getvalue()
    assert "1 2" not in err.getvalue()  # never the values
    err = answer(monkeypatch)
    env.write_text("A=other\n")  # known names are not asked for again
    assert load_dotenv(tmp_path) == {"A": "other"}
    env.write_text("A=other\nLD_PRELOAD=./x.so\n")
    err = answer(monkeypatch)
    with pytest.raises(SystemExit):
        load_dotenv(tmp_path)
    assert "  LD_PRELOAD\n" in err.getvalue()
    assert "  A\n" not in err.getvalue()


def test_read_only_regular_files(tmp_path: Path) -> None:
    (tmp_path / "secret").write_text("AWS_KEY = x")
    (tmp_path / "link").symlink_to("secret")
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "binary").write_bytes(b"\xff")
    for name in ("link", "fifo", "binary", "."):
        with pytest.raises(SystemExit):
            read(tmp_path / name)
    assert read(tmp_path / "missing") is None


def test_find_root(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)  # dotfiles: never the root of a project
    (home / "repo/.git").mkdir(parents=True)
    (home / "repo/a/b").mkdir(parents=True)
    (home / "plain/x").mkdir(parents=True)
    assert find_root(home / "repo/a/b", home) == home / "repo"
    assert find_root(home / "plain/x", home) == home / "plain/x"
    assert find_root(home, home) is None
    assert find_root(tmp_path, home) is None


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def answer(monkeypatch: pytest.MonkeyPatch, *, yes: bool = False) -> Tty:
    err = Tty()

    def confirm(question: str) -> bool:
        err.write(question)
        return yes

    monkeypatch.setattr(project, "confirm", confirm)
    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(sys, "stderr", err)
    return err


def test_approve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / ".sandkastl.toml"
    path.write_text("gui = true\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    with pytest.raises(SystemExit):  # no terminal
        load_project(tmp_path, tmp_path, tmp_path.parent)
    answer(monkeypatch)
    with pytest.raises(SystemExit):
        load_project(tmp_path, tmp_path, tmp_path.parent)
    err = answer(monkeypatch, yes=True)
    loaded = load_project(tmp_path, tmp_path, tmp_path.parent)
    assert loaded
    assert loaded.config.gui
    assert "gui = true" in err.getvalue()
    err = answer(monkeypatch)
    assert load_project(tmp_path, tmp_path, tmp_path.parent) == loaded  # asked only once
    assert not err.getvalue()
    path.write_text("gui = true\npodman = true\n")
    err = answer(monkeypatch)
    with pytest.raises(SystemExit):
        load_project(tmp_path, tmp_path, tmp_path.parent)
    assert "+podman = true" in err.getvalue()
    path.unlink()  # an agent could have done that, to get rid of its restrictions
    err = answer(monkeypatch)
    with pytest.raises(SystemExit):
        load_project(tmp_path, tmp_path, tmp_path.parent)
    assert "is gone" in err.getvalue()
    assert "-gui = true" in err.getvalue()
    answer(monkeypatch, yes=True)
    assert load_project(tmp_path, tmp_path, tmp_path.parent) is None
    answer(monkeypatch)
    assert load_project(tmp_path, tmp_path, tmp_path.parent) is None


def test_other_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root, sub = tmp_path / "p", tmp_path / "p/sub"
    sub.mkdir(parents=True)
    (root / ".sandkastl.toml").write_text("volume = 'own'\n")
    answer(monkeypatch, yes=True)
    assert load_project(root, sub, tmp_path)
    answer(monkeypatch)
    with pytest.raises(SystemExit):  # e.g. after an agent made sub/.git
        load_project(sub, sub, tmp_path)
    answer(monkeypatch, yes=True)
    assert load_project(sub, sub, tmp_path) is None
    answer(monkeypatch)
    assert load_project(sub, sub, tmp_path) is None


def test_approve_shows_what_toml_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unicode's line separator ends a line for Python, but not a comment in TOML."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    text = f"# defaults:{chr(0x2028)}podman = true\n"
    err = answer(monkeypatch, yes=True)
    approve(tmp_path / "x", text)
    assert "\n  podman = true" not in err.getvalue()
    err = answer(monkeypatch)
    with pytest.raises(SystemExit):
        approve(tmp_path / "x", text.replace(chr(0x2028), "\n"))
    assert "+podman = true" in err.getvalue()


def test_no_escape_sequences(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        parse(r'"\x1b]0;x\x07" = 1', tmp_path / f"a{chr(27)}[2J")
    assert chr(27) not in capsys.readouterr().err


def test_approve_line_endings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    answer(monkeypatch, yes=True)
    approve(tmp_path / "x", "a\r\nb\n")
    approve(tmp_path / "x", "a\r\nb\n")  # not asked again


def test_printable() -> None:
    assert printable("ä\tb") == "ä\tb"
    assert printable("a" + chr(27) + "[2Kb" + chr(13)) == r"a\x1b[2Kb\r"
    assert chr(0x202E) not in printable(chr(0x202E))  # right-to-left override


def test_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    (tmp_path / "tool").write_text('#!/bin/sh\necho "$@"\n')
    install = f"echo run >> {tmp_path}/log; install -m 755 {tmp_path}/tool {tmp_path}/sandkastl-test"
    config = f"[profile.x]\ncommand = ['sandkastl-test', 'a b']\ninstall = '{install}'"
    command = profile_command(settings(config, "x"), ["--", "c"])
    for _ in range(2):  # installed only once
        assert subprocess.run(command, check=True, capture_output=True, text=True).stdout == "a b -- c\n"
    assert (tmp_path / "log").read_text() == "run\n"
    failing = profile_command(settings("[profile.x]\ncommand = ['missing-x']\ninstall = 'false; true'", "x"), [])
    assert subprocess.run(failing, check=False, capture_output=True).returncode == 1
    assert profile_command(settings("[profile.x]\ncommand = ['x']", "x"), ["y"]) == ("x", "y")


def test_update_command(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (home / "bin").mkdir()
    for name in ("a", "b"):
        (home / "bin" / name).touch(mode=0o755)
    monkeypatch.setenv("PATH", f"{home}/bin:{os.environ['PATH']}")
    a = "[profile.a]\ncommand=['a']\nupdate='exit 3'\n"
    b = "[profile.b]\ncommand=['b']\nupdate='touch ~/b-ran'\n"
    image = "[profile.c]\ncommand=['bash']\nupdate='touch ~/c-ran'\n"  # not in the home
    members = [settings(a, "a"), settings(b, "b"), settings(image, "c")]
    assert subprocess.run(update_command(members), check=False).returncode == 1
    assert (home / "b-ran").exists()  # the others still run
    assert not (home / "c-ran").exists()


@pytest.mark.parametrize("argv", [[], ["--gui"]])
def test_help_without_subcommand(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        parse_args(argv)
    assert e.value.code == 0
    assert "profile" in capsys.readouterr().out  # starts nothing


def test_parse_args() -> None:
    assert parse_args(["shell"]).action == "shell"
    args = parse_args(["--gui", "run", "make", "--gui", "-n", "--", "-h"])  # what follows CMD is CMD's
    assert (args.gui, args.dry_run) == (True, False)
    assert [args.command, *args.args] == ["make", "--gui", "-n", "--", "-h"]
    args = parse_args(["profile", "claude", "--continue", "-h", "--", "x"])
    assert (args.name, args.args) == ("claude", ["--continue", "-h", "--", "x"])
    assert parse_args(["profile", "claude", "--", "x"]).args == ["--", "x"]
    assert parse_args(["run", "xargs", "--"]).args == ["--"]
    args = parse_args(["run", "--", "make", "x"])
    assert (args.command, args.args) == ("make", ["x"])
    assert parse_args(["profile"]).name is None
    assert parse_args(["--no-gui", "shell"]).gui is False
    assert parse_args(["shell"]).gui is None  # the config decides
    args = parse_args(["home", "copy", "a", "b", ".claude/", "--force"])
    assert (args.sources, args.dest, args.force) == (["a", "b"], ".claude/", True)


@pytest.mark.parametrize(
    "argv",
    [
        ["make"],
        ["run"],
        ["update", "x"],
        ["home"],
        ["home", "copy", "a"],
        ["home", "export"],
        ["-n", "home", "export", "x"],
    ],
)
def test_parse_args_errors(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        parse_args(argv)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The cwd, in a home without a config."""
    monkeypatch.setattr(project, "ask", lambda *_: None)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    return repo


def test_dry_run_runs_no_command(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    user = repo.parent / ".config/sandkastl/config.toml"
    user.parent.mkdir(parents=True)
    user.write_text(f"env-secret = {{ A = 'x' }}\n[secret]\nx = ['touch', '{repo}/ran']\n")
    run(monkeypatch, capsys, "-n", "run", "make")
    assert not (repo / "ran").exists()


def test_dry_run_makes_no_config(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(monkeypatch, capsys, "-n", "run", "make")
    assert not config_file().exists()


def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    monkeypatch.setattr(sys, "argv", ["sandkastl", "--no-limit", *argv])
    assert cli.main() == 0
    return capsys.readouterr().out


def test_wrapper(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    config_file().parent.mkdir(parents=True)
    config_file().write_text('[profile."my agent"]\ncommand = ["claude"]\n')
    (repo / ".sandkastl.toml").write_text('[profile.project]\ncommand = ["claude"]\n')
    monkeypatch.setattr(sys, "argv", ["sandkastl", "wrapper", "my agent"])
    assert cli.main() == 0
    assert capsys.readouterr().out == "#!/bin/sh\nexec sandkastl profile 'my agent' \"$@\"\n"
    for name in ("missing", "project"):  # it is for every directory, so not for a project's profile
        monkeypatch.setattr(sys, "argv", ["sandkastl", "wrapper", name])
        with pytest.raises(SystemExit):
            cli.main()
        captured = capsys.readouterr()
        assert not captured.out
        assert f"there is no profile {name}" in captured.err
    with pytest.raises(SystemExit):  # not dropped silently
        parse_args(["--volume", "untrusted", "wrapper", "claude"])
    assert "wrapper takes no options" in capsys.readouterr().err


def test_create_user(home: Path) -> None:
    file = config_file()
    create_user()
    assert parse(file.read_text(), file) == Config()  # nothing is set without a git config
    file.write_text("gui = true")
    create_user()
    assert file.read_text() == "gui = true"
    file.unlink()
    file.symlink_to("missing")
    create_user()  # not through a symlink either
    assert not file.exists()

    def mounts() -> list[str]:
        return [f"{m.src} {m.dst}" for m in parse(template(), file).mount]

    (home / ".gitconfig").touch()
    assert mounts() == [f"{home}/.gitconfig {HOME}/.gitconfig"]
    (home / ".config/git").mkdir()
    assert mounts() == [f"{home}/.config/git {HOME}/.config/git"]
    (home / ".config/git/credentials").touch()
    assert mounts() == []


def test_template_examples() -> None:
    text = re.sub(r"^#(?=[a-z\[])", "", template(), flags=re.MULTILINE)
    lines = [line for line in text.splitlines() if not line.startswith("env-secret")]
    config = parse("\n".join(lines), Path("x"))
    assert len(config.mount) == 2
    assert config.secret
    assert set(config.profile) == {"claude", "zwetschgenmandl"}
    defaults = config.model_dump(include={"image", "volume", "gui", "podman", "dotenv"})
    assert defaults == BUILTIN.model_dump(include=set(defaults))


def test_main(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / ".sandkastl.toml").write_text('image = "localhost/p"\n[profile.claude]\nvolume = "own"\n')
    (repo / ".env").write_text("SECRET=hunter2\n")
    assert "--env-file" not in run(monkeypatch, capsys, "-n", "run", "make")
    out = run(monkeypatch, capsys, "-n", "--dotenv", "run", "make", "-n")
    args = shlex.split(out)
    assert args[-3:] == ["localhost/p", "make", "-n"]
    assert any(a.startswith("--env-file=/dev/fd/") for a in args)
    assert "hunter2" not in out
    ssh_key = run(monkeypatch, capsys, "-n", "home", "ssh-key")  # gets nothing of the project
    assert "--env-file" not in ssh_key
    assert f"src={repo}" not in ssh_key
    assert "src=own,dst=" in run(monkeypatch, capsys, "-n", "profile", "claude")
    assert "command line" in run(monkeypatch, capsys, "--image", "x", "config")
    assert "claude" in run(monkeypatch, capsys, "profile")
    assert run(monkeypatch, capsys, "-n", "update").count("podman run") == 1  # not the project's homes
    user = repo.parent / ".config/sandkastl/config.toml"
    user.parent.mkdir(parents=True)
    user.write_text('[profile.claude]\nvolume = "own"\n')
    assert run(monkeypatch, capsys, "-n", "update").count("podman run") == 2  # the common home and claude's own
    for argv in (["profile", "missing"], ["--volume", "/x", "config"]):
        with pytest.raises(SystemExit):
            run(monkeypatch, capsys, *argv)
