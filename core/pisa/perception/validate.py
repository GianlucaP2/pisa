"""The validator command: `python -m pisa.perception.validate FILE.json|FILE.jsonl ...`.

A `.json` file holds one observation; a `.jsonl` file holds one per line (blank lines are skipped). For each
problem it prints `<file>:<line> <code> <pointer>`, then a summary line. The output carries file names, line
numbers, codes and pointers only: never a value from an observation. Exit status: 0 when every observation is
whole, 1 when any problem was found, 2 when the catalog does not load or no file was named.
"""

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pisa.catalog import CatalogError, load
from pisa.catalog.loader import Catalog
from pisa.perception.observation import Problem, validate


def _reject_constant(_: str) -> Any:
    raise ValueError("json_constant")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("json_duplicate_key")
        out[key] = value
    return out


def parse(text: str) -> Any:
    """Strict JSON: no NaN or Infinity, no repeated key. Raises `ValueError` (message: a code only)."""
    try:
        return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError:
        raise ValueError("json_syntax") from None
    except RecursionError:
        raise ValueError("json_syntax") from None


def check_file(path: Path, catalog: Catalog) -> tuple[int, list[tuple[int, Problem]]]:
    """(the number of observations read, [(line, problem)])."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0, [(0, Problem("unreadable", ""))]
    if path.suffix == ".jsonl":
        lines = [(n, line) for n, line in enumerate(text.split("\n"), 1) if line.strip()]
    else:
        lines = [(1, text)]
    problems: list[tuple[int, Problem]] = []
    for number, line in lines:
        try:
            obs = parse(line)
        except ValueError as exc:
            problems.append((number, Problem(str(exc), "")))
            continue
        if not isinstance(obs, dict):
            problems.append((number, Problem("schema_type", "")))
            continue
        problems.extend((number, p) for p in validate(obs, catalog))
    return len(lines), problems


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: python -m pisa.perception.validate FILE.json|FILE.jsonl ...", file=sys.stderr)
        return 2
    try:
        catalog = load()
    except CatalogError as err:
        for p in err.problems:
            print(f"catalog {p.file} {p.code} {p.path or '-'}", file=sys.stderr)
        return 2
    seen = bad = 0
    for name in args:
        count, problems = check_file(Path(name), catalog)
        seen += count
        bad += len(problems)
        for line, problem in problems:
            print(f"{name}:{line} {problem.code} {problem.pointer or '#'}")
    print(f"{bad} problem(s) in {seen} observation(s) in {len(args)} file(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
