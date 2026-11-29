"""What the `test_effort_*` tests share: a temporary catalog root holding one new package, a
fingerprint of the code and catalog that must not change, and the process's catalog views rebuilt over an
extra root.

The engine, the cards and the extraction prompt read the process's catalog (`catalog.current()`) when their
module is imported. `use_root()` sets `PISA_CATALOG_DIRS`; `over()` also runs those modules' own source again,
so what is tested is the shipped code reading a bigger catalog, not a copy of it."""

import hashlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

import pisa
from pisa import catalog
from pisa.brain.extraction import Rendered, render
from pisa.catalog import BUILTIN_ROOT

PISA_DIR = Path(pisa.__file__).resolve().parent


def fingerprint(root: Path = PISA_DIR) -> dict[str, str]:
    """Every file under `root` (bytecode left out) with the hash of its bytes."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def files_of(root: Path) -> set[str]:
    """The files a package needed: everything in its temporary root, as relative paths."""
    return set(fingerprint(root))


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def kind_toml(
    name: str, act: str, category: str, guideline: str, refers_to: str, examples: tuple[str, ...]
) -> str:
    out = (
        f'[kinds.{name}]\nact = "{act}"\nauthor = "any"\nrefers_to = "{refers_to}"\ncategory = "{category}"\n'
        f'guideline = "{guideline}"\n'
    )
    for lang, text in zip(("en", "it"), examples[:2], strict=True):
        out += f'[[kinds.{name}.examples]]\nlang = "{lang}"\ntext = "{text}"\n'
    if len(examples) > 2:
        out += f'[[kinds.{name}.examples]]\nlang = "fr"\ntext = "{examples[2]}"\nnot = true\n'
    return out


def load_with(extra: Path, **kw: object) -> catalog.Catalog:
    return catalog.load([BUILTIN_ROOT, extra], **kw)  # type: ignore[arg-type]


def _again(name: str) -> ModuleType:
    path = PISA_DIR.joinpath(*name.split(".")[1:]).with_suffix(".py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses and pydantic look their module up by name
    spec.loader.exec_module(module)
    return module


def use_root(monkeypatch: pytest.MonkeyPatch, extra: Path) -> None:
    """The process's catalog is the built-in root and `extra` (`PISA_CATALOG_DIRS`), until the test ends (the
    settings cache is reset around every test; the catalog is cached by its roots)."""
    from pisa.settings import get_catalog_settings

    monkeypatch.setenv("PISA_CATALOG_DIRS", str(extra))
    get_catalog_settings.cache_clear()


def over(monkeypatch: pytest.MonkeyPatch, extra: Path) -> tuple[ModuleType, ModuleType, Rendered]:
    """(engine, cards, prompt): `pisa.domain.playbooks` and `pisa.domain.cards` as they are when the catalog
    holds the built-in root and `extra`, and the extraction prompt and schema generated for that catalog. The
    originals come back at the end of the test."""
    use_root(monkeypatch, extra)
    names = ("pisa.domain.playbooks", "pisa.domain.cards")
    for name in names:
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or ModuleType(name))
    engine, cards = (_again(name) for name in names)
    return engine, cards, render(catalog.load([BUILTIN_ROOT, extra]))
