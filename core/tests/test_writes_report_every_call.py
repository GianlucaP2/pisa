"""D-184 §5: N write calls in one turn give N results; never a call that vanishes (SCAN-2 finding 8:
the model called add_task 6 times, one task was made, and no failure was reported)."""

from typing import Any

import psycopg
import pytest

from tests.actions_fake import ActionsGoogle, connect
from tests.assistant_env import set_settings
from tests.test_acting import Model, socket_turns

# a project's phases: different titles and dates, with words in common
PHASES = [
    ("Cantiere via Example, fase 1", "2026-11-02"),
    ("Cantiere via Example, fase 2", "2026-11-16"),
    ("Cantiere via Example, fase 3", "2026-12-01"),
    ("Cantiere via Example, fase 4", "2026-12-15"),
    ("Cantiere via Example, fase 5", "2027-01-12"),
    ("Cantiere via Example, fase 6", "2027-02-26"),
]


@pytest.fixture
def google(http_handler, db, secrets_key) -> ActionsGoogle:  # type: ignore[no-untyped-def]
    fake = ActionsGoogle()
    http_handler["handler"] = fake
    set_settings(db, {"language": "it-IT"})
    connect(db, secrets_key)
    return fake


def tool_returns(db: psycopg.Connection) -> list[Any]:  # the tasks made
    return db.execute("SELECT title FROM tasks ORDER BY title").fetchall()


def test_six_phases_in_one_turn_make_six_tasks(  # type: ignore[no-untyped-def]
    client, db, google, fake_models, secrets_key
) -> None:
    calls = [("add_task", {"title": t, "due": d}) for t, d in PHASES]
    fake_models.default = Model("aggiungi le fasi", calls, steps=True)
    socket_turns(client, db, secrets_key, fake_models.default, "aggiungi le fasi")
    assert [r[0] for r in tool_returns(db)] == sorted(t for t, _ in PHASES)


def test_six_phases_in_parallel_make_six_tasks(  # type: ignore[no-untyped-def]
    client, db, google, fake_models, secrets_key
) -> None:
    calls = [("add_task", {"title": t, "due": d}) for t, d in PHASES]
    fake_models.default = Model("aggiungi le fasi", calls)
    socket_turns(client, db, secrets_key, fake_models.default, "aggiungi le fasi")
    assert len(tool_returns(db)) == 6


def test_numbers_tell_items_apart_and_words_still_join_them() -> None:
    from pisa.domain.tasks import same_item

    assert not same_item("Cantiere via Example, fase 1", "Cantiere via Example, fase 2")
    assert not same_item("Phase 1 review", "Phase 2 review")
    assert same_item("Comprare il latte", "comprare latte")
    assert same_item("Fase 2 progetto", "progetto fase 2")


def test_a_refused_write_carries_its_named_code() -> None:
    import json

    import pytest

    from pisa.domain import results

    text = results.refused("Not added: it is on the list.", "already_listed")
    assert results.status_of(text) == results.ERROR
    assert json.loads(text.splitlines()[-1])["code"] == "already_listed"
    with pytest.raises(ValueError):
        results.error("x", "y", "silently_dropped")


def test_a_twin_is_reported_as_a_named_failure_not_added_twice(  # type: ignore[no-untyped-def]
    client, db, google, fake_models, secrets_key
) -> None:
    calls = [("add_task", {"title": "Ritirare la ricetta"}), ("add_task", {"title": "ritirare ricetta"})]
    fake_models.default = Model("aggiungi due cose", calls, steps=True)
    socket_turns(client, db, secrets_key, fake_models.default, "aggiungi due cose")
    assert len(tool_returns(db)) == 1
    assert fake_models.default.seen >= 3  # two calls, each answered, then the words
