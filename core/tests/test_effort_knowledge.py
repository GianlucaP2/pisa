"""Adding knowledge is a data change. The design names three data-only ways (V017 section 1.8):
- the user says it: an assertion, no package at all (a runtime fact, not a file; not tested here);
- one Markdown file in a skill's `references/`: here a new skill folder that carries one;
- vocabulary, which lives in a playbook file: a new kind of thing, of key and of organisation.

Each is a made-up package alone in a temporary root next to the built-in one. A reference file added to a
skill that already exists is not testable from an extra root (two roots may not both hold one skill name);
the test below pins that, so the gap stays visible."""

from pathlib import Path

import pytest

from pisa.catalog import CatalogError, load
from tests.effort_world import files_of, fingerprint, kind_toml, load_with, write

CHAIN_NOTES = "The chain is worn when it measures more than 12.1 inches over 12 links.\n"

SKILL = (
    "---\nname: bike-wear-limits\n"
    'description: "Wear limits of bike parts | the user asks when a chain or a tyre is worn out | '
    'usura della catena | when to replace a chain | worn chain"\n'
    'metadata:\n  pisa.status: reviewed\n  pisa.title: "Bike wear limits"\n---\n'
    "Read `references/chain.md` for the number, and say where it comes from.\n"
)

BOOK_LOAN = (
    'schema = 1\nname = "book_loan"\nguideline = "A book borrowed from a library, until it is returned."\n'
    'identity = "key"\nentity_kind = "book"\nstakes = "normal"\n'
    'states = ["borrowed", "returned"]\n[terminal]\nreturned = "done"\n'
    '[[start]]\nevent = "book_borrowed"\n'
    + kind_toml(
        "book_borrowed",
        "report_done",
        "notification",
        "The library says a book was lent to the user.",
        "optional",
        ("You have borrowed the book.", "Hai preso in prestito il libro.", "Il libro è bello."),
    )
    + kind_toml(
        "book_returned",
        "report_done",
        "notification",
        "The library says the book is back.",
        "required",
        ("Thanks, the book is back.", "Il libro è stato restituito.", "Il libro è in ritardo."),
    )
    + '[[rules]]\nevent = "book_borrowed"\nfrom = ["@new"]\nto = "borrowed"\n'
    '[[rules]]\nevent = "book_returned"\nfrom = ["borrowed"]\nto = "returned"\n'
    '[entity_kinds]\nbook = {}\n[key_kinds]\nisbn = { entity = "book" }\n[org_kinds]\nlibrary = {}\n'
    '[labels.en]\nwhat = "library book"\nstates = { borrowed = "borrowed", returned = "returned" }\n'
)


def test_effort_knowledge_a_reference_text_in_a_skill_folder(tmp_path: Path) -> None:
    before = fingerprint()
    builtin = load()
    write(tmp_path, "skills/bike-wear-limits/SKILL.md", SKILL)
    write(tmp_path, "skills/bike-wear-limits/references/chain.md", CHAIN_NOTES)

    # the effort: one folder, a skill file and the reference text
    assert files_of(tmp_path) == {
        "skills/bike-wear-limits/SKILL.md",
        "skills/bike-wear-limits/references/chain.md",
    }
    cat = load_with(tmp_path)
    assert cat.skills["bike-wear-limits"].references == {"chain.md": CHAIN_NOTES.strip()}
    assert set(cat.skills) == set(builtin.skills) | {"bike-wear-limits"}
    assert cat.digest != builtin.digest  # the text is part of what the catalog is
    assert fingerprint() == before


def test_effort_knowledge_a_reference_cannot_join_a_skill_of_another_root(tmp_path: Path) -> None:
    """The gap: a reference file for a skill that exists is a file in that skill's folder, so it is an edit
    of the built-in catalog. An extra root that names the skill again is a duplicate, not an addition."""
    write(tmp_path, "skills/deliveries/references/customs.md", "Customs fees are paid to the carrier.\n")
    with pytest.raises(CatalogError) as err:
        load_with(tmp_path)
    assert {(p.file, p.code) for p in err.value.problems} == {("@2/skills/deliveries", "unexpected_entry")}


def test_effort_knowledge_new_vocabulary_in_a_playbook_file(tmp_path: Path) -> None:
    before = fingerprint()
    builtin = load()
    write(tmp_path, "playbooks/book_loan.toml", BOOK_LOAN)

    assert files_of(tmp_path) == {"playbooks/book_loan.toml"}
    cat = load_with(tmp_path)
    # a new kind of thing, of key and of organisation, with no migration and no list edited
    assert "book" in cat.entity_kinds and "book" not in builtin.entity_kinds
    assert cat.key_kinds["isbn"].entity == "book" and "isbn" not in builtin.key_kinds
    assert "library" in cat.org_kinds and "library" not in builtin.org_kinds
    assert {"book_borrowed", "book_returned"} <= set(cat.kinds)
    # and it reaches the model: the key kind is in the schema of the bigger catalog, not of the shipped one
    from pisa.brain.extraction import render

    def key_kinds(rendered):  # type: ignore[no-untyped-def]
        return rendered.schema["properties"]["events"]["items"]["properties"]["keys"]["items"]["properties"][
            "kind"
        ]["enum"]

    assert "isbn" in key_kinds(render(cat)) and "isbn" not in key_kinds(render(builtin))
    assert fingerprint() == before
