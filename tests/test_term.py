"""Questions on the terminal; how they are answered is up to vtkit."""

import pytest
import vtkit.confirm
from vtkit.errors import TerminalError

from sandkastl.term import confirm


@pytest.mark.parametrize(("answer", "expected"), [(True, True), (False, False), (None, False)])
def test_confirm(monkeypatch: pytest.MonkeyPatch, answer: bool | None, expected: bool) -> None:
    asked: list[tuple[str, bool]] = []

    def ask(prompt: str, *, default: bool) -> bool | None:
        asked.append((prompt, default))
        return answer

    monkeypatch.setattr(vtkit.confirm, "confirm", ask)
    question = f"Sure{chr(0x202E)}?"  # right-to-left override, which vtkit lets through
    assert confirm(question) is expected
    assert asked == [("Sure\\u202e?", False)]  # escaped, and Enter means no


def test_confirm_without_answer(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def ask(prompt: str, *, default: bool) -> bool | None:
        raise TerminalError("the terminal is gone")

    monkeypatch.setattr(vtkit.confirm, "confirm", ask)
    assert not confirm("Sure?")
    assert "no answer: the terminal is gone" in capsys.readouterr().err
