#!/bin/bash
# Entrypoint of the sandbox image: fills in the persistent home from the image, then runs the command.
set -euo pipefail

# terminfo of newer terminals (e.g. xterm-ghostty) may be missing here
infocmp "${TERM:-dumb}" >/dev/null 2>&1 || export TERM=xterm-256color

# What the image installs into the home (rustup, language servers, dotfiles) is added once per image
# build; what is already there is never overwritten.
template=/opt/sandbox-home/.sandbox-template
if ! cmp -s "$template" "$HOME/.sandbox-template"; then
    echo "sandkastl: adding what is missing in $HOME from the image" >&2
    cp -a --update=none /opt/sandbox-home/. "$HOME/"
    cp "$template" "$HOME/.sandbox-template"
fi

exec "$@"
