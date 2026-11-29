"""Adding a playbook is a data change: one TOML file in a catalog root. A made-up playbook, "a lent item to
return", is the only thing in a temporary root next to the built-in one. It loads, its events open and move a
storyline through the engine, its card says its own words, extraction is offered its kinds, and nothing in the
code or the built-in catalog changed."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pisa.brain import extraction as shipped
from pisa.catalog import load
from tests.effort_world import files_of, fingerprint, kind_toml, load_with, over, write

T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)


LOAN_RETURN = (
    "# The `loan_return` playbook: something the user lent, until it comes back.\n"
    'schema = 1\nname = "loan_return"\n'
    'guideline = "Something the user lent to someone, until it is given back."\n'
    'identity = "thread"\nentity_kind = "case"\nstakes = "normal"\n'
    'states = ["lent", "chased", "returned", "written_off"]\n'
    '[terminal]\nreturned = "done"\nwritten_off = "cancelled"\n'
    '[[start]]\nevent = "item_lent"\n'
    + kind_toml(
        "item_lent",
        "report_done",
        "notification",
        "The user lent something to someone, or the borrower says they have it.",
        "optional",
        ("I lent my drill to Sam for the weekend.", "Ho prestato il trapano a Sam.", "Le trapan est cher."),
    )
    + kind_toml(
        "return_asked",
        "request",
        "action_required",
        "Someone asks for the lent item back, or says it must be returned.",
        "required",
        (
            "Could you bring the drill back on Friday?",
            "Mi riporti il trapano venerdì?",
            "Merci pour le prêt.",
        ),
    )
    + kind_toml(
        "item_returned",
        "report_done",
        "delivery",
        "The lent item is back with the user.",
        "required",
        ("Sam dropped the drill off today.", "Il trapano è tornato.", "Sam a dit qu'il passerait."),
    )
    + kind_toml(
        "item_written_off",
        "refuse_or_cancel",
        "notification",
        "The user gives the item up: it is lost, broken or a gift.",
        "required",
        ("Keep it, it's yours now.", "Tienilo pure.", "Tu me le rendras un jour."),
    )
    + '[[rules]]\nevent = "item_lent"\nfrom = ["@new"]\nto = "lent"\n'
    '[[rules]]\nevent = "return_asked"\nfrom = ["lent", "chased"]\nto = "chased"\n'
    '[[rules]]\nevent = "item_returned"\nfrom = ["lent", "chased"]\nto = "returned"\n'
    '[[rules]]\nevent = "item_written_off"\nfrom = ["lent", "chased"]\nto = "written_off"\n'
    '[actions]\nget_it_back = { kind = "do", task = true }\nitem_is_back = { kind = "check", task = true }\n'
    '[[placements]]\nstate = "chased"\nkey = "get_it_back"\nsource = "asked"\n'
    '[[placements]]\nstate = "returned"\nkey = "item_is_back"\nsource = "playbook"\nafter_days = 1\n'
    "[roles]\nborrower = {}\n"
    '[waiting]\nlent = "borrower"\n'
    '[effects]\nlent = [{ kind = "people", key = "borrower_has_item" }]\n'
    'returned = [{ kind = "other_storylines", key = "loan_closed" }]\n'
    '[labels.en]\nwhat = "lent item"\n'
    'states = { lent = "lent out", chased = "asked back", returned = "returned", written_off = "given up" }\n'
    'roles = { borrower = "the borrower" }\n'
    '[labels.en.actions.get_it_back]\ntitle = "Get the lent item back from {who}"\n'
    'next = "get the lent item back from {who}"\ntodo = "get the lent item back"\n'
    '[labels.en.actions.item_is_back]\ntitle = "Check the lent item is back"\n'
    'next = "check the lent item is back"\ntodo = "check the lent item is back"\n'
    '[labels.it]\nwhat = "oggetto prestato"\n'
    'states = { lent = "prestato", chased = "richiesto indietro", returned = "restituito", '
    'written_off = "lasciato" }\nroles = { borrower = "chi lo ha preso" }\n'
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A catalog root holding the new playbook and nothing else."""
    write(tmp_path, "playbooks/loan_return.toml", LOAN_RETURN)
    return tmp_path


def test_effort_playbook(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = fingerprint()
    builtin = load()

    # the effort: one file, in one folder; the built-in catalog needed nothing
    assert files_of(root) == {"playbooks/loan_return.toml"}

    # it loads beside the built-in playbooks, with its own kinds and words
    cat = load_with(root)
    assert set(cat.playbooks) == set(builtin.playbooks) | {"loan_return"}
    assert cat.fallback == builtin.fallback
    new_kinds = {"item_lent", "return_asked", "item_returned", "item_written_off"}
    assert new_kinds <= set(cat.kinds) and not new_kinds & set(builtin.kinds)
    assert cat.digest != builtin.digest

    engine, cards, extraction = over(monkeypatch, root)
    assert "loan_return" in engine.PLAYBOOKS and new_kinds <= set(engine.EVENT_KINDS)

    # events of its kinds open a storyline and move it: lent, asked back, returned
    assert engine.opens("item_lent", "none") == "loan_return"
    assert engine.opens("item_lent", "owner") == "loan_return"
    events = [
        engine.Ev("e1", "item_lent", T0, actor="owner", hard=True),
        engine.Ev("e2", "return_asked", T0 + timedelta(days=3), actor="owner", hard=True),
    ]
    rep = engine.replay("loan_return", events)
    assert [(s.before, s.after) for s in rep.steps] == [(None, "lent"), ("lent", "chased")]
    plan = engine.plan(rep, events)
    assert (plan.state, plan.next_action) == ("chased", "do")
    assert [(a.kind, a.key, a.status) for a in plan.actions] == [("do", "get_it_back", "task")]
    assert engine.plan(engine.replay("loan_return", events[:1]), events[:1]).waiting_on == "borrower"

    done = [*events, engine.Ev("e3", "item_returned", T0 + timedelta(days=5), hard=True)]
    rep = engine.replay("loan_return", done)
    assert rep.state == "returned" and engine.outcome("loan_return", rep.state) == "done"
    after = engine.plan(rep, done)
    assert [(a.kind, a.key) for a in after.actions] == [("check", "item_is_back")]
    assert ("other_storylines", "loan_closed") in after.effects
    # a close without an exact link stays a proposal, as for every playbook
    soft = [events[0], engine.Ev("e3", "item_returned", T0 + timedelta(days=5), hard=False)]
    assert engine.replay("loan_return", soft).state == "lent"
    assert engine.mail_category(["item_returned"]) == "delivery"
    assert (
        engine.task_title("get_it_back", who="Sam", ref=None, italian=False)
        == "Get the lent item back from Sam"
    )

    # its card says its own words, English for the model and its Italian where the briefing needs it
    card = cards.render(
        cards.CardFacts(
            ref="s1a2b",
            playbook="loan_return",
            state="chased",
            waiting_on="borrower",
            next_task="get_it_back",
            who="Sam",
            key=None,
            last_day="13 Nov",
        )
    )
    assert card.text.startswith("[s1a2b] lent item with Sam: asked back.")
    assert "the borrower" in card.text and "get the lent item back from Sam" in card.text
    assert cards.state_word("returned", True, "loan_return") == "restituito"

    # extraction is offered its kinds and its playbook: the prompt is built from the catalog's views
    event = extraction.schema["properties"]["events"]["items"]["properties"]
    assert new_kinds <= set(event["kind"]["enum"]) and "loan_return" in event["playbook"]["enum"]
    for kind in new_kinds:
        assert kind in extraction.system
    assert "loan_return" in extraction.system and "get_it_back" in extraction.system
    # and the shipped catalog, which never saw the package, does not offer them
    assert "item_lent" not in shipped.render(load()).system

    # nothing but the package changed: no Python, no built-in catalog file
    assert fingerprint() == before
    assert files_of(root) == {"playbooks/loan_return.toml"}
