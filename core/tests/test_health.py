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
# --lower-policy`), and readyz's `gmail`; 2.10 (additive, bar readyz): the signed undo (`undo` challenge
# action, `pisa-undo/1`, an optional signature body on POST /v1/approvals/{id}/undo), the `applied` card
# kind and its `undo` reply, `key_promotion` (state, `PerceptionIn`, the op `perception_key_promotion`), GET
# /v1/data/export?family=perception, GET /v1/texts/digest, GET /v1/phone-keys, the codes `phone_key_taken` and
# `not_implemented` (501), the optional `X-Pisa-Contract` header of the question and maybe-late reads;
# and not additive, A1-approved: the unauthenticated /readyz no longer carries
# `gmail`. 0.1.16: the undo route's descriptions (the signed undo is verified) and the phone-key routes'
# (the list served, an identical key 200); the export route's description (no 501 sentence); no shape changes.
# 0.1.16 (additive): POST /v1/phone/keys declares its 200 (an identical registration again; the 201's PhoneKey
# body).
# 0.1.16 (additive): `approval_id` on a ledger line, and the optional signed-undo body on POST
# /v1/ledger/{line_id}/undo (the same `ApprovalUndoIn`, with its 403). Descriptions only: the key-promotion
# op's class is `saved_approval` (confirmed).
# 0.1.16 (R8): descriptions only: the two perception reads serve real content to a 2.10 client, the
# key-promotion setting is served (no 501 sentence), and the undo route covers the `applied` card.
# 0.1.18 (google places): GET /v1/app/config (AppConfig, MapsConfig); PlaceDetails gains place_id, rating,
# rating_count, reservable, google_maps_uri and attribution (all nullable).
# 0.1.18 (contract 2.11, all additive): GET /v1/conversations and /v1/conversations/{id}/turns
# (ConversationList, ConversationTurns, ShownObject), the turn error codes (ErrorBody's code enum),
# the discovery's 2.11 line.
# 0.1.19 (contract 2.12, additive): POST /v1/perception takes the optional `backfill_days` (PerceptionIn; the
# signed target `on:<days>` is said in ChallengeIn.target and the route's description); GET
# /v1/perception/backfill-preview (BackfillPreview); PerceptionState gains the optional `backfill`
# (PerceptionBackfill: state running, done, stopped_at_cap, stopped or failed; read, total).
# 0.1.19 (contract 2.12): GET /v1/perception/matters (OpenMatters, OpenMatter, MatterWait); the discovery's
# 2.12 line (DiscoveryContract, ServerDiscovery's example); and, not additive, ConnectionEntry.kind loses
# `phone_maps` (the phone's own maps are removed). The past-days read becomes its own signed act: POST
# /v1/perception/backfill (BackfillIn; op `perception_backfill`, target `days:<n>`, in ChallengeIn) and POST
# /v1/perception/backfill/stop; PerceptionIn loses `backfill_days` and forbids unknown fields. No Apple data:
# Place loses `apple_id`, PlaceDetails `apple_place_id`, PlaceKey `key_id` (and forbids unknown fields),
# PlaceProvider.id and PlacesSettings' orders lose `apple`. Each place names its provider (google, osm or
# user): PlaceSources.search becomes that enum (never null), PlaceSummary gains `provider`.
# 0.1.20 (contract 2.13, additive): the discovery's 2.13 line (DiscoveryContract, ServerDiscovery's example);
# GET /v1/conversations/{id}/turns says a places card's `pick` and `findings` go only to a 2.13 client.
# Spaces: GET /v1/spaces, GET and DELETE /v1/spaces/{id}, POST .../ops and .../undo, GET .../history and
# .../pdf (Spaces, SpaceSummary, Space, SpaceBlock, SpaceOp, SpaceOpsIn, SpaceChanged, SpaceHistory,
# SpaceHistoryEntry, SpacePdfManifest, PdfBlock); the export and erase family `spaces` (SpacesExport,
# SpaceExported; EraseIn, EraseJob, ErasePreview); ErrorBody's `space_conflict` code with its `revision`.
# A space's new events on one card: the approval kind `calendar_create_batch` (Approval, ApprovalDetail)
# and ApprovalDetail.events (BatchEvent).
# Recipes: GET /v1/recipes, DELETE /v1/recipes/{id} and POST /v1/recipes/changes/{change_id}/undo (Recipes,
# Recipe, RecipeGap, ConsolidationChange).
# The batched card after review: BatchEvent.status gains `unclear` and `undone`; GET /v1/approvals says a kind
# newer than the client's contract (a 2.13 card) is left out for it.
# The re-review (2.13, additive): GET /v1/data/export takes `recipes` (RecipesExport, RecipeExported),
# as `pisa data export recipes`; ErrorBody's code `change_superseded` (409: a night's change he changed
# since, whose undo changes nothing); GET /v1/approvals/{id} says a kind newer than the client's contract
# is 404 for it.
# After the E1 fixes (2.13, additive): the spaces export's ops carry their `inverse` (SpaceExportedOp); the
# recipes export carries the runs and the skipped count (RecipeRun, RunCall, RunValue, RunEvent, RunCheck);
# the approvals descriptions after the batch fixes.
# 0.1.21 (contract 2.14, additive): the discovery's 2.14 line (DiscoveryContract, ServerDiscovery's example).
# 0.1.22 (contract 2.15): the discovery's 2.15 line (DiscoveryContract, ServerDiscovery's example); the
# export is a signed act: POST /v1/data/export (DataExportIn; op `data_export` in ChallengeIn, class
# `egress`), and, not additive, GET /v1/data/export answers only 403 `biometric_required` (no family, no
# 200). The export schemas' descriptions name the signed route. A night change's `label`
# (ConsolidationChange, optional); a place's `photo_count` (Place, optional); SpaceBlock's description
# says what a `progress` block's `bind` means; `not_found` is a socket code too (ProtocolErrorCode).
# 0.1.23 (contract 2.16, additive): the discovery's 2.16 line (DiscoveryContract, ServerDiscovery's example);
# GET /v1/drawings/{drawing_id} (DrawingView, DrawingMeta); the PDF manifest's `name_stops` (PdfNameStops,
# PdfUnnamedStop) and its route's description; GooglePromptItem's description names pisa's line over a
# Gmail read.
PUBLISHED_CONTRACT_SHA256 = "02254bf33834dd735cdb9789a9269572ecc614d97fe41c624688fa214b05ff85"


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
