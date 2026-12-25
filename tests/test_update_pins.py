"""The pins of the release binaries in the Containerfile."""

from tools.update_pins import CONTAINERFILE, PINS, pinned, repin


def test_pins_in_containerfile() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    for name in [*(pin.name for pin in PINS), "GHOSTTY_VT", "ZIG"]:
        version, sha256 = pinned(text, name)
        assert version[0].isdigit()
        assert f"{name}=" in repin(text, name, "9.9.9", "0" * 64)
        assert pinned(repin(text, name, "9.9.9", "0" * 64), name) == ("9.9.9", "0" * 64)
        assert repin(text, name, version, sha256) == text
