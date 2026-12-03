"""The catalog's digest is a function of what the files mean: not of file order, comments, white space,
Unicode form, the order of a set or the folder they sit in; and every semantic edit moves it."""

import shutil
from pathlib import Path

import pytest

from pisa.catalog import BUILTIN_ROOT, load
from pisa.catalog.models import ToolDecl
from tests.catalog_world import edit, make, write


def digest(root: Path, **kw: object) -> object:
    return load([root], **kw).digest  # type: ignore[arg-type]


@pytest.fixture
def world(tmp_path: Path) -> Path:
    root = tmp_path / "a"
    root.mkdir()
    return make(root)


def copy_of(world: Path, where: Path) -> Path:
    shutil.copytree(world, where)
    return where


def test_the_same_content_in_another_folder_and_another_order_has_the_same_digest(
    world: Path, tmp_path: Path
) -> None:
    other = tmp_path / "b"
    other.mkdir()
    # written in the opposite order, so directory order differs where the file system keeps one
    for rel in (
        "skills/half-done/SKILL.md",
        "skills/tidy-notes/references/more.md",
        "skills/tidy-notes/SKILL.md",
    ):
        write(other, rel, (world / rel).read_text())
    for rel in (
        "sources/notes/adapter.py",
        "sources/notes/source.toml",
        "playbooks/matter.toml",
        "playbooks/sale.toml",
    ):
        write(other, rel, (world / rel).read_text())
    for name in ("tiers.toml", "vocabulary.toml", "retention.toml"):
        shutil.copy(world / name, other / name)
    shutil.copytree(world / "locales", other / "locales")
    shutil.copytree(world / "senses", other / "senses")
    assert digest(world) == digest(other)


def test_comments_white_space_and_line_endings_do_not_change_it(world: Path, tmp_path: Path) -> None:
    before = digest(world)
    other = copy_of(world, tmp_path / "b")
    for rel in ("playbooks/sale.toml", "tiers.toml", "sources/notes/source.toml"):
        text = (other / rel).read_text()
        (other / rel).write_text(
            "# a new comment\n\n" + text.replace("\n", "   # trailing\r\n\r\n"), newline=""
        )
    skill = (other / "skills/tidy-notes/SKILL.md").read_text()
    (other / "skills/tidy-notes/SKILL.md").write_text(skill.replace("\n", "\r\n") + "\r\n\r\n", newline="")
    assert digest(other) == before


def test_the_order_of_a_set_does_not_change_it_but_the_order_of_a_sequence_does(
    world: Path, tmp_path: Path
) -> None:
    before = digest(world)
    other = copy_of(world, tmp_path / "b")
    edit(
        other, "sources/notes/source.toml", 'authors = ["owner", "unknown"]', 'authors = ["unknown", "owner"]'
    )
    edit(
        other,
        "playbooks/sale.toml",
        'from = ["sold", "shipped"]\nto = "delivered"',
        'from = ["shipped", "sold"]\nto = "delivered"',
    )
    edit(other, "tiers.toml", 'grade = "soft"\nconfidence = "low"', 'grade = ["soft"]\nconfidence = "low"')
    assert digest(other) == before
    # rules and tier rows are ordered: the first match wins
    delivered = '[[rules]]\nevent = "delivered"\nfrom = ["shipped", "sold"]\nto = "delivered"\n'
    cancelled = '[[rules]]\nevent = "cancelled"\nfrom = ["sold", "shipped"]\nto = "cancelled"\n'
    edit(other, "playbooks/sale.toml", delivered + cancelled, cancelled + delivered)
    assert digest(other) != before


def test_unicode_form_does_not_change_it(world: Path, tmp_path: Path) -> None:
    edit(
        world,
        "playbooks/sale.toml",
        'guideline = "The user sells something."',
        'guideline = "The user sells café stock."',
    )
    before = digest(world)
    other = copy_of(world, tmp_path / "b")
    edit(other, "playbooks/sale.toml", "café", "café")
    assert digest(other) == before


SEMANTIC = [
    ("playbooks/sale.toml", 'to = "shipped"', 'to = "shipped"\nrepeatable = true'),
    ("playbooks/sale.toml", "after_days = 2", "after_days = 3"),
    ("playbooks/sale.toml", "the courier", "the carrier"),
    ("playbooks/sale.toml", "What shipped is.", "What shipped was."),
    ("playbooks/sale.toml", "Invented shipped en.", "Invented shipped en!"),
    ("playbooks/matter.toml", 'stakes = "normal"', 'stakes = "money"'),
    ("sources/notes/source.toml", "text_days = 14", "text_days = 15"),
    ("sources/notes/source.toml", 'authors = ["owner", "unknown"]', 'authors = ["owner"]'),
    ("skills/tidy-notes/SKILL.md", "Keep the list short.", "Keep the list brief."),
    ("skills/tidy-notes/SKILL.md", "Use when", "Use if"),
    ("skills/tidy-notes/references/more.md", "A longer note.", "A longer text."),
    ("tiers.toml", 'reason = "soft_link"', 'reason = "soft_links"'),
    ("tiers.toml", "rank = 2", "rank = 7"),
    (
        "vocabulary.toml",
        "The writer commits to a specific later action of their own.",
        "The writer commits to a later action.",
    ),
    ("vocabulary.toml", "rank = 3", "rank = 5"),
    ("vocabulary.toml", "trip = {}", "trip = {}\nvisit = {}"),
]


@pytest.mark.parametrize(("rel", "old", "new"), SEMANTIC)
def test_any_semantic_edit_changes_it(world: Path, tmp_path: Path, rel: str, old: str, new: str) -> None:
    before = digest(world)
    other = copy_of(world, tmp_path / "b")
    edit(other, rel, old, new)
    assert digest(other) != before


def test_the_digest_is_kept_per_package_and_per_type(world: Path, tmp_path: Path) -> None:
    before = load([world]).digest
    assert set(before.packages) == {"playbooks", "sources", "skills", "tools", "senses", "matters"}
    assert before.packages["matters"] == {}  # this world has no graph types: tests/test_catalog_graph.py
    assert set(before.packages["playbooks"]) == {"sale", "matter"}
    assert set(before.packages["skills"]) == {"tidy-notes"}  # a draft is not loaded, so it has no digest
    other = copy_of(world, tmp_path / "b")
    edit(other, "playbooks/sale.toml", 'to = "shipped"', 'to = "shipped"\nrepeatable = true')
    after = load([other]).digest
    assert after.packages["playbooks"]["sale"] != before.packages["playbooks"]["sale"]
    assert after.packages["playbooks"]["matter"] == before.packages["playbooks"]["matter"]
    assert after.playbooks != before.playbooks and after.catalog != before.catalog
    # the prefix key of the extraction call does not move for an edit to something else
    assert (after.sources, after.skills, after.tiers, after.vocabulary) == (
        before.sources,
        before.skills,
        before.tiers,
        before.vocabulary,
    )


def test_a_draft_skill_does_not_change_it(world: Path, tmp_path: Path) -> None:
    before = digest(world)
    other = copy_of(world, tmp_path / "b")
    edit(other, "skills/half-done/SKILL.md", "Keep the list short.", "Something else entirely.")
    assert digest(other) == before


def test_the_tools_digest_follows_the_declarations_and_not_their_order(world: Path) -> None:
    a = ToolDecl(name="read_notes", effect="read", tier="always")
    b = ToolDecl(name="add_note", effect="own_write", changes=("add", "note"))
    one = load([world], tools=[a, b]).digest
    assert one.tools == load([world], tools=[b, a]).digest.tools
    assert one.tools != load([world], tools=[a, b.model_copy(update={"slow": True})]).digest.tools
    assert one.playbooks == load([world], tools=[a, b]).digest.playbooks == load([world]).digest.playbooks


def test_the_builtin_digest_is_repeatable() -> None:
    assert load().digest == load([BUILTIN_ROOT]).digest
    assert len(load().digest.catalog) == 64
