"""The perception routes over the REAL `PerceptionLive` façade (the other route tests use a fake): a refusal
of the façade is the documented answer, never a 500. `turn_on` that cannot start is 409 with its code
(`model_not_configured`, `ai_consent_required`, `perception_blob_root_missing`); `answer` and `undo` while the
user's opt-in is off are 404 `perception_off`."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from pisa.services.perception_live import PerceptionLive
from pisa.settings import get_perception_settings
from tests.conftest import pair_v2_key
from tests.test_perception_api import ANSWER_ID, QUESTION, sign
from tests.test_signing_policy import code, stored_key


@pytest.fixture
def phone(db: psycopg.Connection) -> tuple[str, str, Any, str]:
    """A paired device with a Face ID key (egress asks presence by default) and its device key."""
    device_id, token, _ = pair_v2_key(db)
    return device_id, token, stored_key(db, device_id, "k-bio", "biometric"), "k-bio"


@pytest.fixture
def real(client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The feature on, the gate open, a folder for the copies, and the runtime's own façade."""
    monkeypatch.setenv("PISA_PERCEPTION_BLOBS", str(tmp_path / "blobs"))
    get_perception_settings.cache_clear()
    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    runtime.cards = True
    assert isinstance(runtime.perception, PerceptionLive)
    yield runtime
    get_perception_settings.cache_clear()


def turn_on(client: Any, phone: Any) -> Any:
    return client.post(
        "/v1/perception", json={"enabled": True}, headers=sign(client, phone, "perception_on", "on")
    )


def set_model(db: psycopg.Connection, ref: str | None) -> None:
    db.execute(
        "INSERT INTO model_slots (id, model_ref) VALUES ('perception.extract', %s) "
        "ON CONFLICT (id) DO UPDATE SET model_ref = EXCLUDED.model_ref",
        (ref,),
    )


def test_no_model_in_the_slot_is_409_model_not_configured(client: Any, real: Any, phone: Any) -> None:
    got = turn_on(client, phone)
    assert got.status_code == 409 and code(got) == "model_not_configured"


def test_a_model_the_consent_does_not_cover_is_409_ai_consent_required(
    client: Any, real: Any, phone: Any, db: psycopg.Connection
) -> None:
    from tests.conftest import set_key

    set_key(db, client.app.state.runtime.settings.secrets_key.get_secret_value())
    set_model(db, "openai:gpt-test")  # the disclosure changed after the device's consent
    db.execute("UPDATE devices SET ai_consent_revision = NULL")
    got = turn_on(client, phone)
    assert got.status_code == 409 and code(got) == "ai_consent_required"


def test_no_folder_for_the_copies_is_409_perception_blob_root_missing(
    client: Any, real: Any, phone: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PISA_PERCEPTION_BLOBS")
    get_perception_settings.cache_clear()
    got = turn_on(client, phone)
    assert got.status_code == 409 and code(got) == "perception_blob_root_missing"


def test_a_refusal_carries_the_words_of_the_catalog(client: Any, real: Any, phone: Any) -> None:
    error = turn_on(client, phone).json()["error"]  # the suite's user speaks Italian
    assert error["message"] == "Scegli un modello per la seconda lettura in Impostazioni → Modelli IA."


@pytest.fixture
def store(test_database_url: str) -> Iterator[None]:
    """The perception store in the test database, dropped after (the suite's database does not keep it)."""
    from pisa.perception.store.migrate import migrate

    migrate(test_database_url)
    yield
    with psycopg.connect(test_database_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA perception CASCADE")


def test_answer_and_undo_while_the_opt_in_is_off_are_404_perception_off(
    client: Any, real: Any, phone: Any, store: None
) -> None:
    body = {"reply": "yes", "answer_id": ANSWER_ID}
    answered = client.post(
        f"/v1/questions/{QUESTION}/answer", json=body,
        headers=sign(client, phone, "perception_answer", f"{QUESTION}:yes"),
    )  # fmt: skip
    undone = client.post(
        f"/v1/questions/{QUESTION}/undo", headers=sign(client, phone, "perception_answer", f"{QUESTION}:undo")
    )
    assert (answered.status_code, code(answered)) == (404, "perception_off")
    assert (undone.status_code, code(undone)) == (404, "perception_off")


# -- api-lan: the API process runs as another uid and cannot read the blob folder, the store holds rows ---


@pytest.fixture
def no_kit(real: Any, monkeypatch: pytest.MonkeyPatch, store: None, db: psycopg.Connection) -> Iterator[None]:
    """`deps_for` is None in this process (the folder is owned by 10001, mode 700: building the blob store
    raises OSError) while the opt-in row says on and a question is waiting: the deployment `api-lan` has."""
    from datetime import UTC, datetime

    from pisa.perception import live
    from pisa.perception.live import state as optin
    from pisa.services import perception_live

    optin.set_on(db, datetime.now(UTC))

    def denied(**_: Any) -> Any:
        raise PermissionError("not mine")

    monkeypatch.setattr(live, "build", denied)
    perception_live._built.cache_clear()
    assert perception_live.deps_for(real.settings) is None
    yield
    perception_live._built.cache_clear()


def test_turning_on_when_this_process_has_no_kit_is_409_and_writes_nothing(
    client: Any, no_kit: None, phone: Any, db: psycopg.Connection
) -> None:
    db.execute("UPDATE perception.live SET enabled = false")
    got = turn_on(client, phone)
    assert got.status_code == 409 and code(got) == "perception_blob_root_missing"
    assert db.execute("SELECT enabled FROM perception.live").fetchone() == (False,)


def test_answer_and_undo_when_this_process_has_no_kit_are_409_perception_blob_root_missing(
    client: Any, no_kit: None, phone: Any, db: psycopg.Connection
) -> None:
    db.execute(
        "INSERT INTO perception.question (id, kind, about, options, value, cost, state, released_at) "
        "VALUES (%s, 'link', '[]', '[]', 1, 1, 'released', now())",
        (QUESTION,),
    )
    before = db.execute("SELECT state, count(*) FROM perception.question GROUP BY state").fetchall()
    answered = client.post(
        f"/v1/questions/{QUESTION}/answer", json={"reply": "yes", "answer_id": ANSWER_ID},
        headers=sign(client, phone, "perception_answer", f"{QUESTION}:yes"),
    )  # fmt: skip
    undone = client.post(
        f"/v1/questions/{QUESTION}/undo", headers=sign(client, phone, "perception_answer", f"{QUESTION}:undo")
    )
    assert (answered.status_code, code(answered)) == (409, "perception_blob_root_missing")
    assert (undone.status_code, code(undone)) == (409, "perception_blob_root_missing")
    assert db.execute("SELECT state, count(*) FROM perception.question GROUP BY state").fetchall() == before
    assert before == [("released", 1)] and db.execute(
        "SELECT count(*) FROM perception.observation"
    ).fetchone() == (0,)


def test_the_reads_when_this_process_has_no_kit_are_empty_never_an_error(
    client: Any, no_kit: None, phone: Any
) -> None:
    token = phone[1]
    headers = {"Authorization": f"Bearer {token}"}
    listed = client.get("/v1/questions", headers=headers)
    late = client.get("/v1/perception/maybe_late", headers=headers)
    assert listed.status_code == 200 and listed.json()["questions"] == []
    assert late.status_code == 200 and late.json()["items"] == []
