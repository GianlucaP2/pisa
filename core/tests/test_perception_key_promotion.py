"""Key-match promotion (D-175 item 3, A1's ruling on Q1): the owner's signed setting, default off.

A terminal step needs a confirmed edge (V14), and a key with no validator confirms nothing, so the courier
feed's `delivered` is held and asked about. With the setting on (`settings.perception.key_promotion`, read
by `store.policy`), a terminal step that moves no money, stated by a record of a source the user connected,
applies without a question when a second statement of the record's own key from an anchored source ties it
to the matter: an earlier record of the same parcel from that feed, bound to the matter. It is recorded as
taken by the promotion (`by = "key_promotion"`), so it can be shown and undone. Off, the product asks, as
before."""

from collections.abc import Iterator
from dataclasses import replace as with_
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from pisa.perception.store import policy, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.migrate import migrate
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_binder import PLAIN, TYPES, courier, order_mail, run_record
from tests.test_perception_replay import code_record, event, own_words


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_keypromotion"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


def setting(conn: psycopg.Connection, value: str | None) -> None:
    """The product's settings row, as `services.settings` stores it (this store's tests migrate the
    perception schema only)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS public.app_settings (key text PRIMARY KEY, value jsonb NOT NULL, "
        "updated_at timestamptz NOT NULL DEFAULT now())"
    )
    doc: dict[str, Any] = {} if value is None else {"perception": {"key_promotion": value}}
    conn.execute(
        "INSERT INTO public.app_settings (key, value) VALUES ('settings', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (Jsonb(doc),),
    )


def delivered(conn: psycopg.Connection, matter: UUID) -> tuple[bool, list[str], str | None, str]:
    """(applied, reasons, by) of the matter's `delivered` step and the matter's state, after a replay."""
    with conn.transaction():
        replay.run(conn, [matter], TYPES)
    row = conn.execute(
        "SELECT s.applied, s.reasons FROM perception.matter_state s JOIN perception.node n ON n.id = "
        "s.event_id WHERE s.matter_id = %s AND n.type = 'event.delivered'",
        (matter,),
    ).fetchone()
    head = conn.execute("SELECT state FROM perception.matter_head WHERE matter_id = %s", (matter,)).fetchone()
    assert row is not None and head is not None
    done = replay.at(conn, TYPES, matter)
    assert done is not None
    by = next((r.by for r in done.records if r.to_state == "delivered"), None)
    return bool(row[0]), list(row[1]), by, head[0]


def parcel(conn: psycopg.Connection, tmp_path: Path, *, shipped_first: bool) -> UUID:
    """A purchase the courier feed's records open: the parcel in transit (with `shipped_first`), then
    delivered."""
    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    if shipped_first:
        run_record(conn, blobs, courier("ZX-5", "2026-11-12T09:00:00Z"), None)
    run_record(conn, blobs, courier("ZX-5", "2026-11-14T09:00:00Z", "delivered", "2"), None)
    row = conn.execute("SELECT id FROM perception.node WHERE class = 'matter'").fetchall()
    assert len(row) == 1
    return row[0][0]


def questions(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM perception.question WHERE kind = 'confirm_step'").fetchone()
    assert row is not None
    return int(row[0])


def test_off_by_default_the_delivered_step_is_held_and_asked(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = parcel(conn, tmp_path, shipped_first=True)
    assert not policy.key_promotion(conn)  # no settings table, no row, no value: off
    assert delivered(conn, matter)[:2] == (False, ["needs_confirmation", "rule.2", "hypothesis"])
    setting(conn, None)
    assert not policy.key_promotion(conn)
    setting(conn, "off")
    assert delivered(conn, matter)[0] is False and questions(conn) == 1


def test_on_the_feed_s_delivered_applies_without_a_question_and_says_so(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = parcel(conn, tmp_path, shipped_first=True)
    setting(conn, "on")
    assert policy.key_promotion(conn)
    applied, reasons, by, state = delivered(conn, matter)
    assert (applied, reasons[0], by, state) == (True, "applied", replay.BY_KEY_PROMOTION, "delivered")
    # turned off again, the step is held and asked again: nothing was written on the edge
    setting(conn, "off")
    applied, reasons, by, state = delivered(conn, matter)
    assert (applied, reasons[0], by, state) == (False, "needs_confirmation", None, "shipped")
    grade = conn.execute(
        "SELECT e.grade FROM perception.edge e JOIN perception.node n ON n.id = e.from_id "
        "WHERE n.type = 'event.delivered' AND upper_inf(e.sys)"
    ).fetchone()
    assert grade == ("hypothesis",)


def test_on_a_single_record_with_no_second_statement_of_its_key_is_still_asked(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = parcel(conn, tmp_path, shipped_first=False)
    setting(conn, "on")
    applied, reasons, by, _ = delivered(conn, matter)
    assert (applied, reasons[0], by) == (False, "needs_confirmation", None)


def test_the_setting_reads_off_when_its_row_is_absent_malformed_or_off(conn: psycopg.Connection) -> None:
    assert not policy.key_promotion(conn)  # no settings table at all
    setting(conn, None)
    conn.execute("DELETE FROM public.app_settings")
    assert not policy.key_promotion(conn)  # the table, no row
    for value in (
        {},
        {"perception": None},
        {"perception": "on"},
        {"perception": {}},
        {"perception": {"key_promotion": None}},
        {"perception": {"key_promotion": True}},
        {"perception": {"key_promotion": "ON"}},
        {"perception": {"key_promotion": "yes"}},
        {"perception": {"key_promotion": {"on": True}}},
        {"perception": {"key_promotion": ["on"]}},
        {"perception": {"key_promotion": "off"}},
        ["on"],
        "on",
        None,
    ):
        conn.execute(
            "INSERT INTO public.app_settings (key, value) VALUES ('settings', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (Jsonb(value),),
        )
        assert not policy.key_promotion(conn), value
    setting(conn, "on")
    assert policy.key_promotion(conn)
    conn.execute("UPDATE public.app_settings SET key = 'other'")
    assert not policy.key_promotion(conn)  # another row's value is not the settings


def test_a_money_step_is_never_promoted_even_when_the_promotion_holds_for_its_edge() -> None:
    """The refund's `refund_granted` moves money (and the matter then waits for it); `refund_refused` closes
    the matter and moves none. With the promotion holding for both edges, only the second is taken without a
    question."""
    refund = TYPES.matters["refund"]
    asked = event("refund_requested", 0, "corroborated", own_words(1), relation="opens")
    granted = with_(event("refund_granted", 1, "corroborated", code_record(2)), promoted=True)
    refused = with_(event("refund_refused", 1, "corroborated", code_record(2)), promoted=True)
    money = next(r for r in refund.rules if r.event == "refund_granted")
    assert money.money and money.to not in refund.state.terminal  # D-188: granted waits for the money
    assert not replay.promotes(refund, money, granted)
    held = replay.replay(refund, [asked, granted]).records[-1]
    assert (held.applied, held.reasons[0], held.by) == (False, "needs_confirmation", None)
    taken = replay.replay(refund, [asked, refused]).records[-1]
    assert (taken.applied, taken.reasons[0], taken.by) == (True, "applied", replay.BY_KEY_PROMOTION)
    # and with the promotion not holding for the edge, the same step is asked about
    asked_about = replay.replay(refund, [asked, with_(refused, promoted=False)]).records[-1]
    assert (asked_about.applied, asked_about.reasons[0]) == (False, "needs_confirmation")


def joined_by_association(
    conn: psycopg.Connection, tmp_path: Path, *, anchored: bool, tracking: str = "LO-48213"
) -> UUID:
    """The shop's order mail opens a purchase and states `LO-48213` whole; the courier feed's records of a
    parcel with number `tracking` (by default that very number) join it by the binder's association (no role
    edge carries the parcel).
    With `anchored`, the user's own mail to the shop makes the shop the purchase's anchored party."""
    from tests.test_perception_party_address import anchors_the_shop

    blobs = BlobStore(tmp_path / "b", FAKE_ROOT_SECRET)
    matter = order_mail(conn, blobs)
    if anchored:
        anchors_the_shop(conn, blobs, matter)
    fp, _ = run_record(conn, blobs, courier(tracking, "2026-11-12T09:00:00Z"), PLAIN)
    assert fp.decision is not None and fp.decision.matter == matter
    run_record(conn, blobs, courier(tracking, "2026-11-14T09:00:00Z", "delivered", "2"), PLAIN)
    roles = conn.execute(
        "SELECT count(*) FROM perception.edge e JOIN perception.node n ON n.id = e.to_id "
        "WHERE e.from_id = %s AND e.type = 'role' AND n.type = 'parcel'",
        (matter,),
    ).fetchone()
    assert roles == (0,)
    return matter


def test_on_a_record_joined_by_association_is_promoted_when_the_anchored_shop_s_mail_states_its_key(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = joined_by_association(conn, tmp_path, anchored=True)
    assert delivered(conn, matter)[:2][0] is False  # off: asked
    setting(conn, "on")
    applied, reasons, by, _ = delivered(conn, matter)
    assert (applied, reasons[0], by) == (True, "applied", replay.BY_KEY_PROMOTION)


def test_on_a_key_only_an_unanchored_sender_s_mail_states_promotes_nothing(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    matter = joined_by_association(conn, tmp_path, anchored=False)
    setting(conn, "on")
    applied, reasons, by, _ = delivered(conn, matter)
    assert (applied, reasons[0], by) == (False, "needs_confirmation", None)


def test_on_an_association_only_join_is_never_promoted(conn: psycopg.Connection, tmp_path: Path) -> None:
    """The binder placed the feed's two records in the anchored shop's purchase, and no statement of their
    key ties them to it (no mail states the tracking number, no role binds the parcel): an association is
    the binder's word, never a key match. The step is asked about, with the setting on too."""
    matter = joined_by_association(conn, tmp_path, anchored=True, tracking="ZX-5")
    setting(conn, "on")
    applied, reasons, by, _ = delivered(conn, matter)
    assert (applied, reasons[0], by) == (False, "needs_confirmation", None)
    edges = conn.execute(
        "SELECT edge_id FROM perception.edge WHERE to_id = %s AND type = 'part_of' AND upper_inf(sys)",
        (matter,),
    ).fetchall()
    assert replay.promotable(conn, matter, [r[0] for r in edges], TYPES) == frozenset()


# --- the owner's signed setting (contract 2.10): off on a fresh install, only a signature turns it on ------


def test_a_fresh_install_reads_off_and_only_a_signed_post_turns_the_promotion_on(
    client: Any, db: Any, conn: psycopg.Connection
) -> None:
    """Fresh install: off, in the store's own database and in the product's. `POST /v1/perception` with
    `key_promotion` is signed (op `perception_key_promotion`, target `on` or `off`): unsigned, or signed for
    the other value, it is refused and nothing changes. PATCH /v1/settings cannot set it, and a PATCH of
    another setting keeps it."""
    from pisa.domain import signing
    from tests.test_perception_api import Fake, sign
    from tests.test_signing_policy import auth, code, stored_key

    assert not policy.key_promotion(conn) and not policy.key_promotion(db)
    assert signing.DEVICE_OP_CLASSES[policy.OP] == "saved_approval"
    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    runtime.perception = Fake()
    from tests.conftest import pair_v2_key

    device_id, token, _ = pair_v2_key(db)
    phone = (device_id, token, stored_key(db, device_id, "k-bio", "biometric"), "k-bio")
    headers = auth(token)
    assert client.get("/v1/perception", headers=headers).json()["key_promotion"] is False

    unsigned = client.post("/v1/perception", headers=headers, json={"key_promotion": True})
    assert (unsigned.status_code, code(unsigned)) == (403, "biometric_required")
    other = client.post(
        "/v1/perception", headers=sign(client, phone, policy.OP, policy.OFF), json={"key_promotion": True}
    )
    assert (other.status_code, code(other)) == (403, "biometric_required")
    on_op = sign(client, phone, "perception_on", policy.ON)
    another_op = client.post("/v1/perception", headers=on_op, json={"key_promotion": True})
    assert (another_op.status_code, code(another_op)) == (403, "biometric_required")
    assert not policy.key_promotion(db)

    done = client.post(
        "/v1/perception", headers=sign(client, phone, policy.OP, policy.ON), json={"key_promotion": True}
    )
    assert done.status_code == 200 and done.json()["key_promotion"] is True
    assert policy.key_promotion(db)
    assert client.get("/v1/perception", headers=headers).json()["key_promotion"] is True
    assert ("turn_on",) not in [c[:1] for c in runtime.perception.calls]  # the opt-in is another setting

    # PATCH /v1/settings cannot set it (no such setting), and does not show it; another PATCH keeps it
    attempt = client.patch("/v1/settings", headers=headers, json={"perception": {"key_promotion": "off"}})
    assert attempt.status_code == 400 and code(attempt) == "validation_failed"
    assert "perception" not in client.get("/v1/settings", headers=headers).json()
    kept = client.patch("/v1/settings", headers=headers, json={"reminders": {"event_lead_min": 20}})
    assert kept.status_code == 200 and "perception" not in kept.json()
    assert policy.key_promotion(db)

    off = client.post(
        "/v1/perception", headers=sign(client, phone, policy.OP, policy.OFF), json={"key_promotion": False}
    )
    assert off.status_code == 200 and off.json()["key_promotion"] is False
    assert not policy.key_promotion(db)
