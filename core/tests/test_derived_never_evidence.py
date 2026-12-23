"""Summaries are derived, never evidence (round 4, item 4).

What Pisa stores about a storyline is one of: an event or a verbatim quote (the evidence); a cache of what the
events replay to (the storyline's state and next actor, its `playbook` assertions); a log of codes
(`storyline_change`); or text a model wrote. Only the first may be cited. This file is the guard:

1. a world of storylines (a sale that is cancelled, one that ships, a sale held for the user's yes, a refund
   thread, a booking, a matter, a proposed refund) goes through intake with the fake model; every card, the
   storyline read model and the API are written down; every cache is dropped and rebuilt by the kernel's own
   path (`storylines.recompute`, `change_backfill.backfill_changes`); and the read side is the same bytes;
2. every stored fact cites an event or an item, and every quote it holds is verbatim in that item;
3. the columns of the storyline tables are each classified, and none holds a sentence a model wrote.

Synthetic mail only (example.com)."""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
import pytest

from pisa.domain import cards as card_rules
from pisa.services import change_backfill, storyline_views, storylines
from tests.conftest import pair_v2_key
from tests.mail_world import (
    NOW,
    EventsModel,
    add_mail,
    effect,
    ev,
    google_account,
    rows,
    run_intake,
    with_conn,
)
from tests.test_linker_real_shapes import CANCEL as LINKER_CANCEL
from tests.test_linker_real_shapes import CARE, SHOP, refund_thread
from tests.test_linker_real_shapes import SOLD as LINKER_SOLD
from tests.test_linker_real_shapes import SOLD_TEXT as LINKER_SOLD_TEXT
from tests.test_linker_real_shapes import cancel as linker_cancel
from tests.test_linker_real_shapes import sale as linker_sale
from tests.test_storylines import (
    MARKET,
    OWNER_CTX,
    sale,
)

LATER = NOW + timedelta(days=1)
ROME = ZoneInfo("Europe/Rome")
PERSON = "marco.rossi@example.com"
MATTER = "Invoice copy"
MATTER_TEXT = "Hi, Marco here. Can you send me the invoice copy? Thanks."
LAMP = "You sold: desk lamp"
LAMP_TEXT = (
    "Congratulations! Mia Rossi bought your desk lamp for EUR 20.00.\nOrder ORD-77001. Please ship it."
)
VISIT = "Visit confirmed"
VISIT_TEXT = "Your appointment is on 3 December at 10:00. Booking ref AB-1042."
PROMISE = "Your refund of EUR 40.00 for order ORD-777 will be issued soon."


@pytest.fixture
def auth(client, db):  # type: ignore[no-untyped-def]
    _, token, _ = pair_v2_key(db, "iPhone", "ios")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.patch("/v1/settings", headers=headers, json={"language": "en-US"}).status_code == 200
    return headers


# --- the world ---------------------------------------------------------------------------------------------


def world(db: psycopg.Connection, secrets_key: str) -> None:
    """Storylines of every kind the kernel keeps, built by intake rounds with the fake model."""
    google_account(db)
    model = EventsModel()
    # 1. a sale that ships, and the linker's sale (cancelled in a later round)
    sale(db, model, upto="shipped")  # ORD-12345: sold, label, shipped
    add_mail(db, "l1", sender=SHOP, subject=LINKER_SOLD, text=LINKER_SOLD_TEXT, minutes=400)
    linker_sale(model)
    # 2. a refund thread (the user's ask, the shop's reply with a request)
    refund_thread(db, secrets_key, model, "Re: Refund request - order ORD-82606")
    # 3. a sale whose cancellation names no order: held for the user's yes (a proposed transition)
    add_mail(db, "d1", sender=MARKET, subject=LAMP, text=LAMP_TEXT, minutes=500)
    model.say(LAMP, [ev("order_placed", "Mia Rossi bought your desk lamp for EUR 20.00.",
                        keys=(("order_id", "ORD-77001"),), playbook="marketplace_sale", debtor="owner")])  # fmt: skip  # noqa: E501
    add_mail(db, "d2", sender="support@mail.mercatino-nova.example.com", subject="Re: " + LAMP,
             text="The buyer cancelled. Nothing to do.", thread="t-d1", minutes=530)  # fmt: skip
    model.say("Re: " + LAMP, [ev("cancelled", "The buyer cancelled.")])
    # 4. a booking
    add_mail(db, "b1", sender="info@studio-alba.example.com", name="Studio Medico Alba", subject=VISIT,
             text=VISIT_TEXT, minutes=600)  # fmt: skip
    model.say(VISIT, [ev("appointment", "Your appointment is on 3 December at 10:00.",
                         keys=(("booking_ref", "AB-1042"),), playbook="booking_appointment",
                         at="2026-12-03T10:00:00+01:00")])  # fmt: skip
    # 5. a matter: a person's request to the user
    add_mail(db, "c1", sender=PERSON, name="Marco Rossi", subject=MATTER, text=MATTER_TEXT, minutes=620)
    model.say(MATTER, [ev("request_to_owner", "Can you send me the invoice copy?", playbook="matter",
                          debtor="owner")])  # fmt: skip
    # 6. a refund whose payment is only promised: a proposal on the card, never part of the replay
    add_mail(db, "r1x", sender=PERSON, subject="Refund", name="Shop", minutes=640,
             text="About order ORD-777: I would like a full refund, please.")  # fmt: skip
    add_mail(db, "r2x", sender=PERSON, subject="Re: Refund", thread="t-r1x", minutes=660, text=PROMISE)
    model.say("Refund", [ev("refund_requested", "I would like a full refund, please.", actor="owner",
                            keys=(("order_id", "ORD-777"),), playbook="refund_support")])  # fmt: skip
    model.say("Re: Refund", [ev("refund_granted", PROMISE, keys=(("order_id", "ORD-777"),),
                                status="promised")])  # fmt: skip
    run_intake(db, secrets_key, model)
    # the cancellation of the linker's sale, read in a later round, and the model's effects on it
    add_mail(db, "l2", sender=CARE, subject=LINKER_CANCEL, text="Ben Lanza cancelled order ORD-40636. "
             "You do not need to ship the item and the payment will not be captured.", minutes=700)  # fmt: skip  # noqa: E501
    linker_cancel(model)
    run_intake(db, secrets_key, model)
    # a sale cancelled with effects: the same shape as the sale above, on its own order
    add_mail(db, "e1", sender=MARKET, subject="You sold: trail bike - order ORD-55001",
             text="Congratulations! Noa Bruni bought your trail bike for EUR 300.00.\nOrder ORD-55001.",
             minutes=720)  # fmt: skip
    model.say("You sold: trail bike - order ORD-55001",
              [ev("order_placed", "Noa Bruni bought your trail bike for EUR 300.00.",
                  keys=(("order_id", "ORD-55001"),), playbook="marketplace_sale", debtor="owner")])  # fmt: skip  # noqa: E501
    run_intake(db, secrets_key, model)
    add_mail(db, "e2", sender="support@mail.mercatino-nova.example.com", subject="Order ORD-55001 cancelled",
             text="Noa Bruni cancelled order ORD-55001. You do not need to ship the item.", minutes=740)  # fmt: skip  # noqa: E501
    model.say("Order ORD-55001 cancelled",
              [ev("cancelled", "Noa Bruni cancelled order ORD-55001.", keys=(("order_id", "ORD-55001"),))],
              [effect("other_storylines", "item_free_to_relist", "You do not need to ship the item.",
                      reaction=("do", "relist_item"))])  # fmt: skip
    run_intake(db, secrets_key, model)


def test_the_world_has_every_kind_of_stored_thing(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """The guard reads what the world holds: it must hold each thing the tables below classify."""
    world(db, secrets_key)
    states = {(k, s) for k, s in rows(db, "SELECT kind, state FROM storyline")}
    assert {"marketplace_sale", "refund_support", "booking_appointment", "matter"} <= {k for k, _ in states}
    assert {"cancelled", "waiting", "open"} <= {s for _, s in states}
    assert rows(db, "SELECT count(*) FROM storyline")[0][0] >= 7
    predicates = {
        p for (p,) in rows(db, "SELECT DISTINCT predicate FROM assertion WHERE subject_kind = 'storyline'")
    }
    assert {"state", "action", "effect", "proposed_transition"} <= predicates
    assert rows(db, "SELECT count(*) FROM assertion WHERE provenance = 'extracted'")[0][0] >= 1
    assert rows(db, "SELECT count(*) FROM storyline_event WHERE shown")[0][0] >= 1
    assert rows(db, "SELECT count(*) FROM storyline_change")[0][0] >= 7
    assert rows(db, "SELECT count(*) FROM tasks")[0][0] >= 3


# --- 1. drop every cache, rebuild by replay, compare bytes -------------------------------------------------


def _read_side(db: psycopg.Connection, client: Any, auth: dict[str, str], since: datetime) -> dict[str, Any]:
    """Everything a reader sees of the storylines, as bytes or text: the cards, the read model of each
    storyline (replay and plan), the daily diff and the API's list and detail."""

    async def go(conn: Any) -> dict[str, Any]:
        ids = [
            r[0] for r in await (await conn.execute("SELECT id::text FROM storyline ORDER BY id")).fetchall()
        ]
        cards = await storyline_views.build_cards(conn, LATER, ROME)
        read = {}
        for sid in ids:
            got = await storylines.read(conn, sid)
            assert got is not None
            read[sid] = repr((got.playbook, got.replay, got.plan))
        moves = await storyline_views.daily_diff(conn, since, ROME)
        return {
            "cards": cards.text,
            "cards_foreign": cards.foreign,
            "read": read,
            "diff": card_rules.diff_lines(moves, False),
            "ids": ids,
        }

    side = with_conn(db, go)
    api = {"list": client.get("/v1/storylines?state=all&limit=100", headers=auth).content}
    for sid in side["ids"]:
        got = client.get(f"/v1/storylines/{sid}", headers=auth)
        assert got.status_code == 200, got.text
        api[sid] = got.content
    side["api"] = api
    return side


def _cached(db: psycopg.Connection) -> dict[str, Any]:
    """The cached rows themselves: the storyline's state, next actor and last move, and the assertions the
    playbook writes (the current ones; what ended is the record of what was believed, not a cache). Not
    compared: when a row began to hold (`valid_from`) and the item it was first written on (`source_ref`):
    an unchanged row keeps those from the step that made it, which the replay of the whole storyline does not
    give back (nothing reads them)."""
    return {
        "storyline": rows(db, "SELECT id::text, state, next_actor, updated_at FROM storyline ORDER BY id"),
        "assertions": [
            (sid, pred, json.dumps(value, sort_keys=True), conf, quote)
            for sid, pred, value, conf, quote in rows(
                db,
                "SELECT subject_id, predicate, value, confidence, quote FROM assertion "
                "WHERE subject_kind = 'storyline' AND provenance = 'playbook' AND valid_to IS NULL "
                "ORDER BY subject_id, predicate, value::text",
            )
        ],
    }


async def _drop_caches(conn: Any) -> None:
    """Every row the table in `COLUMNS` marks as a cache or a log: gone, the storyline back to its birth."""
    await conn.execute("DELETE FROM assertion WHERE subject_kind = 'storyline' AND provenance = 'playbook'")
    await conn.execute("DELETE FROM storyline_change")
    await conn.execute("UPDATE storyline SET state = 'open', next_actor = 'none', updated_at = created_at")


async def _rebuild(conn: Any) -> None:
    """The kernel's own path: the replay writes the state, the next action, the effects and the held
    closings again (`recompute`, as the re-triage runs it, with no task work: the tasks are the user's), and
    the log job writes the rows the diff reads."""
    for (sid,) in await (await conn.execute("SELECT id::text FROM storyline ORDER BY id")).fetchall():
        assert await storylines.recompute(conn, sid, LATER, OWNER_CTX, tasks=False) is not None
    await change_backfill.backfill_changes(conn, datetime.now(UTC))


def test_every_cache_rebuilds_from_the_events_to_the_same_bytes(db, secrets_key, client, auth) -> None:  # type: ignore[no-untyped-def]
    world(db, secrets_key)
    since = datetime.now(UTC) - timedelta(hours=1)
    before = _read_side(db, client, auth, since)
    cached = _cached(db)
    assert before["cards"] and before["diff"] and len(before["api"]) == len(before["ids"]) + 1
    assert cached["assertions"] and any(p == "proposed_transition" for _, p, *_ in cached["assertions"])

    with_conn(db, _drop_caches)
    dropped = _cached(db)
    assert dropped != cached  # the drop was felt: nothing is read from what was kept
    assert _read_side(db, client, auth, since) != before

    with_conn(db, _rebuild)
    assert _cached(db) == cached
    after = _read_side(db, client, auth, since)
    for part in ("cards", "cards_foreign", "read", "diff"):
        assert after[part] == before[part], part
    assert after["api"] == before["api"]  # byte for byte


# --- 2. every stored fact cites an event or a verbatim quote -----------------------------------------------


def _text_of(db: psycopg.Connection, item_id: str) -> str:
    return " ".join(
        r[0] for r in rows(db, "SELECT text FROM source_chunk WHERE item_id = %s ORDER BY idx", item_id)
    )


def _words(text: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", text.lower()).split())


def _verbatim(db: psycopg.Connection, quote: str, item_id: str) -> bool:
    """The quote is a stretch of the item's own text (case, spacing and punctuation aside). The gate's own
    test (`gate.quoted_in`) refuses a quote under its minimum length, so a short one is read here."""
    return _words(quote) in _words(_text_of(db, item_id))


def test_every_stored_fact_cites_an_event_or_a_verbatim_quote(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    world(db, secrets_key)
    items = {r[0] for r in rows(db, "SELECT id::text FROM source_item")}
    # an event cites its item and keeps the sender's own words
    for sid, event_id, item_id in rows(
        db, "SELECT storyline_id::text, event_id::text, item_id::text FROM storyline_event"
    ):
        assert event_id is not None and item_id in items, sid
    for quote, item_id in rows(db, "SELECT quote, item_id::text FROM item_event WHERE quote IS NOT NULL"):
        assert _verbatim(db, quote, item_id), quote
    # a fact the code or the model wrote cites an item, and a quote it holds is that item's own words
    seen = 0
    for aid, subject, predicate, prov, ref, quote, value in rows(
        db,
        "SELECT id::text, subject_kind, predicate, provenance, source_ref, quote, value FROM assertion "
        "WHERE provenance <> 'owner'",
    ):
        what = (aid, subject, predicate, prov)
        assert ref in items, what  # an event's item; never only a sentence
        if quote is not None:
            assert _verbatim(db, quote, ref), what
        for key, text in value.items():
            if key == "quote" and text is not None:
                assert _verbatim(db, text, value.get("item") or ref), what  # a held closing's own item
            elif isinstance(text, str):
                assert re.fullmatch(r"[A-Za-z0-9_.:|\-+]{1,64}", text), (what, key)  # a code, a key, an id
        seen += 1
    assert seen > 20
    for task, quote, message in rows(db, "SELECT task_id::text, quote, message_id FROM task_evidence"):
        assert message in items, task
        if quote is not None:
            assert _verbatim(db, quote, message), task
    # the log holds codes and ids, never a sentence
    for kind, before, after, evidence in rows(
        db, "SELECT kind, before, after, evidence FROM storyline_change"
    ):
        for doc in (before, after, evidence):
            for text in _strings(doc):
                assert re.fullmatch(r"[a-z0-9_\-]{1,48}|[0-9a-f\-]{36}|\d{4}-\d\d-\d\dT[\d:+.\-]+", text), (
                    kind,
                    text,
                )
    # an edge's reason is one of the fixed lines the linker writes
    assert {r for (r,) in rows(db, "SELECT DISTINCT reason FROM life_edge WHERE reason IS NOT NULL")} <= {
        "one message names both",
        "the message names a key the entity holds",
        "same thread",
        "a thread-linked message brought keys the storyline does not hold",
        "same sender, no key or thread in common",
        "the owner confirmed it",
    }
    # a storyline's label is its first message's subject as written, trimmed
    for label, subjects in rows(
        db,
        "SELECT s.label, array_agg(m.subject) FROM storyline s "
        "JOIN storyline_event se ON se.storyline_id = s.id "
        "JOIN source_item i ON i.id = se.item_id JOIN email_messages m ON m.id = i.source_ref GROUP BY s.id",
    ):
        assert label is None or label in {" ".join(s.split())[:120] for s in subjects}, label


def _strings(doc: Any) -> list[str]:
    if isinstance(doc, str):
        return [doc]
    if isinstance(doc, dict):
        return [s for v in doc.values() for s in _strings(v)]
    if isinstance(doc, list):
        return [s for v in doc for s in _strings(v)]
    return []


# --- 3. the columns, one by one ----------------------------------------------------------------------------

# class: id (a key or a reference), code (a word from a closed list, enforced by a CHECK or by code), verbatim
# (the other side's own characters, checked against the item), cache (a replay's result: dropped and rebuilt
# above), log (codes and ids only: checked above), shape (a document whose strings are checked above), and
# model (a sentence a model wrote as a fact: not allowed), and model_reading (the one line a model gives
# on why it read an event so: kept and shown as that, read by nothing; pinned below)
COLUMNS: dict[tuple[str, str], str] = {
    ("storyline", "kind"): "code",
    ("storyline", "state"): "cache",
    ("storyline", "standing"): "cache",  # provisional or confirmed: derived by the replay
    ("storyline_event", "pending"): "code",  # why the evidence waits: a reason code
    ("item_event", "fulfilled_by"): "code",  # what meets an ask: a closed set
    ("storyline", "next_actor"): "cache",
    ("storyline", "label"): "verbatim",  # the opening message's subject
    ("storyline", "source"): "code",
    ("storyline", "thread_id"): "id",
    ("storyline_event", "kind"): "code",
    ("storyline_event", "undone_by"): "code",
    ("storyline_change", "kind"): "log",
    ("storyline_change", "reason"): "log",
    ("storyline_change", "decided_by"): "log",
    ("storyline_change", "undone_by"): "log",
    ("storyline_change", "before"): "log",
    ("storyline_change", "after"): "log",
    ("storyline_change", "evidence"): "log",
    ("assertion", "subject_kind"): "code",
    ("assertion", "subject_id"): "id",
    ("assertion", "predicate"): "code",
    ("assertion", "object_kind"): "code",
    ("assertion", "object_id"): "id",
    ("assertion", "provenance"): "code",
    ("assertion", "source"): "code",
    ("assertion", "source_ref"): "id",
    ("assertion", "quote"): "verbatim",
    ("assertion", "value"): "shape",
    ("item_event", "kind"): "code",
    ("item_event", "playbook"): "code",
    ("item_event", "status"): "code",
    ("item_event", "actor"): "code",
    ("item_event", "debtor"): "code",
    ("item_event", "counterparty"): "verbatim",  # the sender's name as the header wrote it
    ("item_event", "quote"): "verbatim",
    ("item_event", "keys"): "verbatim",
    ("item_event", "chunk_ids"): "id",
    ("item_event", "when_expr"): "verbatim",
    ("item_event", "confidence"): "code",
    ("item_event", "alt_kind"): "code",
    ("item_event", "grade"): "code",
    ("item_event", "tier"): "code",
    ("item_event", "reason"): "code",
    ("item_event", "flags"): "code",
    ("item_event", "origin"): "code",
    ("item_event", "basis"): "model_reading",  # the model's own one-line reading: shown, never evidence
    ("life_edge", "grade"): "code",
    ("life_edge", "state"): "code",
    ("life_edge", "src_kind"): "code",
    ("life_edge", "src_id"): "id",
    ("life_edge", "dst_kind"): "code",
    ("life_edge", "dst_id"): "id",
    ("life_edge", "relation"): "code",
    ("life_edge", "reason"): "code",  # one of the fixed lines, checked above
    ("life_edge", "decided_by"): "code",
    ("life_edge", "source"): "code",
    ("entity", "kind"): "code",
    ("entity", "issuer"): "verbatim",
    ("entity", "source"): "code",
    ("entity_key", "key_kind"): "code",
    ("entity_key", "issuer"): "verbatim",
    ("entity_key", "value"): "verbatim",
    ("entity_key", "verbatim_source"): "verbatim",
    ("entity_key", "message_id"): "id",
    ("task_evidence", "message_id"): "id",
    ("task_evidence", "quote"): "verbatim",
    ("task_evidence", "transition"): "code",
}


def test_every_stored_text_column_is_classified_and_none_is_a_models_sentence(db) -> None:  # type: ignore[no-untyped-def]
    tables = sorted({t for t, _ in COLUMNS})
    found = {
        (t, c)
        for t, c in rows(
            db,
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = ANY(%s) AND data_type IN ('text', 'jsonb', 'ARRAY', 'character varying')",
            tables,
        )
    }
    assert found - set(COLUMNS) == set(), (
        "a new text column: say what it holds (id, code, verbatim, cache, log)"
    )
    assert set(COLUMNS) - found == set(), "a classified column that no longer exists"
    models = sorted(f"{t}.{c}" for (t, c), kind in COLUMNS.items() if kind == "model")
    assert models == [], f"a sentence a model wrote is stored as a fact: {models}"
    readings = sorted(f"{t}.{c}" for (t, c), kind in COLUMNS.items() if kind == "model_reading")
    assert readings == ["item_event.basis"], "the model's reading is one column, and it is pinned below"


# --- 4. the model's reading (`item_event.basis`) is read by nothing that decides --------------------------

MARKER = "the model reads this as a cancellation because the buyer says so"
BASIS_FILES = {  # every file that names `basis`: storage, the evidence view and the API, the purge, the
    # extraction's schema, the gate's carrying it from the answer to the row; the rest is the drawings' own
    "api/drawings.py", "api/schemas.py", "brain/drawing_tools.py", "brain/extraction.py",
    "brain/present_tools.py", "brain/view_tools.py", "domain/gate.py", "domain/sheet.py", "domain/visual.py",
    "services/a2ui.py",
    "services/conversation.py", "services/drawings.py", "services/forse.py", "services/intake_purge.py",
    "services/session_messages.py", "services/storyline_api.py", "services/storylines.py",
    "services/views.py",
}  # fmt: skip
BASIS_LINES = {  # where the decision-side files touch it: carried from the answer to the row and back
    "domain/gate.py": ["basis: str", "basis: str | None = None", "basis=e.basis or None,"],
    "services/storylines.py": [
        '"alt_kind, basis, flags, origin, storyline_id, fulfilled_by) VALUES (%s, %s, %s, %s, %s, %s, "',
        "ev.basis,",
        '"e.counterparty, e.confidence, e.alt_kind, e.basis, e.when_expr, e.occurred_at, e.flags, e.origin, "',  # noqa: E501
        "basis=row[11],",
        # judge_members rebuilds each member's event from its row, to judge it again at its own place
        '"e.quote, e.grade, e.playbook, e.status, e.conditional, e.confidence, e.alt_kind, e.basis, "',
        'basis=r["basis"],',
    ],
}  # fmt: skip


def test_the_models_reading_is_named_only_where_it_is_stored_or_shown() -> None:
    from pathlib import Path

    root = Path(storylines.__file__).parent.parent
    # The guard is the old engine's. Perception (`pisa/perception/`) uses the word for other things: an edge
    # grade's support kinds (spec 3.5, `create_edge`'s output) and an observation clock's basis (spec 2's
    # `times.clock.basis`); perception's own guards are its tests.
    perception = root / "perception"
    named = {
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if not p.is_relative_to(perception) and re.search(r"\bbasis\b", p.read_text())
    }
    assert named == BASIS_FILES
    for name, lines in BASIS_LINES.items():
        got = [ln.strip() for ln in (root / name).read_text().splitlines() if re.search(r"\bbasis\b", ln)]
        assert got == lines, name


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _names(db: psycopg.Connection) -> dict[str, str]:
    """Every id of a run by what it names (the mail, the kind, the title), so two runs read alike."""
    names: dict[str, str] = {}
    for iid, ref in rows(db, "SELECT id::text, source_ref FROM source_item"):
        names[iid] = f"item:{ref}"
    for eid, ref, kind, _ in rows(
        db, "SELECT e.id::text, i.source_ref, e.kind, e.created_at FROM item_event e JOIN source_item i ON i.id = e.item_id"  # noqa: E501
    ):  # fmt: skip
        names[eid] = f"event:{ref}:{kind}"
    for seid, evid in rows(db, "SELECT id::text, event_id::text FROM storyline_event"):
        names[seid] = "se:" + names.get(evid, "?")
    for sid, kind, label in rows(db, "SELECT id::text, kind, label FROM storyline"):
        names[sid] = f"storyline:{kind}:{label}"
    for tid, title in rows(db, "SELECT id::text, title FROM tasks"):
        names[tid] = f"task:{title}"
    for eid, values in rows(  # every key of the entity, in order: one name whatever the row order
        db, "SELECT entity_id::text, string_agg(value, '+' ORDER BY value) FROM entity_key GROUP BY 1"
    ):
        names.setdefault(eid, f"entity:{values}")
    return names


def _normal(text: str, names: dict[str, str]) -> str:
    for ident, name in names.items():
        text = text.replace(ident, name).replace("s" + ident.replace("-", "")[:6], "ref:" + name)
    return _UUID.sub("<id>", text)


def _everything(db: psycopg.Connection, client: Any, auth: dict[str, str]) -> list[str]:
    """Every output derived from the events, as lines with the ids named: the lanes, the storylines, the
    facts, the tasks, the log, the cards, the read model, the diff and the API (without its `basis`)."""
    names = _names(db)
    lines: list[str] = []
    queries = {
        "lane": "SELECT i.source_ref, e.kind, e.tier, e.reason, e.flags, e.status, e.grade, e.actor, e.debtor, "  # noqa: E501
        "e.occurred_at, e.quote, e.confidence FROM item_event e JOIN source_item i ON i.id = e.item_id",
        "storyline": "SELECT kind, label, state, next_actor, updated_at FROM storyline",
        "member": "SELECT storyline_id, event_id, kind, shown, undone_at, occurred_at FROM storyline_event",
        "fact": "SELECT subject_kind, subject_id, predicate, value, provenance, confidence, valid_from, valid_to, "  # noqa: E501
        "quote, source_ref FROM assertion",
        "task": "SELECT title, status, state, intent, due_at FROM tasks",
        "task_evidence": "SELECT task_id, message_id, event_id, transition, quote FROM task_evidence",
        "log": "SELECT storyline_id, kind, reason, decided_by, before, after, evidence FROM storyline_change",
        "edge": "SELECT grade, state, src_kind, src_id, dst_kind, dst_id, relation, reason FROM life_edge",
    }  # fmt: skip
    for name, query in queries.items():
        for row in rows(db, query):
            lines.append(_normal(f"{name} {json.dumps(row, default=str, sort_keys=True)}", names))

    async def go(conn: Any) -> None:
        cards = await storyline_views.build_cards(conn, LATER, ROME, cap=100)
        lines.extend(_normal("card " + ln, names) for ln in cards.text.splitlines())
        for (sid,) in await (await conn.execute("SELECT id::text FROM storyline")).fetchall():
            got = await storylines.read(conn, sid)
            assert got is not None
            lines.append(_normal(f"read {(got.playbook, got.replay, got.plan)!r}", names))
        since = datetime.now(UTC) - timedelta(hours=1)
        moves = await storyline_views.daily_diff(conn, since, ROME)
        lines.extend(
            _normal("diff " + ln, names) for ln in map(lambda m: card_rules.diff_line(m, False), moves)
        )

    with_conn(db, go)

    def api(doc: Any) -> Any:
        if isinstance(doc, dict):
            return {
                k: api(v) for k, v in doc.items() if k not in ("basis", "purge_at")
            }  # purge_at: the real clock
        if isinstance(doc, list):
            return [api(v) for v in doc]
        return doc

    for sid in names:
        if names[sid].startswith("storyline:"):
            got = client.get(f"/v1/storylines/{sid}", headers=auth)
            assert got.status_code == 200, got.text
            lines.append(_normal("api " + json.dumps(api(got.json()), sort_keys=True), names))
    listed = client.get("/v1/storylines?state=all&limit=100", headers=auth).json()
    lines.extend(
        _normal("api-list " + json.dumps(api(c), sort_keys=True), names) for c in listed["storylines"]
    )
    return sorted(lines)


def _forget(db: psycopg.Connection) -> None:
    db.execute(
        "TRUNCATE storyline, entity, orgs, assertion, life_edge, tasks, task_evidence, source_item, "
        "email_messages, email_threads, forse_item, owner_identity CASCADE"
    )


def test_nothing_that_decides_or_derives_reads_the_models_reading(  # type: ignore[no-untyped-def]
    db, secrets_key, client, auth, monkeypatch
) -> None:
    """The world twice, once with the fake's `basis` empty and once with a sentence in every event: all that
    is derived (lanes, storylines, facts, tasks, log, cards, read model, diff, API but for `basis`) is the
    same."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    plain = _everything_after_world(db, secrets_key, client, auth)
    assert rows(db, "SELECT count(*) FROM item_event WHERE basis IS NOT NULL") == [(0,)]
    _forget(db)

    original = EventsModel._answer

    def reading(self: EventsModel, messages: Any, info: Any) -> ModelResponse:
        out = original(self, messages, info)
        part = out.parts[0]
        assert isinstance(part, ToolCallPart)
        args: dict[str, Any] = json.loads(part.args) if isinstance(part.args, str) else dict(part.args or {})
        for e in args.get("events", []):
            e["basis"] = MARKER[:120]
        return ModelResponse(parts=[ToolCallPart(part.tool_name, json.dumps(args))])

    monkeypatch.setattr(EventsModel, "_answer", reading)
    marked = _everything_after_world(db, secrets_key, client, auth)
    stored = rows(db, "SELECT DISTINCT basis FROM item_event")
    assert stored == [(MARKER,)]  # it reached the table (and, below, the API's `basis`)
    assert [x for x in marked if x not in plain] == [x for x in plain if x not in marked] == []
    assert marked == plain
    assert any(MARKER in json.dumps(client.get(f"/v1/storylines/{sid}", headers=auth).json())
               for (sid,) in rows(db, "SELECT id::text FROM storyline"))  # fmt: skip


def _everything_after_world(
    db: psycopg.Connection, secrets_key: str, client: Any, auth: dict[str, str]
) -> list[str]:
    world(db, secrets_key)
    out = _everything(db, client, auth)
    assert len(out) > 80
    return out
