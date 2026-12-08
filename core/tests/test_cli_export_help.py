"""`pisa data` help texts (contract 2.10): the owner's words, and no placeholder left."""

from pathlib import Path

import pytest

from pisa import cli, cli_export


def help_of(*words: str, capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit) as stop:
        cli.main([*words, "--help"])
    assert stop.value.code == 0
    return " ".join(capsys.readouterr().out.split())


def test_data_help_says_what_it_is(capsys: pytest.CaptureFixture[str]) -> None:
    assert "your data on this server" in help_of(capsys=capsys)
    assert "write what pisa holds about you as JSON on stdout" in help_of("data", capsys=capsys)


def test_export_perception_help_is_the_approved_line(capsys: pytest.CaptureFixture[str]) -> None:
    line = (
        "what the second reading worked out from your mail (matters, steps, people and things), as JSON; "
        "never the mail's text"
    )
    assert cli_export.EXPORT_HELP == line
    assert line in help_of("data", "export", capsys=capsys)


def test_no_todo_remains_in_cli_export() -> None:
    assert "TODO" not in Path(cli_export.__file__).read_text()
