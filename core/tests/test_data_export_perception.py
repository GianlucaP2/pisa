"""`POST /v1/data/export {"family": "perception"}` (signed from 2.15) and `pisa data export perception`
(contract 2.10; GDPR Art. 20): what the second reading worked out, as data they can keep. Ids, kinds, states,
dates and facet values: never a word of a mail. It is the server's own data (a single-owner server), only
its current state, in a fixed order; an erased item is gone from it; `family` other than `perception` is 400;
the feature off is 404."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from pisa import cli
from pisa.api.schemas import PerceptionExport
from pisa.perception.store import erase as eraser
from pisa.perception.store import replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.migrate import migrate as migrate_perception
from pisa.settings import get_perception_settings, get_settings
from tests.conftest import pair_v2, pair_v2_key
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.phone_signing import export
from tests.test_perception_copass import TYPES, mail, obs_id, run
from tests.test_perception_erase import shipped
from tests.test_perception_expectations import ORDER, order_plan
from tests.test_perception_live import both, url_of
from tests.test_signing_policy import auth, code

MARKER = "quillzenmarker"  # a synthetic word that only a mail holds: it must never reach the export
ROOT = Path(__file__).resolve().parents[2] / "protocol" / "fixtures" / "rest"
ALLOWED = {
    "family", "generated_at", "matters", "entities", "id", "kind", "state", "opened_at", "closed_at",
    "events", "parties", "relation", "at", "by", "sources", "observation_id", "captured_at", "source",
    "role", "entity_id", "type", "facets", "name", "value", "strength",
}  # fmt: skip


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


@pytest.fixture
def store(test_database_url: str, db: psycopg.Connection) -> Iterator[psycopg.Connection]:
    """The perception store in the test database the app runs on, dropped afterwards."""
    migrate_perception(test_database_url)
    yield db
    db.execute("DROP SCHEMA IF EXISTS perception CASCADE")


def order_with_marker(conn: psycopg.Connection, blobs: BlobStore) -> tuple[Any, Any]:
    obs = mail("<o1@lumen-oak.example>", f"{ORDER}\nA note: {MARKER} plumtree.")
    made = run(conn, blobs, obs, order_plan(obs))
    return made["n1"], obs


def seeded(conn: psycopg.Connection, blobs: BlobStore) -> tuple[Any, Any, bytes]:
    """An order (one purchase, one item) and the shipment mail into it; the matter replayed."""
    matter, order = order_with_marker(conn, blobs)
    ship = shipped(conn, blobs, matter)
    with conn.transaction():
        replay.run(conn, [matter], TYPES)
    return matter, order, ship


def get(client: Any, paired: tuple[str, str, Any], family: str = "perception") -> Any:
    """The export, signed by the device's own key (contract 2.15)."""
    device_id, token, key = paired
    return export(client, auth(token), key, family, f"device-{device_id}")


@pytest.fixture
def on(client: Any) -> Any:
    client.app.state.runtime.enabled = frozenset({"perception"})
    return client


def shape(value: Any) -> Any:
    """The keys of a document, whatever its values: lists by their first item."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return None


def keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in keys(v)}
    return set()


def test_the_export_holds_every_matter_step_party_and_entity_of_the_server(
    on: Any, store: psycopg.Connection, blobs: BlobStore
) -> None:
    paired = pair_v2_key(store)
    matter, order, ship = seeded(store, blobs)
    answer = get(on, paired)
    assert answer.status_code == 200, answer.text
    doc = answer.json()
    PerceptionExport.model_validate(doc)
    assert doc["family"] == "perception"
    (m,) = doc["matters"]
    assert m["id"] == str(matter) and m["kind"] == "purchase" and m["closed_at"] is None
    head = store.execute(
        "SELECT state FROM perception.matter_head WHERE matter_id = %s", (matter,)
    ).fetchone()
    assert head is not None and m["state"] == head[0]
    assert [e["kind"] for e in m["events"]] == ["order_placed", "shipped"]  # the replay's order
    assert [e["relation"] for e in m["events"]] == ["part_of", "part_of"]
    assert {e["by"] for e in m["events"]} <= {"model", "code", "owner"}
    first, second = m["events"]
    assert [s["observation_id"] for s in first["sources"]] == [obs_id(order).hex()]
    assert [s["observation_id"] for s in second["sources"]] == [ship.hex()]
    assert all(s["source"] == "mail" for e in m["events"] for s in e["sources"])
    (party,) = m["parties"]
    assert party["role"] == "item"
    (entity,) = doc["entities"]
    assert entity["id"] == party["entity_id"] and entity["type"] == "product"
    assert [(f["name"], f["strength"]) for f in entity["facets"]] == [("name", "name")]
    assert "arco" in entity["facets"][0]["value"]  # the normalised value of the name, not a quote
    nodes = store.execute("SELECT count(*) FROM perception.node WHERE class = 'matter'").fetchone()
    assert nodes == (1,)


def test_the_export_is_ids_dates_and_values_only_and_never_a_word_of_a_mail(
    on: Any, store: psycopg.Connection, blobs: BlobStore
) -> None:
    paired = pair_v2_key(store)
    seeded(store, blobs)
    answer = get(on, paired)
    text = answer.text.lower()
    assert MARKER not in text and "plumtree" not in text
    assert "your order" not in text and "on its way" not in text and "lo-48213" not in text
    assert keys(answer.json()) <= ALLOWED


def test_the_order_is_fixed_and_the_second_read_is_the_first(
    on: Any, store: psycopg.Connection, blobs: BlobStore
) -> None:
    paired = pair_v2_key(store)
    seeded(store, blobs)
    assert get(on, paired).json() == get(on, paired).json()


def test_an_erased_item_is_absent_after_its_erase(
    on: Any, store: psycopg.Connection, blobs: BlobStore
) -> None:
    paired = pair_v2_key(store)
    _, order, ship = seeded(store, blobs)
    eraser.erase(store, [ship], types=TYPES, rule="strict", blobs=blobs)
    doc = get(on, paired).json()
    (m,) = doc["matters"]
    assert [e["kind"] for e in m["events"]] == ["order_placed"]
    assert ship.hex() not in json.dumps(doc)
    eraser.erase(store, [obs_id(order)], types=TYPES, rule="strict", blobs=blobs)
    assert get(on, paired).json()["matters"] == [] and get(on, paired).json()["entities"] == []


def test_a_store_that_is_not_there_exports_nothing(on: Any, db: psycopg.Connection) -> None:
    paired = pair_v2_key(db)
    db.execute("DROP SCHEMA IF EXISTS perception CASCADE")
    doc = get(on, paired).json()
    assert doc["matters"] == [] and doc["entities"] == [] and doc["family"] == "perception"


def test_another_family_is_400_validation_failed(on: Any, db: psycopg.Connection) -> None:
    _, token = pair_v2(db)
    answer = on.post("/v1/data/export", json={"family": "mail"}, headers=auth(token))
    assert answer.status_code == 400 and code(answer) == "validation_failed"
    assert on.post("/v1/data/export", json={}, headers=auth(token)).status_code == 400  # no family at all


def test_while_the_feature_is_off_it_is_404(client: Any, db: psycopg.Connection) -> None:
    paired = pair_v2_key(db)
    client.app.state.runtime.enabled = frozenset()
    answer = get(client, paired)
    assert answer.status_code == 404 and code(answer) == "not_found"


def test_the_export_has_the_shape_of_the_fixture(
    on: Any, store: psycopg.Connection, blobs: BlobStore
) -> None:
    fixture = json.loads((ROOT / "perception_export.json").read_text())
    PerceptionExport.model_validate(fixture)
    paired = pair_v2_key(store)
    seeded(store, blobs)
    doc = get(on, paired).json()
    assert shape(doc) == shape(fixture)


def test_the_command_prints_the_same_json(
    test_database_url: str, secrets_key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    with both(test_database_url, "_pexp") as conn:
        monkeypatch.setenv("PISA_DATABASE_URL", url_of(conn))
        monkeypatch.setenv("PISA_SECRETS_KEY", secrets_key)
        monkeypatch.setenv("PISA_EXPERIMENTAL", "perception")
        get_settings.cache_clear()
        get_perception_settings.cache_clear()
        try:
            matter, _, ship = seeded(conn, BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET))
            capsys.readouterr()
            assert cli.main(["data", "export", "perception"]) == 0
            doc = json.loads(capsys.readouterr().out)
            PerceptionExport.model_validate(doc)
            (m,) = doc["matters"]
            assert m["id"] == str(matter) and [e["kind"] for e in m["events"]] == ["order_placed", "shipped"]
            assert MARKER not in json.dumps(doc) and ship.hex() in json.dumps(doc)
            monkeypatch.setenv("PISA_EXPERIMENTAL", "")
            get_settings.cache_clear()
            assert cli.main(["data", "export", "perception"]) == 1
            captured = capsys.readouterr()
            assert captured.out == "" and "There is no such feature on this server." in captured.err
        finally:
            get_settings.cache_clear()
            get_perception_settings.cache_clear()
