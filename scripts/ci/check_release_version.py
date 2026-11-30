"""A release tag must be the version the server reports, so /health never says another release's number.

    python3 scripts/ci/check_release_version.py v1.2.3    # exit 0 when core/pyproject.toml says 1.2.3, else 1

The server reports the installed package's version, which is `project.version` in core/pyproject.toml. The
release workflows run this on the checked-out tag before building an image. Standard library only (3.11+).
"""

import sys
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[2] / "core" / "pyproject.toml"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: check_release_version.py <tag, such as v1.2.3>", file=sys.stderr)
        return 2
    tag = argv[0]
    version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    if tag != f"v{version}":
        print(
            f"the tag {tag} is not the version the server reports ({version}, core/pyproject.toml): set "
            f"core/pyproject.toml's version to the release's, then tag that commit",
            file=sys.stderr,
        )
        return 1
    print(f"the tag {tag} is the version the server reports")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
