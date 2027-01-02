"""Set the pinned releases in image/Containerfile to the latest ones (just update-pins)."""

import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from curlyshed import http

CONTAINERFILE = Path(__file__).parent.parent / "image" / "Containerfile"


@dataclass(frozen=True)
class Pin:
    """A release file, pinned in the Containerfile as ARG NAME=version NAME_SHA256=..."""

    name: str
    repo: str
    tag_prefix: str  # the release tag is tag_prefix + version
    asset: str | None  # file name; {version} is filled in; None: the tag's source archive (GitHub)
    api: str = "https://api.github.com"  # GitHub, or a Forgejo host's /api/v1 (same release API)


PINS = [
    Pin("TYPST", "typst/typst", "v", "typst-x86_64-unknown-linux-musl.tar.xz"),
    Pin("TAMARIN", "tamarin-prover/tamarin-prover", "", "tamarin-prover-{version}-linux64-ubuntu.tar.gz"),
    Pin("MAUDE", "SRI-CSL/Maude", "Maude", "Maude-{version}-linux-x86_64.zip"),
    Pin("DENO", "denoland/deno", "v", "deno-x86_64-unknown-linux-gnu.zip"),
    Pin("FJ", "forgejo-contrib/forgejo-cli", "v", "forgejo-cli-x86_64-linux.tar.gz", "https://codeberg.org/api/v1"),
    Pin("GOSU", "tianon/gosu", "", "gosu-amd64"),
    Pin("NUSHELL", "nushell/nushell", "", "nu-{version}-x86_64-unknown-linux-gnu.tar.gz"),
    Pin("BRUSH", "reubeno/brush", "brush-shell-v", "brush-x86_64-unknown-linux-gnu.tar.gz"),
    Pin("CZKAWKA", "qarmin/czkawka", "", "linux_czkawka_cli_heif_raw_avif_x86_64"),
    Pin("UU_FINDUTILS", "uutils/findutils", "", "findutils-x86_64-unknown-linux-gnu.tar.xz"),
    Pin("UU_DIFFUTILS", "uutils/diffutils", "v", "diffutils-x86_64-unknown-linux-gnu.tar.xz"),
    Pin("UU_SED", "uutils/sed", "", "sed-x86_64-unknown-linux-gnu.tar.xz"),
    Pin("UU_GREP", "uutils/grep", "", "uu_grep-x86_64-unknown-linux-gnu.tar.xz"),
    Pin("BATS_SUPPORT", "bats-core/bats-support", "v", None),
    Pin("BATS_ASSERT", "bats-core/bats-assert", "v", None),
]


# not GitHub releases: libghostty-vt from its tags, Zig (the one Ghostty needs) from ziglang.org
GHOSTTY = "ghostty-org/ghostty"
GHOSTTY_VT_ARCHIVE = "https://github.com/ghostty-org/ghostty/archive/refs/tags/vt-{version}.tar.gz"
ZIG_INDEX = "https://ziglang.org/download/index.json"


def latest(pin: Pin, client: http.Client) -> tuple[str, str]:
    """Version and sha256 of the pin's latest release (GitHub's digest, else downloaded)."""
    response = client.get(f"{pin.api}/repos/{pin.repo}/releases/latest")
    response.raise_for_status()
    release = response.json()
    tag: str = release["tag_name"]
    if not tag.startswith(pin.tag_prefix):
        sys.exit(f"{pin.repo}: release tag {tag} does not start with {pin.tag_prefix!r}")
    version = tag.removeprefix(pin.tag_prefix)
    if pin.asset is None:
        name = f"{pin.repo.rpartition('/')[2]}-{version}.tar.gz"
        return version, sha256_of(f"https://github.com/{pin.repo}/archive/{tag}/{name}", client)
    name = pin.asset.format(version=version)
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    if asset is None:
        sys.exit(f"{pin.repo} {tag}: no release file {name}")
    if (digest := asset.get("digest") or "").startswith("sha256:"):
        return version, digest.removeprefix("sha256:")
    return version, sha256_of(asset["browser_download_url"], client)


def pinned(text: str, name: str) -> tuple[str, str]:
    """Version and sha256 of the pin name in the Containerfile text."""
    m = re.search(rf"\b{name}=(\S+) {name}_SHA256=([0-9a-f]{{64}})\b", text)
    if m is None:
        sys.exit(f"{CONTAINERFILE}: no ARG {name}=... {name}_SHA256=...")
    return m[1], m[2]


def repin(text: str, name: str, version: str, sha256: str) -> str:
    old_version, old_sha = pinned(text, name)
    old = f"{name}={old_version} {name}_SHA256={old_sha}"
    return text.replace(old, f"{name}={version} {name}_SHA256={sha256}")


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def is_release(version: str) -> bool:
    return re.fullmatch(r"\d+\.\d+\.\d+", version) is not None


def sha256_of(url: str, client: http.Client) -> str:
    with TemporaryFile() as output:
        client.get(url, output=output).raise_for_status()
        output.seek(0)
        return hashlib.file_digest(output, "sha256").hexdigest()


def latest_ghostty_vt(client: http.Client) -> tuple[str, str, str]:
    """The newest libghostty-vt (vt-X.Y.Z tag; no GitHub releases): version, sha256 of its
    source archive, and the minimum_zig_version of its build.zig.zon."""
    response = client.get(f"https://api.github.com/repos/{GHOSTTY}/git/matching-refs/tags/vt-")
    response.raise_for_status()
    tags = [ref["ref"].removeprefix("refs/tags/vt-") for ref in response.json()]
    versions = [tag for tag in tags if is_release(tag)]
    if not versions:
        sys.exit(f"{GHOSTTY}: no vt-X.Y.Z tag")
    version = max(versions, key=version_key)
    sha256 = sha256_of(GHOSTTY_VT_ARCHIVE.format(version=version), client)
    zon = client.get(f"https://raw.githubusercontent.com/{GHOSTTY}/vt-{version}/build.zig.zon")
    zon.raise_for_status()
    m = re.search(r'\.minimum_zig_version\s*=\s*"([^"]+)"', zon.text)
    if m is None or not is_release(m[1]):
        sys.exit(f"{GHOSTTY} vt-{version}: no minimum_zig_version X.Y.Z in build.zig.zon")
    return version, sha256, m[1]


def zig_for(minimum: str, client: http.Client) -> tuple[str, str]:
    """The newest Zig release of minimum's X.Y series, at least minimum, and its sha256."""
    response = client.get(ZIG_INDEX)
    response.raise_for_status()
    index = response.json()
    series = version_key(minimum)[:2]
    versions = [
        v for v in index if is_release(v) and version_key(v)[:2] == series and version_key(v) >= version_key(minimum)
    ]
    if not versions:
        sys.exit(f"{ZIG_INDEX}: no Zig {minimum} or a newer patch release")
    version = max(versions, key=version_key)
    return version, index[version]["x86_64-linux"]["shasum"]


def update_pins() -> None:
    """Set every pin in the Containerfile to its latest release."""
    text = CONTAINERFILE.read_text(encoding="utf-8")
    with http.Client() as client:  # follows redirects (the release files are on a CDN)
        updates = [(pin.name, *latest(pin, client)) for pin in PINS]
        ghostty_vt, ghostty_vt_sha256, minimum_zig = latest_ghostty_vt(client)
        updates += [("GHOSTTY_VT", ghostty_vt, ghostty_vt_sha256), ("ZIG", *zig_for(minimum_zig, client))]
        for name, version, sha256 in updates:
            current, _ = pinned(text, name)
            if version != current:
                print(f"{name.lower()} {current} -> {version}")
            text = repin(text, name, version, sha256)
    CONTAINERFILE.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    update_pins()
