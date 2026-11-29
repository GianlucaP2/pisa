"""Adding a skill is a data change: one folder with a `SKILL.md` in a catalog root. A made-up skill is the
only thing in a temporary root next to the built-in one. It loads, the brain retrieves it by its description,
its tools are checked against the registry, and nothing in the code or the built-in catalog changed."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from pisa.brain import skills
from pisa.catalog import CatalogError, load
from pisa.catalog.models import ToolDecl
from pisa.domain.tools import REGISTRY
from tests.effort_world import files_of, fingerprint, load_with, use_root, write

SKILL = (
    "---\nname: bike-chain-care\n"
    'description: "Looking after a bike chain | the user asks how to clean, oil or fix a bike chain | '
    'catena della bici | oliare la catena | la catena stride | bike chain | oil the chain | squeaky chain"\n'
    'metadata:\n  pisa.status: reviewed\n  pisa.title: "Bike chain care"\n'
    '  pisa.tools: "add_task, remember_to"\n---\n'
    "**What matters**: the chain is clean and lightly oiled, never dripping.\n\n"
    "**How Pisa does it**\n- Wipe the chain, oil it, wipe off the extra.\n"
    "- `remember_to` for the next time, when the user wants it.\n\n"
    '**Example (en)**: "Oil the chain every 300 km."\n'
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A catalog root holding the new skill and nothing else."""
    write(tmp_path, "skills/bike-chain-care/SKILL.md", SKILL)
    return tmp_path


@pytest.fixture
def brain_over(root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`pisa.brain.skills.load()` reading the built-in root and the temporary one."""
    use_root(monkeypatch, root)
    skills.load.cache_clear()
    yield
    skills.load.cache_clear()


def test_effort_skill(root: Path, brain_over: None) -> None:
    before = fingerprint()
    tools = [ToolDecl(name=name, effect="read") for name in REGISTRY]

    # the effort: one folder holding one file
    assert files_of(root) == {"skills/bike-chain-care/SKILL.md"}

    # it loads beside the built-in skills, and its tools are checked against the registry
    cat = load_with(root, tools=tools)
    skill = cat.skills["bike-chain-care"]
    assert skill.status == "reviewed" and skill.tools == ("add_task", "remember_to")
    assert set(skill.tools) <= set(REGISTRY)
    assert len(cat.skills) == len(load(tools=tools).skills) + 1

    # the brain's own loader reads it, and retrieval finds it by its description, in either language
    library = skills.Library(skills.load())
    assert skills.named("bike-chain-care") is not None
    for words in ("my bike chain is squeaky, how do I oil it", "come si oliare la catena della bici?"):
        found = library.search(words)
        assert found[0][1].name == "bike-chain-care", words
    assert all(s.name != "bike-chain-care" for _, s in library.search("what is on my calendar tomorrow"))

    # it is offered when a turn has one of its tools, and its body reaches the turn's block
    best = library.search("oil the chain of my bike")[:1]
    assert skills.offered(best, {"add_task"}) == best and skills.offered(best, {"search_my_email"}) == []
    assert "Wipe the chain, oil it" in skills.block(best, "en")

    # nothing but the package changed: no Python, no built-in catalog file
    assert fingerprint() == before
    assert files_of(root) == {"skills/bike-chain-care/SKILL.md"}


def test_effort_skill_naming_a_missing_tool_is_refused(tmp_path: Path) -> None:
    write(
        tmp_path,
        "skills/bike-chain-care/SKILL.md",
        SKILL.replace("add_task, remember_to", "add_task, no_such_tool"),
    )
    tools = [ToolDecl(name=name, effect="read") for name in REGISTRY]
    with pytest.raises(CatalogError) as err:
        load_with(tmp_path, tools=tools)
    assert {(p.file, p.code) for p in err.value.problems} == {
        ("@2/skills/bike-chain-care/SKILL.md", "undeclared_tool")
    }
