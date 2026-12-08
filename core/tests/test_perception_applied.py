"""The `applied` card (contract 2.10): a step the owner's key promotion applied with no question is shown as
one card that says what pisa did, with one reply, `undo`. It is released at once, outside the day's budget
(it counts neither in `released_today` nor against `per_day`, and never takes a question's place), expires
like the other questions, and a replay again never makes a second one. Its undo (signed: op
`perception_answer`, target `<id>:undo`) holds the step again as if the promotion had not applied it, and the
next replay does not promote it again; the card is decided. The routes: only a 2.10 client sees it, and an
unsigned undo is refused."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.domain.errors import PisaError
from pisa.perception.live import cards, reply
from pisa.perception.store import questions, replay
from pisa.perception.store.migrate import migrate
from tests.conftest import drop_database
from tests.test_perception_binder import TYPES
from tests.test_perception_key_promotion import parcel, setting
from tests.test_perception_live_cards import CONFIG, LABELS, LOCK, NOW, TABLE, ZONE, Recorder, kit

APPLIED_EN = ": pisa marked it “Delivered” on its own, because the mail's order or tracking number matches."
APPLIED_IT = (
    ": pisa l'ha segnato come «Consegna avvenuta» da solo, perché il numero d'ordine o di tracciamento "
    "della mail corrisponde."
)


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_applied"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


def replayed(conn: psycopg.Connection, matter: UUID) -> None:
    with conn.transaction():
        replay.run(conn, [matter], TYPES)


def release(
    conn: psycopg.Connection, now: Any = NOW, config: questions.Config = CONFIG
) -> questions.Released:
    with conn.transaction():
        questions.refresh(conn, TYPES, TABLE, config)
        return questions.release(conn, now, config, ZONE, types=TYPES)


def applied_rows(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT id, state, released_at, expires_at, reply, about, options FROM perception.question "
        "WHERE kind = 'applied' ORDER BY id"
    ).fetchall()


def delivered(conn: psycopg.Connection, matter: UUID) -> tuple[bool, str, str | None]:
    row = conn.execute(
        "SELECT s.applied, s.reasons[1] FROM perception.matter_state s JOIN perception.node n "
        "ON n.id = s.event_id WHERE s.matter_id = %s AND n.type = 'event.delivered'",
        (matter,),
    ).fetchone()
    assert row is not None
    done = replay.at(conn, TYPES, matter)
    assert done is not None
    by = next((r.by for r in done.records if r.to_state == "delivered"), None)
    return bool(row[0]), row[1], by


def promoted(conn: psycopg.Connection, tmp_path: Path) -> UUID:
    matter = parcel(conn, tmp_path, shipped_first=True)
    setting(conn, "on")
    replayed(conn, matter)
    assert delivered(conn, matter) == (True, "applied", replay.BY_KEY_PROMOTION)
    return matter


def render(conn: psycopg.Connection, qid: UUID, lang: str = "en") -> dict[str, Any] | None:
    return cards.render(conn, qid, lang, config=CONFIG, labels=LABELS, types=TYPES, zone=ZONE)


# -- the card ---------------------------------------------------------------------------------------------


def test_a_promoted_step_makes_one_applied_card_released_at_once_outside_the_budget(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = promoted(conn, tmp_path)
    rows = applied_rows(conn)
    assert len(rows) == 1 and rows[0][1] == "candidate"
    qid = rows[0][0]
    assert {"kind": "matter", "id": str(matter)} in rows[0][5]
    done = release(conn)
    assert qid in done.applied and qid not in done.released and done.before == 0
    _, state, released_at, expires_at, said, _, _ = applied_rows(conn)[0]
    assert (state, released_at, expires_at, said) == ("released", NOW, NOW + CONFIG.expire_after, None)
    # outside the budget: it counts neither in released_today nor against per_day
    assert cards.budget(conn, NOW, CONFIG, ZONE) == {"per_day": CONFIG.budget, "released_today": 0}
    listed = cards.listing(conn, NOW, "en", config=CONFIG, labels=LABELS, types=TYPES, zone=ZONE)
    assert [c["id"] for c in listed["questions"]] == [str(qid)]
    card = listed["questions"][0]
    assert card["kind"] == "applied" and card["text"].startswith("Purchase (since ")
    assert card["text"].endswith(APPLIED_EN)
    assert card["note"] is None and card["choices"] is None
    assert card["replies"] == [{"code": "undo", "label": "Undo"}]
    assert card["matter"]["kind"] == "purchase" and isinstance(card["sources"], list)
    italian = render(conn, qid, "it")
    assert italian is not None and italian["text"].endswith(APPLIED_IT)
    assert italian["replies"] == [{"code": "undo", "label": "Annulla"}]


def test_a_replay_again_never_makes_a_second_card(conn: psycopg.Connection, tmp_path: Path) -> None:
    matter = promoted(conn, tmp_path)
    release(conn)
    before = applied_rows(conn)
    for _ in range(2):
        conn.execute("UPDATE perception.matter_head SET replay_sha = '\\x00' WHERE matter_id = %s", (matter,))
        replayed(conn, matter)  # written again, not only skipped as unchanged
        release(conn, NOW + timedelta(hours=1))
    assert applied_rows(conn) == before


def test_an_applied_card_never_takes_a_questions_place_and_expires_like_one(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    promoted(conn, tmp_path)
    nothing = CONFIG.with_budget(0)  # no question may be released today: the applied card still is
    done = release(conn, config=nothing)
    assert len(done.applied) == 1 and done.released == ()
    assert applied_rows(conn)[0][1] == "released"
    later = release(conn, NOW + CONFIG.expire_after)
    assert done.applied[0] in later.expired and applied_rows(conn)[0][1] == "expired"
    listed = cards.listing(
        conn, NOW + CONFIG.expire_after, "en", config=CONFIG, labels=LABELS, types=TYPES, zone=ZONE
    )
    assert all(c["kind"] != "applied" for c in listed["questions"])


def test_with_the_promotion_off_no_applied_card_is_made(conn: psycopg.Connection, tmp_path: Path) -> None:
    matter = parcel(conn, tmp_path, shipped_first=True)
    replayed(conn, matter)
    release(conn)
    assert applied_rows(conn) == []


# -- the undo ---------------------------------------------------------------------------------------------


def undo(conn: psycopg.Connection, tmp: Path, qid: UUID, op_id: str = "nonce-1", **at: Any) -> dict[str, Any]:
    from pisa.perception.store.blobs import BlobStore
    from tests.perception_examples import FAKE_ROOT_SECRET

    return reply.undo(
        conn, kit(BlobStore(tmp / "b", FAKE_ROOT_SECRET)), question=qid, now=at.get("now", NOW), lock=LOCK,
        after=Recorder(), op_id=op_id,
    )  # fmt: skip


def test_the_undo_holds_the_step_again_and_a_replay_does_not_promote_it_again(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = promoted(conn, tmp_path)
    qid = release(conn).applied[0]
    done = undo(conn, tmp_path, qid, now=NOW + timedelta(hours=1))
    assert done == {"question": str(qid), "state": "released"}
    _, state, _, _, said, _, _ = applied_rows(conn)[0]
    assert (state, said) == ("answered", "undo")  # the card is decided
    assert delivered(conn, matter) == (False, "needs_confirmation", None)  # as if never promoted
    head = conn.execute("SELECT state FROM perception.matter_head WHERE matter_id = %s", (matter,)).fetchone()
    assert head == ("shipped",)
    # the next replay keeps it held (the promotion is still on), and asks about it as V14 says
    conn.execute("UPDATE perception.matter_head SET replay_sha = '\\x00' WHERE matter_id = %s", (matter,))
    replayed(conn, matter)
    assert delivered(conn, matter) == (False, "needs_confirmation", None)
    assert len(applied_rows(conn)) == 1
    asked = conn.execute(
        "SELECT count(*) FROM perception.question WHERE kind = 'confirm_step' AND about @> %s::jsonb",
        (f'[{{"kind": "matter", "id": "{matter}"}}]',),
    ).fetchone()
    assert asked == (1,)
    listed = cards.listing(
        conn, NOW + timedelta(hours=1), "en", config=CONFIG, labels=LABELS, types=TYPES, zone=ZONE
    )
    assert all(c["kind"] != "applied" for c in listed["questions"])


def test_the_same_undo_again_answers_the_first_result_and_another_is_409(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    promoted(conn, tmp_path)
    qid = release(conn).applied[0]
    first = undo(conn, tmp_path, qid, "nonce-1")
    assert undo(conn, tmp_path, qid, "nonce-1", now=NOW + timedelta(minutes=5)) == first
    with pytest.raises(PisaError) as decided:
        undo(conn, tmp_path, qid, "nonce-2")
    assert (decided.value.code, decided.value.http_status) == ("question_decided", 409)


def test_an_applied_card_cannot_be_undone_after_it_expires_nor_answered(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = promoted(conn, tmp_path)
    qid = release(conn).applied[0]
    from pisa.perception.store.blobs import BlobStore
    from tests.perception_examples import FAKE_ROOT_SECRET

    with pytest.raises(PisaError) as answered:
        reply.answer(
            conn, kit(BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)), question=qid, reply="yes", choice=None,
            answer_id="tap-1", device="iphone-1", op_id="op-1", now=NOW, lock=LOCK, after=Recorder(),
        )  # fmt: skip
    assert (answered.value.code, answered.value.http_status) == ("validation_failed", 400)
    with pytest.raises(PisaError) as late:
        undo(conn, tmp_path, qid, now=NOW + CONFIG.expire_after)
    assert (late.value.code, late.value.http_status) == ("undo_expired", 409)
    assert delivered(conn, matter) == (True, "applied", replay.BY_KEY_PROMOTION)


# -- the routes -------------------------------------------------------------------------------------------

APPLIED_ID = "6f1c2a5e-4d3b-5a7e-9c10-2b8d4e6f7a03"


def applied_card() -> dict[str, Any]:
    from tests.test_perception_api import CARD

    return CARD | {
        "id": APPLIED_ID, "kind": "applied", "note": None, "replies": [{"code": "undo", "label": "Undo"}],
        "text": "Purchase (since 9 Dec)" + APPLIED_EN,
    }  # fmt: skip


@pytest.fixture
def served(client: Any, db: psycopg.Connection, store: None) -> Any:
    """The feature on, the gate open, and a fake loop that serves one applied card and, on its undo, decides
    it in the product's perception store as the real one does."""
    from tests.test_perception_api import Fake

    class Undoing(Fake):
        async def questions(self, lang: str) -> dict[str, Any]:
            self._do("questions", lang)
            return {"questions": [applied_card()], "budget": {"per_day": 3, "released_today": 0},
                    "day": "2026-12-14"}  # fmt: skip

        async def undo(self, question: str, device: str, op_id: str, lang: str) -> dict[str, Any]:
            self._do("undo", question, device, bool(op_id), lang)
            db.execute(
                "INSERT INTO perception.question (id, kind, about, options, value, cost, state, released_at, "
                "expires_at, answered_at, reply, undone_by) VALUES (%s, 'applied', '[]', '[]', 0, 0, "
                "'answered', now(), now() + interval '2 days', now(), 'undo', %s)",
                (question, op_id),
            )
            return {"question": question, "state": "released"}

    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    runtime.cards = True
    runtime.perception = Undoing()
    return runtime.perception


@pytest.fixture
def store(test_database_url: str) -> Iterator[None]:
    """The perception store in the product's test database, dropped after."""
    migrate(test_database_url)
    yield
    with psycopg.connect(test_database_url, autocommit=True) as c:
        c.execute("DROP SCHEMA perception CASCADE")


def test_only_a_2_10_client_sees_the_applied_card(client: Any, db: psycopg.Connection, served: Any) -> None:
    from tests.conftest import pair_v2
    from tests.test_signing_policy import auth

    _, token = pair_v2(db)
    for value in (None, "2.9", "garbage"):
        headers = auth(token) | ({"X-Pisa-Contract": value} if value else {})
        assert client.get("/v1/questions", headers=headers).json()["questions"] == [], value
    got = client.get("/v1/questions", headers=auth(token) | {"X-Pisa-Contract": "2.10"}).json()
    assert [c["kind"] for c in got["questions"]] == ["applied"]


def test_the_undo_route_is_signed_and_the_same_signed_undo_again_answers_the_first_result(
    client: Any, db: psycopg.Connection, served: Any
) -> None:
    from tests.conftest import pair_v2_key
    from tests.test_perception_api import sign
    from tests.test_signing_policy import auth, code, stored_key

    device_id, token, _ = pair_v2_key(db)
    phone = (device_id, token, stored_key(db, device_id, "k-bio", "biometric"), "k-bio")
    url = f"/v1/questions/{APPLIED_ID}/undo"
    unsigned = client.post(url, headers=auth(token))
    assert (unsigned.status_code, code(unsigned)) == (403, "biometric_required")
    other = client.post(url, headers=sign(client, phone, "perception_answer", f"{APPLIED_ID}:yes"))
    assert (other.status_code, code(other)) == (403, "biometric_required")
    assert served.calls == []
    headers = sign(client, phone, "perception_answer", f"{APPLIED_ID}:undo")
    first = client.post(url, headers=headers)
    assert first.status_code == 200 and first.json() == {"question": APPLIED_ID, "state": "released"}
    again = client.post(url, headers=headers)  # the same nonce, already spent: the first result
    assert again.status_code == 200 and again.json() == first.json()
    assert [c[0] for c in served.calls] == ["undo"]
    stranger = client.post(url, headers=headers | {"X-Pisa-Nonce": "not-the-nonce"})
    assert (stranger.status_code, code(stranger)) == (403, "biometric_required")
