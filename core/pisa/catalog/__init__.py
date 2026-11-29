"""The catalog: playbooks, sources, skills, tool declarations, tiers and the vocabulary, as data.

The kernel (loader, engine, gate, tier evaluator, broker) imports nothing from the packages by name. It reads
what `load()` returns.
"""

from functools import cache
from pathlib import Path

from pisa.catalog.digest import Digest
from pisa.catalog.loader import BUILTIN_ROOT, Catalog, CatalogError, Problem, load

__all__ = [
    "BUILTIN_ROOT",
    "Catalog",
    "CatalogError",
    "Digest",
    "Problem",
    "current",
    "load",
    "reload",
    "roots",
]


def roots() -> tuple[Path, ...]:
    """The process's catalog roots: the built-in one, then `PISA_CATALOG_DIRS` in order."""
    from pisa.settings import get_catalog_settings  # lazy: settings import the domain

    return (BUILTIN_ROOT, *(Path(p) for p in get_catalog_settings().catalog_dir_list))


@cache
def _load(roots: tuple[Path, ...]) -> Catalog:
    return load(roots)


def current() -> Catalog:
    """The one catalog of this process, loaded once from `roots()`. The engine, the cards, the skills and the
    extraction prompt all read this, so an extra root reaches every one of them."""
    return _load(roots())


def reload() -> None:
    """Forget the loaded catalog: the next `current()` reads the files again."""
    _load.cache_clear()
