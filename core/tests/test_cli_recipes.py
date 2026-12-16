"""`pisa recipes`: his recipes without the app. The same service calls and refusals as `/v1/recipes`: the
list as its JSON, a recipe removed, a night's change undone. Synthetic data only; the night's model is a
fake (`test_recipes_night`)."""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from pisa import cli, cli_recipes
from pisa.api.recipes_schemas import Recipes
from pisa.settings import get_settings
from tests import test_recipes_night as night_kit
from tests.conftest import dsn
from tests.test_cli_export_help import help_of


@pytest.fixture
def on_db(db: psycopg.Connection, secrets_key: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PISA_DATABASE_URL", dsn(db))
    monkeypatch.setenv("PISA_SECRETS_KEY", secrets_key)
    get_settings.cache_clear()
    try:
        yield
    finally:
        get_settings.cache_clear()


def test_the_recipes_help_says_what_each_command_does(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_recipes.RECIPES_HELP in help_of(capsys=capsys)
    said = help_of("recipes", capsys=capsys)
    for line in (cli_recipes.LIST_HELP, cli_recipes.REMOVE_HELP, cli_recipes.UNDO_HELP):
        assert line in said, line


def test_he_lists_and_removes_a_recipe_from_the_command_line(
    db: psycopg.Connection, tmp_path: Path, on_db: None, capsys: pytest.CaptureFixture[str]
) -> None:
    night_kit.drafted(db, tmp_path)
    capsys.readouterr()
    assert cli.main(["recipes", "list"]) == 0
    listed = Recipes.model_validate(json.loads(capsys.readouterr().out)).model_dump(mode="json")
    assert [(r["id"], r["status"]) for r in listed["recipes"]] == [("ritiro-pacchi", "draft")]
    assert [c["kind"] for c in listed["changes"]] == ["recipe_drafted"]
    assert cli.main(["recipes", "remove", "ritiro-pacchi"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == cli_recipes.REMOVED.format(id="ritiro-pacchi")
    assert db.execute("SELECT status, removed_by FROM recipes").fetchone() == ("removed", "owner")
    assert cli.main(["recipes", "remove", "no-such-one"]) == 1  # REST's 404 not_found, its words
    assert "There is no such recipe." in capsys.readouterr().err


def test_he_undoes_a_night_s_change_from_the_command_line(
    db: psycopg.Connection, on_db: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from pisa.brain import consolidate as brain

    taste = night_kit.claim(db, "like", "cucina: trattorie romane")
    fake = night_kit.Fake({"tastes": brain.Weighed(items=[(0, "lasting")])}, [])
    night_kit.night(db, lambda s, c, _: c.tastes(night_kit.NIGHT), fake=fake)
    (change,) = db.execute("SELECT id FROM consolidation_changes").fetchall()
    capsys.readouterr()
    assert cli.main(["recipes", "undo", str(change[0])]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == cli_recipes.UNDONE.format(id=change[0])
    assert night_kit.state(db, taste) == "candidate"
    assert cli.main(["recipes", "undo", str(change[0])]) == 1  # REST's 409: already undone
    assert "This change was already undone." in capsys.readouterr().err
    assert cli.main(["recipes", "undo", str(uuid.uuid4())]) == 1  # REST's 404
    assert "There is no such change." in capsys.readouterr().err
    assert cli.main(["recipes", "undo", "not-an-id"]) == 2
