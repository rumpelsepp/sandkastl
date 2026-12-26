# sandkastl

My personal script for sandboxing AI agents. It only puts together `podman` invocations: Podman does
the isolation, and `sandkastl -n ...` prints the command instead of running it. It is made for my own
setup and may change at any time; you are welcome to use it or to take parts of it.

```sh
sandkastl shell                         # your $SHELL
sandkastl run make test                 # a command
sandkastl --gui profile claude -c       # an agent; everything after its name is its own
```

## Install

You need Podman, git, [uv](https://docs.astral.sh/uv/) and systemd (or `--no-limit`).

```sh
uv tool install git+https://github.com/rumpelsepp/sandkastl
```

The first start pulls the image, Fedora with many development tools (x86_64, over 10 GB unpacked).
`uv tool upgrade sandkastl` updates the script, `sandkastl update` the image and the agents.

The image is rebuilt every week. Once a week, a start in a terminal also checks the registry for a newer one
and asks whether to pull it. If sandkastl was installed with `uv tool` as above, it also says when there is a
newer version.

## Agents

`sandkastl profile NAME` runs `claude`, `opencode`, `codex`, `vibe`, `copilot`, `cursor`, `antigravity` or `pi`.
The image has the open-source ones: `opencode`, `codex`, `vibe` and `pi`. The first start of another installs it
into the home, with the vendor's installer. `sandkastl update` updates both.

To start one by its name: `sandkastl wrapper claude | install -Dm755 /dev/stdin ~/.local/bin/claude`

## Isolation

The sandbox is a rootless container without capabilities. From the host it sees only the current
directory (writable) and what the config mounts. It reaches the internet and the
local network, but not the host's localhost.

What it does not protect from:

- **The project:** a sandbox can change `.git/config`, hooks and build scripts, which then run on the
  host, some already with `git status`.
- **The home:** all sandboxes share one, with the logins in it. For projects you do not trust, use
  another: `sandkastl --volume untrusted`.
- **Leaks:** whatever the sandbox can read, it can send away, also what you mount read-only.
- **`--gui`** passes in Wayland and the GPU, and so the clipboard. Some compositors (e.g. Sway) also let
  programs record the screen and type into other windows, which means full access to the host.
- **`--podman`** allows Podman in the sandbox, with an unmasked `/proc` and `CAP_SYS_CHROOT`.
- **Services** of the host that listen on every address may be reachable.
- **Symlinks:** paths are checked right before the start. A sandbox that already runs in a directory
  above could exchange one in that moment.

sandkastl does not start in your home itself, its hidden directories, system directories, or where its
own config or that of git is. Do not start it in other dotfiles either. Git works only in the root of a
repository, not in a subdirectory, a worktree or a submodule.

## Config

The first start makes a config with everything commented out, except that it mounts your git config if there
is one (and no `credentials` file with passwords next to it). `sandkastl config [PROFILE]` shows what applies, and which file it is from.

```toml
# ~/.config/sandkastl/config.toml
image = "ghcr.io/rumpelsepp/sandkastl:latest"
volume = "sandkastl-home"      # the persistent home
gui = false                    # the default of --gui
podman = false                 # the default of --podman
dotenv = false                 # the default of --dotenv: set the variables of ./.env
pass-env = ["GH_TOKEN"]        # host variables passed in when set
env = { EDITOR = "nvim" }      # fixed values

# Commands that print a secret; they run on the host at every start that needs them
[secret]
github-foo = ["secret-tool", "lookup", "service", "github-foo"]

# Read-only unless writable = true. For Claude Code: CLAUDE.md and managed-settings.json
[[mount]]
src = "~/.config/sandkastl/claude"
dst = "/etc/claude-code"

# Your git config, with what it includes; also shows a `credentials` file with passwords, if you have one
[[mount]]
src = "~/.config/git"
dst = "~/.config/git"          # ~ is the home in the sandbox here

# A short file can stand in the config itself
[[mount]]
dst = "/etc/example.conf"
content = "key = value"

# A profile can set all of the above except [secret]; the agents are built in
[profile.claude]
gui = true

# One of your own: a second Claude with a home, and so a login, of its own
#[profile.zwetschgenmandl]
#command = ["claude"]
#volume = "zwetschgenmandl"
#install = "curl -fsSL https://claude.ai/install.sh | bash"  # run in the sandbox when the command is missing
#update = "claude update"                                    # run by sandkastl update
```

A project can have a `.sandkastl.toml` in its git root, in the same format but without `[secret]`:

```toml
[env-secret]
GH_TOKEN = "github-foo"        # the name of a secret in your config
```

As a sandbox can write to it, sandkastl shows the file and asks before it counts, and again after every
change. It asks the same way for the names of the variables in `.env`.

Later ones win: built-in, your config, the project's, the command line; within a file, the profile.
Mounts (by `dst`) and variables add up. Mount directories rather than single files, which many editors
replace when saving, and keep them out of directories that a sandbox can write to.

## Home

Logins, settings, caches and SSH keys live in the volume `sandkastl-home`; `/ephemeral` is gone when
the container ends. **`podman system prune --volumes` deletes the home** unless you add
`--filter label!=keep`, and `podman system reset` always does.

```sh
sandkastl home copy ~/.claude/skills .claude/  # copy something into it
sandkastl run ssh-keygen                       # none is made for you
sandkastl home ssh-key                         # print the public keys
sandkastl home export home.tar.zst             # with logins and private keys, unencrypted
sandkastl home import home.tar.zst             # never touches an existing home; Podman 6.1 or newer
```

## Limits

All sandboxes together get at most all CPUs but two and 60% of the RAM. `--cpus N` and `--memory SIZE`
change that until the next boot, also for the running ones.

## Development

`ln -s "$PWD/bin/sandkastl" ~/.local/bin/` runs the checkout as `sandkastl`, instead of `uv tool install`.
`just check` runs all checks, `just image` builds the image, `just update-pins` updates its pinned
releases. An image of your own can start with `FROM ghcr.io/rumpelsepp/sandkastl:latest`; it must keep
the user `agent` (1000), its home and the entrypoint.

## License

EUPL-1.2. The image contains software under many licenses of its own.
