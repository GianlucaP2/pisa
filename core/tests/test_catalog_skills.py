"""The skills as catalog packages: each is a folder holding a `SKILL.md` and nothing else, every one loads
through `catalog.load()` with the tools of the registry declared, and each names only tools that exist."""

from pisa import catalog
from pisa.brain import skills
from pisa.catalog.models import ToolDecl
from pisa.domain.tools import REGISTRY


def test_catalog_skills() -> None:
    # the start-up check, with every tool the brain can offer declared: a skill naming another one is refused
    tools = [ToolDecl(name=name, effect="read") for name in REGISTRY]
    cat = catalog.load(tools=tools)
    assert cat.skills and all(s.status == "reviewed" for s in cat.skills.values())
    assert {s.name for s in skills.load()} == set(cat.skills)  # the brain reads the same packages
    folders = sorted(p for p in (catalog.BUILTIN_ROOT / "skills").iterdir() if p.is_dir())
    assert [f.name for f in folders] == sorted(cat.skills)  # one folder per skill, named like it
    for folder in folders:
        assert sorted(p.name for p in folder.iterdir()) == ["SKILL.md"], folder.name  # no scripts, no strays
    for skill in cat.skills.values():
        assert set(skill.tools) <= set(REGISTRY), (skill.name, set(skill.tools) - set(REGISTRY))
