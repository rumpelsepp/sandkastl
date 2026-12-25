"""The settings: built-in ones, the user's config file, the project's, and the command line.

Later ones win: single values replace earlier ones, mounts and environment variables add up.
Within a file, a profile wins over the general settings.
"""

import json
import os
import re
import shlex
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Self

from platformdirs import user_config_path
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, model_validator

from sandkastl.term import PROG, fail, log, warn


def kebab(name: str) -> str:
    return name.replace("_", "-")


HOME = "/home/agent"  # in the container
NOT_MOUNTABLE = "must not contain a comma, a quote or a control character (podman --mount syntax)"


def mountable(path: Path) -> bool:
    """Whether podman's --mount, a line of CSV, can hold the path."""
    return not any(c in ',"' or c < " " or c == chr(127) for c in str(path))


def check_mountable(path: Path) -> Path:
    if not mountable(path):
        raise ValueError(NOT_MOUNTABLE)
    return path


def host_path(path: Path, info: ValidationInfo) -> Path:
    """Relative paths only in a project's file (its directory is the validation context)."""
    path = path.expanduser()
    if not path.is_absolute():
        if not info.context:
            raise ValueError("must be absolute or start with ~")
        path = info.context["base"] / path
    # without .. and before any symlink is followed: container.check_source needs it that way
    return check_mountable(Path(os.path.normpath(path)))


def container_path(path: Path) -> Path:
    """~ is the home in the container."""
    if path.parts[:1] == ("~",):
        path = Path(HOME, *path.parts[1:])
    if not path.is_absolute():
        raise ValueError("must be absolute or start with ~/")
    return check_mountable(path)


def env_name(name: str) -> str:
    # podman would take NAME* as a pattern for the host's variables
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError("is not a name of an environment variable")
    return name


def one_line(value: str) -> str:
    if not single_line(value):
        raise ValueError("must be a single line")
    return value


def single_line(value: str) -> bool:
    """Whether podman's --env-file can hold the value."""
    return not any(c in value for c in "\n\r\0")


def image_name(name: str) -> str:
    # an archive or directory could be exchanged after the config was allowed
    if re.match(r"(dir|oci|oci-archive|docker-archive|docker-daemon|containers-storage|ostree|sif):", name):
        raise ValueError("must be an image of a registry or in the local storage")
    return name


type EnvName = Annotated[str, AfterValidator(env_name)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, alias_generator=kebab, populate_by_name=True)


class Mount(Model):
    """A file or directory of the host in the container, read-only unless asked otherwise, or a
    file with the content given here."""

    src: Annotated[Path, AfterValidator(host_path)] | None = None
    content: str | None = None
    dst: Annotated[Path, AfterValidator(container_path)]
    writable: bool = False

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.src is None) == (self.content is None):
            raise ValueError("needs either src or content")
        if self.content is not None and self.writable:
            raise ValueError("content cannot be writable")
        return self

    def __str__(self) -> str:
        if self.content is not None:
            return f"content, {len(self.content.splitlines())} lines"
        return f"{self.src}{' (writable)' if self.writable else ''}"


class Options(Model):
    """What can be set in general and for a profile; None: not set here."""

    # both must not pass for a podman option
    image: Annotated[str, Field(pattern=r"^[A-Za-z0-9][^\s,]*$"), AfterValidator(image_name)] | None = None
    volume: Annotated[str | None, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")] = None  # the persistent home
    gui: bool | None = None  # Wayland and the GPU
    podman: bool | None = None  # Podman in the sandbox
    dotenv: bool | None = None  # variables from the project's .env
    mount: tuple[Mount, ...] = ()
    env: Mapping[EnvName, Annotated[str, AfterValidator(one_line)]] = {}
    pass_env: tuple[EnvName, ...] = ()  # host variables passed into the container when set
    env_secret: Mapping[EnvName, str] = {}  # variables with the value of a secret, by its name


class Profile(Options):
    """What `sandkastl profile NAME` runs."""

    command: Annotated[tuple[str, ...] | None, Field(min_length=1)] = None
    install: str | None = None  # shell code, run in the sandbox when the command is missing
    update: str | None = None  # shell code, run by `sandkastl update` when the command is there


class Config(Options):
    """A config file."""

    # commands that print a secret; they run on the host, so only the user's own config can have them
    secret: Mapping[str, Annotated[tuple[str, ...], Field(min_length=1)]] = {}
    profile: Mapping[str, Profile] = {}


PI_INSTALL = "npm install --global --prefix ~/.local --ignore-scripts @earendil-works/pi-coding-agent@latest"

# Installed into the home when the image lacks them. The image has the open-source ones (codex,
# opencode, pi and vibe); the others may not be redistributed.
BUILTIN = Config(
    image="ghcr.io/rumpelsepp/sandkastl:latest",
    volume="sandkastl-home",
    gui=False,
    podman=False,
    dotenv=False,
    profile={
        "claude": Profile(
            command=("claude",),
            install="curl -fsSL https://claude.ai/install.sh | bash",
            update="claude update",
        ),
        "opencode": Profile(
            command=("opencode",),
            install="curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path",
            update="opencode upgrade",
            # e.g. against a self-signed endpoint: NODE_TLS_REJECT_UNAUTHORIZED=0
            pass_env=("NODE_TLS_REJECT_UNAUTHORIZED",),
        ),
        "codex": Profile(
            command=("codex",),
            install="curl -fsSL https://chatgpt.com/codex/install.sh | CODEX_NON_INTERACTIVE=1 sh",
            update="codex update",
        ),
        "vibe": Profile(
            command=("vibe",),
            install="curl -fsSL https://mistral.ai/vibe/install.sh | bash",
            update="uv tool upgrade mistral-vibe",  # vibe update asks before it installs
        ),
        "copilot": Profile(
            command=("copilot",),
            install="curl -fsSL https://gh.io/copilot-install | bash",
            update="copilot update",
        ),
        "cursor": Profile(
            command=("cursor-agent",),
            install="curl -fsSL https://cursor.com/install | bash",
            update="cursor-agent update",
        ),
        "antigravity": Profile(
            command=("agy",),
            install="curl -fsSL https://antigravity.google/cli/install.sh | bash",
            update="agy update",
        ),
        # npm instead of pi's own installer, which asks questions on a terminal
        "pi": Profile(command=("pi",), install=PI_INSTALL, update=PI_INSTALL),
    },
)


@dataclass(frozen=True)
class Layer:
    origin: str  # shown by `sandkastl config`
    config: Config


@dataclass(frozen=True)
class Settings:
    """What applies, after all layers."""

    image: str
    volume: str
    gui: bool
    podman: bool
    dotenv: bool
    command: tuple[str, ...] | None
    install: str | None
    update: str | None
    mount: tuple[Mount, ...]
    env: Mapping[str, str]
    pass_env: tuple[str, ...]
    env_secret: Mapping[str, str]
    secrets: Mapping[str, tuple[str, ...]]  # all there are, by name
    origins: Mapping[str, str]  # by the names in describe()

    @property
    def keeper(self) -> str:
        """A stopped container using the volume, so pruning keeps it."""
        return f"{self.volume}-keep"

    @property
    def import_volume(self) -> str:
        """`home import` fills this volume and then renames it, so a home is always a complete one."""
        return f"{self.volume}-import"

    def describe_secret(self, name: str) -> str:
        command = self.secrets.get(name)
        return f"{name}: {shlex.join(command) if command else 'not defined'}"

    def describe(self) -> list[tuple[str, str, str]]:
        """Name, value and origin of every setting."""
        values: dict[str, object] = {"image": self.image, "volume": self.volume}
        values |= {"gui": self.gui, "podman": self.podman, "dotenv": self.dotenv}
        optional = {"command": self.command, "install": self.install, "update": self.update}
        values |= {name: value for name, value in optional.items() if value is not None}
        rows = [(name, json.dumps(value, ensure_ascii=False)) for name, value in values.items()]
        rows += [(f"mount {m.dst}", str(m)) for m in self.mount]
        rows += [(f"env {name}", json.dumps(value, ensure_ascii=False)) for name, value in self.env.items()]
        rows += [(f"pass-env {name}", "set" if name in os.environ else "not set") for name in self.pass_env]
        rows += [(f"env-secret {name}", self.describe_secret(secret)) for name, secret in self.env_secret.items()]
        return [(name, value, self.origins[name]) for name, value in rows]


SCALARS = ("image", "volume", "gui", "podman", "dotenv", "command", "install", "update")


class Merge:
    def __init__(self) -> None:
        self.scalars: dict[str, object] = {}
        self.mounts: dict[Path, Mount] = {}  # by dst: a later one replaces it
        self.env: dict[str, str] = {}
        self.pass_env: dict[str, None] = {}
        self.env_secret: dict[str, str] = {}
        self.secrets: dict[str, tuple[str, ...]] = {}
        self.origins: dict[str, str] = {}

    def add(self, options: Options, origin: str) -> Self:
        for name in SCALARS:
            if (value := getattr(options, name, None)) is not None:
                self.scalars[name] = value
                self.origins[name] = origin
        for mount in options.mount:
            self.mounts[mount.dst] = mount
            self.origins[f"mount {mount.dst}"] = origin
        for name, value in options.env.items():
            self.env[name] = value
            self.pass_env.pop(name, None)  # the later one wins
            self.env_secret.pop(name, None)
            self.origins[f"env {name}"] = origin
        for name in options.pass_env:
            self.pass_env[name] = None
            self.env_secret.pop(name, None)
            self.origins[f"pass-env {name}"] = origin
        for name, secret in options.env_secret.items():
            self.env_secret[name] = secret
            self.env.pop(name, None)
            self.pass_env.pop(name, None)
            self.origins[f"env-secret {name}"] = origin
        return self

    def settings(self) -> Settings:
        scalars: dict[str, Any] = {name: self.scalars.get(name) for name in SCALARS}
        mount, pass_env = tuple(self.mounts.values()), tuple(self.pass_env)
        return Settings(
            **scalars,
            mount=mount,
            env=self.env,
            pass_env=pass_env,
            env_secret=self.env_secret,
            secrets=self.secrets,
            origins=self.origins,
        )


def profiles(layers: Sequence[Layer]) -> list[str]:
    return list(dict.fromkeys(name for layer in layers for name in layer.config.profile))


def resolve(layers: Sequence[Layer], profile: str | None = None) -> Settings:
    merge = Merge()
    for layer in layers:
        merge.add(layer.config, layer.origin)
        merge.secrets |= layer.config.secret
        if profile is not None and (options := layer.config.profile.get(profile)):
            merge.add(options, f"{layer.origin}, profile {profile}")
    return merge.settings()


def config_file() -> Path:
    return user_config_path(PROG) / "config.toml"


def problems(error: ValidationError) -> str:
    return "\n".join(f"  {'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())


def parse(text: str, path: Path, base: Path | None = None) -> Config:
    """base: what relative mount sources are relative to (None: they are an error)."""
    try:
        return Config.model_validate(tomllib.loads(text), context={"base": base} if base else None)
    except tomllib.TOMLDecodeError as e:
        fail(f"{path}: {e}")
    except ValidationError as e:
        fail(f"{path}:\n{problems(e)}")


def template() -> str:
    """What a new config starts with: everything commented, only the git config is mounted if there is one."""
    text = Path(__file__).with_name("template.toml").read_text(encoding="utf-8")
    path = "~/.config/git"
    if not Path(path).expanduser().is_dir():
        path = "~/.gitconfig"
    # passwords only get into the sandbox when the user wants that
    if not Path(path).expanduser().exists() or Path(path, "credentials").expanduser().exists():
        return text
    mount = '[[mount]]\nsrc = "{0}"\ndst = "{0}"\n'
    commented = "".join(f"#{line}\n" for line in mount.format("~/.config/git").splitlines())
    return text.replace(commented, mount.format(path))


def create_user() -> None:
    """The user's config, if there is none."""
    path = config_file()
    if path.exists() or path.is_symlink():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as f:
            f.write(template())
    except OSError as e:
        warn(f"no config made: {path}: {e.strerror}")
    else:
        log(f"made {path}; it says what the sandbox gets")


def load_user() -> Layer | None:
    path = config_file()
    try:
        return Layer(str(path), parse(path.read_text(encoding="utf-8"), path))
    except FileNotFoundError:
        return None
