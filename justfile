# List recipes
default:
    @just --list

# Run all checks (no changes to files)
check: lint typecheck test

# Formatting and lint rules
lint:
    uv run ruff format --check
    uv run ruff check
    hadolint --failure-threshold error image/Containerfile

# mypy (strict) and ty
typecheck:
    uv run mypy
    uv run ty check

# Unit tests
test *ARGS:
    uv run pytest {{ARGS}}

# Apply ruff formatting and autofixes
fmt:
    uv run ruff format
    uv run ruff check --fix

# Symlink bin/sandkastl into ~/.local/bin, to run this checkout (first: uv tool uninstall sandkastl)
link:
    mkdir -p ~/.local/bin
    ln -sv "$PWD/bin/sandkastl" ~/.local/bin/sandkastl

# Build the image locally; use it with image = "localhost/sandkastl:latest" in the config
image *FLAGS:
    podman build --pull=newer {{FLAGS}} --tag localhost/sandkastl:latest image

# Set the pinned releases in the Containerfile to the latest ones
update-pins:
    uv run tools/update_pins.py
