import hashlib
import importlib.metadata
import json
import subprocess
import sys
import tomllib
from pathlib import Path

from fastapi.testclient import TestClient

from pisa.api.app import create_app
from pisa.api.deps import signed_routes
from pisa.settings import Settings


def test_health_is_ok_without_database() -> None:
    app = create_app(Settings(timezone="Europe/Rome", database_url="postgresql://nobody@127.0.0.1:1/none"))
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_reports_the_package_version() -> None:
    app = create_app(Settings(timezone="Europe/Rome", database_url="postgresql://nobody@127.0.0.1:1/none"))
    reported = TestClient(app).get("/health").json()["version"]
    in_pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())[
        "project"
    ]["version"]
    assert reported == importlib.metadata.version("pisa-assistant") == in_pyproject
    assert app.version == reported


REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "scripts" / "ci" / "check_release_version.py"
# the release workflows in this tree (the public export's kit becomes .github/workflows/release.yml)
RELEASES = (
    ".github/workflows/release.yml",
    ".github/workflows/pisa-release-images.yml",
    "scripts/pisa-export/kit/.github/workflows/release.yml",
)


def _check(tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(CHECK), tag], capture_output=True, text=True, timeout=60, check=False
    )


def test_a_release_tag_must_be_the_version_health_reports() -> None:
    """A tag made on a tree whose server reports another version (v0.1.8 on a 0.1.7 tree) stops the release
    before an image is built."""
    app = create_app(Settings(timezone="Europe/Rome", database_url="postgresql://nobody@127.0.0.1:1/none"))
    reported = TestClient(app).get("/health").json()["version"]
    assert _check(f"v{reported}").returncode == 0
    wrong = _check("v0.0.1")
    assert wrong.returncode == 1
    assert f"the tag v0.0.1 is not the version the server reports ({reported}" in wrong.stderr
    assert _check(reported).returncode == 1  # a release tag starts with v
    workflows = [REPO / w for w in RELEASES if (REPO / w).is_file()]
    assert workflows
    for workflow in workflows:
        text = workflow.read_text(encoding="utf-8")
        step = text.index('python3 scripts/ci/check_release_version.py "$TAG"')
        assert text.index("actions/checkout@") < step < text.index("docker/build-push-action@"), workflow.name


def test_readyz_names_the_failing_check_when_database_is_down() -> None:
    app = create_app(Settings(timezone="Europe/Rome", database_url="postgresql://nobody@127.0.0.1:1/none"))
    response = TestClient(app).get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["database"].startswith("unreachable")


def test_readyz_ok_on_migrated_database(test_database_url: str) -> None:
    app = create_app(Settings(timezone="Europe/Rome", database_url=test_database_url))
    response = TestClient(app).get("/readyz")
    assert response.status_code == 200, response.json()
    assert response.json()["checks"] == {"database": "ok", "schema": "ok"}


def test_without_apns_pisa_is_ready_with_push_off(test_database_url: str, db) -> None:  # type: ignore[no-untyped-def]
    plain = Settings(_env_file=None, timezone="UTC", database_url=test_database_url)  # type: ignore[call-arg]
    assert plain.apns_team_id is None and plain.apns_topic is None
    response = TestClient(create_app(plain)).get("/readyz")
    assert response.status_code == 200 and response.json()["push"] == "off"
    apple = Settings(
        timezone="UTC",
        database_url=test_database_url,
        apns_team_id="A1B2C3D4E5",
        apns_topic="com.example.pisa",
    )
    assert TestClient(create_app(apple)).get("/readyz").json()["push"] == "off"  # no key stored yet
    db.execute("INSERT INTO server_secrets (name, ciphertext, meta) VALUES ('apns', 'x', '{}')")
    assert TestClient(create_app(apple)).get("/readyz").json()["push"] == "on"
    assert TestClient(create_app(plain)).get("/readyz").json()["push"] == "off"  # no team id, no topic


# the contract as published at 2.8 (the app's builds are made against it), with `info.version` (the
# package's version, which moves with every release) blanked: the file differs from the published one in that
# field only. 2.8: the signing policy, the draft link, the feature ids, core:4, one yes, then act (end_state,
# failure_code, latched, retry_available), the signing floor of an unsigned yes and of an outward undo, and a
# documented 403 on every route that takes a signature; 0.1.12: POST /v1/phone/keys describes the one
# replacement of a migrated Face ID key (no shape changes); perc-live: the erase family enum
# gains `perception` (an additive enum value only, no shape or route changes); 2.9 (additive): perception's
# six routes (GET and POST /v1/perception, GET /v1/perception/maybe_late, GET /v1/questions, POST
# /v1/questions/{id}/answer and /undo), their bodies, and the error codes `question_decided`,
# `question_expired`, `perception_off`, `perception_blob_root_missing` and `try_again`; 0.1.15 (additive):
# `restore_to` on the signing policy (the raise back offered after `pisa phone-keys reset
# --lower-policy`), and readyz's `gmail`.
PUBLISHED_CONTRACT_SHA256 = "b8601891f94b442ffc139a2f4a5f6725723831ed7193a418ac438f25e066e8c6"


def _contract(doc: dict[str, object]) -> str:
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"  # gen_openapi.py's form


def test_the_contract_file_is_the_published_one_but_for_its_version() -> None:
    text = (REPO / "protocol" / "openapi.json").read_text(encoding="utf-8")
    doc = json.loads(text)
    assert _contract(doc) == text  # in its generated form, so the digest below covers every byte
    info = doc["info"]
    assert isinstance(info, dict)
    info["version"] = ""
    assert hashlib.sha256(_contract(doc).encode()).hexdigest() == PUBLISHED_CONTRACT_SHA256


def test_every_route_that_takes_a_signature_documents_its_403() -> None:
    """Contract 2.8: the signing policy can refuse any signed route's key (403 `biometric_required`,
    `signature_kind_required`); the contract must say so for each one (the fuzzer found 17 that did not)."""
    app = create_app(Settings(timezone="UTC", database_url="postgresql://unused@127.0.0.1:1/unused"))
    routes = list(signed_routes(app.routes))
    assert len(routes) >= 28
    paths = app.openapi()["paths"]
    missing = [
        f"{method} {route.path}"
        for route in routes
        for method in sorted(route.methods or ())
        if "403" not in paths[route.path][method.lower()]["responses"]
    ]
    assert missing == []
