"""`PISA_CATALOG_DIRS`: an extra catalog root reaches the engine, the cards and the skills of a fresh process,
and a changed `SKILL.md` changes the skills library's stamp."""

import os
import subprocess
import sys
from pathlib import Path

from pisa import catalog
from pisa.brain import skills as brain_skills
from pisa.services import skills as skills_service
from tests.effort_world import write
from tests.test_effort_playbook import LOAN_RETURN
from tests.test_effort_skill import SKILL

PROBE = """
from pisa import catalog
from pisa.brain import skills
from pisa.domain import cards, playbooks
print("loan_return" in playbooks.PLAYBOOKS, "loan_return" in cards.CATALOG.playbooks,
      skills.named("bike-chain-care") is not None, len(catalog.roots()))
"""


def _probe(dirs: str) -> str:
    env = {**os.environ, "PISA_CATALOG_DIRS": dirs, "PISA_TIMEZONE": "Europe/Rome"}
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def test_an_extra_root_reaches_playbooks_cards_and_skills(tmp_path: Path) -> None:
    write(tmp_path, "playbooks/loan_return.toml", LOAN_RETURN)
    write(tmp_path, "skills/bike-chain-care/SKILL.md", SKILL)
    assert _probe("") == "False False False 1"
    assert _probe(str(tmp_path)) == "True True True 2"


def test_the_setting_is_a_comma_list(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pisa.settings import get_catalog_settings

    monkeypatch.setenv("PISA_CATALOG_DIRS", " /a/one , /b/two ,")
    get_catalog_settings.cache_clear()
    try:
        assert catalog.roots() == (catalog.BUILTIN_ROOT, Path("/a/one"), Path("/b/two"))
    finally:
        monkeypatch.undo()
        get_catalog_settings.cache_clear()


def test_the_skills_stamp_follows_the_skill_files(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    write(tmp_path, "skills/bike-chain-care/SKILL.md", SKILL)
    from pisa.settings import get_catalog_settings

    monkeypatch.setenv("PISA_CATALOG_DIRS", str(tmp_path))
    get_catalog_settings.cache_clear()
    catalog.reload()
    brain_skills.load.cache_clear()
    try:
        skills_service._library()
        first = skills_service._LIBRARY[0][0]
        assert any("bike-chain-care" in name for name, _, _ in first)
        write(tmp_path, "skills/bike-chain-care/SKILL.md", SKILL + "\n- A new line.\n")
        library = skills_service._library()
        assert skills_service._LIBRARY[0][0] != first
        assert "A new line." in next(s for s in library.skills if s.name == "bike-chain-care").body
    finally:
        monkeypatch.undo()
        get_catalog_settings.cache_clear()
        catalog.reload()
        brain_skills.load.cache_clear()
