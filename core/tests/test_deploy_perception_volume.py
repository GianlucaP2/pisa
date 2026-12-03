# SPDX-License-Identifier: AGPL-3.0-only
"""The perception store's encrypted copies need a folder on a server installed from the shipped bundle: the
compose file mounts a named volume at it in the api and the worker, hands the path to both even when an old
.env lacks the variable, and the image creates it for its runtime user alone. Read, not run (no docker on the
test machine). Synthetic data only."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "docker-compose.yml"
DOCKERFILE = ROOT / "core" / "Dockerfile"
FOLDER = "/var/lib/pisa/perception"
VARIABLE = "PISA_PERCEPTION_BLOBS"
SERVICES = ("api", "api-lan", "worker")  # the api is `api` (tailscale, caddy) or `api-lan` (local)


def _services() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def interpolate(value: str, env: dict[str, str]) -> str:
    """Compose's `${NAME:-default}` against `env` (an .env file's variables), nothing else."""
    return re.sub(r"\$\{(\w+):-([^}]*)\}", lambda m: env.get(m.group(1)) or m.group(2), value)


def compose_blobs(env: dict[str, str]) -> str:
    """What the api and the worker are handed as PISA_PERCEPTION_BLOBS, given the .env's variables."""
    seen = {interpolate(str(_services()[name]["environment"].get(VARIABLE, "")), env) for name in SERVICES}
    assert len(seen) == 1, seen
    return seen.pop()


@pytest.mark.parametrize("name", SERVICES)
def test_compose_mounts_the_perception_volume_in_the_api_and_the_worker(name: str) -> None:
    volumes = _services()[name]["volumes"]
    assert f"perception-blobs:{FOLDER}" in volumes
    assert not any(v.startswith("perception-blobs:") and v.endswith(":ro") for v in volumes)


def test_the_volume_is_declared_and_is_a_plain_named_volume() -> None:
    declared = yaml.safe_load(COMPOSE.read_text())["volumes"]
    assert "perception-blobs" in declared and not declared["perception-blobs"]


def test_an_old_env_without_the_variable_gets_the_folder_from_compose() -> None:
    assert compose_blobs({}) == FOLDER
    assert compose_blobs({VARIABLE: "/srv/elsewhere"}) == "/srv/elsewhere"
    for name in SERVICES:
        assert _services()[name]["environment"][VARIABLE] == f"${{{VARIABLE}:-{FOLDER}}}"


@pytest.mark.parametrize("path", ["deploy/.env.example", ".env.example"])
def test_both_env_examples_list_the_variable_with_a_comment(path: str) -> None:
    lines = (ROOT / path).read_text().splitlines()
    at = [i for i, line in enumerate(lines) if re.match(rf"^#? ?{VARIABLE}=", line)]
    assert len(at) == 1
    assert lines[at[0] - 1].startswith("# ") and "copies" in lines[at[0] - 1]  # one line saying what it is


def test_the_image_creates_the_folder_for_its_runtime_user_alone() -> None:
    """Docker fills a new named volume from the image's content at the mount path: owned by the runtime user,
    mode 700, made before USER (a non-root user cannot chown) and not root-owned."""
    text = DOCKERFILE.read_text()
    user = re.search(r"^USER (\S+)$", text, re.MULTILINE)
    assert user is not None and user.group(1) != "root"
    runs = re.findall(r"^RUN (?:[^\n]*\\\n)*[^\n]*", text, re.MULTILINE)  # a RUN with its continuation lines
    run = next((m for m in runs if FOLDER in m), "")
    assert run, "no RUN creates the perception folder"
    assert "mkdir" in run and "chmod 700" in run
    assert re.search(
        rf"chown {user.group(1)}[: ]\S* ?.*{FOLDER}|chown\b[^\n]*{user.group(1)}[^\n]*{FOLDER}", run
    )
    assert text.index(run) < user.start()
    assert "useradd" in text[: text.index(run)]  # the user exists when chown names it
