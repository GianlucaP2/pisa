"""A release branch (pisa/v0122) must say its version everywhere before it is frozen, not only when it is
tagged: core/pyproject.toml's version (what /health reports), the branch's own name and the CHANGELOG's top
entry. `scripts/ci/check_branch_version.py` checks the three on every push; any other branch passes with a
note."""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "scripts" / "ci" / "check_branch_version.py"
CI = REPO / ".github" / "workflows" / "pisa-ci.yml"


def tree(root: Path, pyproject: str, changelog: list[str]) -> Path:
    """A checkout's two files: core/pyproject.toml at `pyproject`, the CHANGELOG with `changelog`'s entries
    under [Unreleased], newest first."""
    (root / "core").mkdir(parents=True)
    (root / "core" / "pyproject.toml").write_text(
        f'[project]\nname = "pisa-assistant"\nversion = "{pyproject}"\n', encoding="utf-8"
    )
    kit = root / "scripts" / "pisa-export" / "kit"
    kit.mkdir(parents=True)
    entries = "".join(f"### {v}\n\n- Something.\n\n" for v in changelog)
    kit.joinpath("CHANGELOG.md").write_text(
        f"# Changelog\n\nIntro.\n\n## [Unreleased]\n\n{entries}## [0.0.1]\n\n### 0.0.1\n", encoding="utf-8"
    )
    return root


def check(branch: str, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(CHECK), branch, "--root", str(root)],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip


def test_a_release_branch_whose_three_versions_agree_passes(tmp_path: Path) -> None:
    done = check("pisa/v0122", tree(tmp_path, "0.1.22", ["0.1.22", "0.1.21"]))
    assert done.returncode == 0, done.stderr
    assert "0.1.22" in done.stdout


def test_pisa_v0121_is_0_1_21(tmp_path: Path) -> None:
    """The branch the rule is read from: pisa/v0121 at its version commit, 0.1.21 in both files."""
    assert check("pisa/v0121", tree(tmp_path, "0.1.21", ["0.1.21", "0.1.20"])).returncode == 0
    assert check("pisa/v0119", tree(tmp_path / "b", "0.1.19", ["0.1.19"])).returncode == 0


def test_the_server_s_version_behind_the_branch_fails_naming_the_three(tmp_path: Path) -> None:
    done = check("pisa/v0122", tree(tmp_path, "0.1.20", ["0.1.22"]))
    assert done.returncode == 1
    assert "pisa/v0122 is 0.1.22" in done.stderr
    assert "core/pyproject.toml says 0.1.20" in done.stderr
    assert "the CHANGELOG's top entry says 0.1.22" in done.stderr
    assert "set core/pyproject.toml's version to 0.1.22" in done.stderr


def test_a_changelog_without_the_branch_s_entry_fails(tmp_path: Path) -> None:
    done = check("pisa/v0122", tree(tmp_path, "0.1.22", ["0.1.21"]))
    assert done.returncode == 1
    assert "the CHANGELOG's top entry says 0.1.21" in done.stderr
    assert "### 0.1.22" in done.stderr
    empty = check("pisa/v0122", tree(tmp_path / "b", "0.1.22", []))
    assert empty.returncode == 1 and "the CHANGELOG's top entry says none" in empty.stderr


def test_a_branch_ahead_of_both_files_fails(tmp_path: Path) -> None:
    done = check("pisa/v0123", tree(tmp_path, "0.1.22", ["0.1.22"]))
    assert done.returncode == 1 and "pisa/v0123 is 0.1.23" in done.stderr


def test_any_other_branch_passes_with_a_note(tmp_path: Path) -> None:
    root = tree(tmp_path, "0.1.20", ["0.1.22"])
    for branch in ("pisa/l0122-c", "main", "pisa/main", "pisa/v0122-hotfix", "pisa/vnext"):
        done = check(branch, root)
        assert done.returncode == 0, branch
        assert "not a release branch" in done.stdout, branch


def test_the_core_job_checks_the_branch_early() -> None:
    text = CI.read_text(encoding="utf-8")
    step = text.index('python3 ../scripts/ci/check_branch_version.py "$BRANCH"')
    assert text.index("BRANCH: ${{ github.ref_name }}") < step  # the name as data, never in the script
    checkout, synced = text.index("actions/checkout@"), text.index("uv sync --frozen")
    assert checkout < step < synced < text.index("uv run pytest")
