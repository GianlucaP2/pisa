"""What the app shows of perception (`pisa.perception.live.cards`, design 5 of perc-live): a question's card
and the day page's "maybe late" lines, on a real store. Strict (D14): pisa's own words, days and amounts
rendered by code, sources by label and a ref the app opens in its existing mail view; never outside text,
never a link. `Config.kinds` (D15) keeps `identity` and `overdue` from the user; GET reads write nothing;
every string of the approved table (5.6) is there, in both languages, as approved."""

import hashlib
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from pisa.catalog import load
from pisa.domain.errors import PisaError
from pisa.perception import calibrator as cal
from pisa.perception.live import cards, reply
from pisa.perception.store import contradiction, overdue, questions
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import world
from pisa.perception.store.gate import GateCatalog
from pisa.perception.store.gate import check as gate_check
from pisa.perception.store.migrate import migrate
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_contradiction import _STORE, edge, facet, node, says, text_obs
from tests.test_perception_party_address import (
    SHOP,
    TYPES,
    ZONE,
    bind,
    event,
    mail,
    opener,
    run,
    sent,
    the_user,
)
from tests.test_perception_questions import _claim, _edge

CONFIG = questions.load_config()
LABELS = questions.load_labels()
TABLE = cal.Table()
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
PARTS = {"types": TYPES, "config": CONFIG, "labels": LABELS, "zone": ZONE}


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_livecards"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def render(conn: psycopg.Connection, qid: UUID, lang: str = "en") -> dict[str, Any] | None:
    return cards.render(conn, qid, lang, **PARTS)


def by_kind(conn: psycopg.Connection, ids: list[UUID], kind: str) -> UUID:
    found = [
        i
        for i in ids
        if conn.execute("SELECT kind FROM perception.question WHERE id = %s", (i,)).fetchone() == (kind,)
    ]
    assert len(found) == 1, (kind, found)
    return found[0]


def release(conn: psycopg.Connection, now: datetime = NOW, config: questions.Config = CONFIG) -> list[UUID]:
    with conn.transaction():
        questions.refresh(conn, TYPES, TABLE, config)
        return list(questions.release(conn, now, config, ZONE, types=TYPES).released)


# -- the approved strings
# ---------------------------------------------------------------------------------------

# the sha-256, computed from the design's own table (not from the catalog), of every string of design 5.6
# (the matter labels, the questions, the day page and sources, the settings, the errors), as the catalog
# files hold them: a change to any word fails here, so it is approved again
# (0.1.16: the `applied` card's template and its `undo` reply, approved by the architect, are in the table)
# (0.1.19: the `collected` label and the past-days read's three refusals, approved by A1, are in the table)
APPROVED = "af5f5b9fd089774ce25853bc2618168c3918ec6a5816c47bc65e736e705628c7"


def table() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for kind, by in LABELS.matters.items():
        out[f"matter_label.{kind}"] = dict(by)
    for key, by in LABELS.texts.items():
        out[f"text.{key}"] = dict(by)
    for kind, by in CONFIG.templates.items():
        out[f"template.{kind}"] = dict(by)
    for slot, by in CONFIG.slot_names.items():
        out[f"slot.{slot}"] = dict(by)
    for note, by in CONFIG.notes.items():
        out[f"note.{note}"] = dict(by)
    for name, by in CONFIG.replies.items():
        out[f"reply.{name}"] = dict(by)
    return out


def test_every_string_of_the_approved_table_is_there_in_both_languages() -> None:
    found = table()
    assert all(set(v) >= {"en", "it"} for v in found.values())
    assert {k for k in found if k.startswith("matter_label.")} == {
        f"matter_label.{k}" for k in ("purchase", "sale", "refund", "appointment", "matter")
    }
    assert {
        "template.confirm_step",
        "template.confirm_matter",
        "template.contradiction",
        "template.lookalike",
    } <= set(found)
    assert {
        "text.maybe_late.title",
        "text.maybe_late.line",
        "text.questions.title",
        "text.source.open",
    } <= set(found)
    assert {"text.perception.title", "text.perception.off.erase", "text.erase.family.perception"} <= set(
        found
    )
    assert {
        "text.paused.budget_exceeded",
        "text.question_decided",
        "text.perception_blob_root_missing",
        "text.try_again",
    } <= set(found)
    # a question with no template is never shown (D15)
    assert "template.identity" not in found


def test_the_words_are_the_approved_ones_to_the_letter() -> None:
    digest = hashlib.sha256(json.dumps(table(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert digest == APPROVED


def test_no_user_visible_string_names_pisa_in_capitals() -> None:
    words = [w for by in table().values() for w in by.values() if isinstance(w, str)]
    assert words and not [
        w for w in words if re.search(r"\bPisa\b|\bPISA\b", w.replace("PISA_PERCEPTION_BLOBS", ""))
    ]


def test_the_italian_gender_of_this_matter_is_the_nouns() -> None:
    this = {k: v["it_this"] for k, v in LABELS.matters.items()}
    assert this == {
        "purchase": "questo acquisto", "sale": "questa vendita", "refund": "questo rimborso",
        "appointment": "questo appuntamento", "matter": "questa questione",
    }  # fmt: skip
    assert CONFIG.templates["confirm_matter"]["it"] == (
        "Hai parlato a pisa di {this_matter} (dal {date}). Vuoi che pisa ne tenga traccia?"
    )


def test_the_catalog_releases_four_kinds_the_applied_card_and_two_slots() -> None:
    # `applied` (contract 2.10) is no question: the replay makes it, and it is released outside the budget
    assert CONFIG.kinds == ("confirm_step", "confirm_matter", "contradiction", "lookalike", "applied")
    assert "identity" not in CONFIG.kinds and "overdue" not in CONFIG.kinds
    assert CONFIG.slots == ("when", "amount")


# -- a store with a question
# -----------------------------------------------------------------------------------

SENDER_TOKENS = ("Mallory", "Quuxington", "zanzibar-override", "LO-1001", "orders@", SHOP)


def shop_mail(when: str = "2026-11-12T08:00:00Z") -> dict[str, Any]:
    """The anchored shop's order mail, its lines carrying outside text: the order's number, a name."""
    return mail(
        "<a1@lumen-oak.example>",
        f"orders@{SHOP}",
        [
            "Your order LO-1001 is confirmed.",
            "Lumen",
            "Order LO-1001 was handed to Mallory Quuxington today.",
        ],
        when,
    )


def held_delivery(conn: psycopg.Connection, blobs: BlobStore) -> tuple[UUID, UUID]:
    """The anchored shop's mail confirms the order and states the delivery: held for the user's word."""
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    made = run(
        conn, blobs, shop_mail(),
        event(matter, "order_placed") + bind(matter, "seller", "s2") + _claim(matter, "delivered", "s3"),
        matter,
    )  # fmt: skip
    return matter, _edge(conn, made["n31"])


def test_a_confirm_step_card_is_pisas_words_a_code_rendered_day_and_a_source_by_label(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter, edge = held_delivery(conn, blobs)
    qid = by_kind(conn, release(conn), "confirm_step")
    en = render(conn, qid)
    assert en is not None
    assert en["kind"] == "confirm_step" and en["id"] == str(qid)
    assert en["text"] == "Purchase (since 12 Nov): is it really “Delivered”?"
    assert [(r["code"], r["label"]) for r in en["replies"]] == [
        ("yes", "Yes"), ("no", "No"), ("not_now", "Not now"), ("never", "Don't ask again"),
    ]  # fmt: skip
    assert en["choices"] is None  # only the shop's own mail says it was delivered: the card says so
    assert en["note"] == "Only the sender says this: pisa has seen nothing else that confirms it."
    assert en["matter"] == {"kind": "purchase", "since": "2026-11-12"}
    assert [(s["kind"], s["label"], s["on"], s["ref"]) for s in en["sources"]] == [
        ("verified_mail", "A mail of 12 Nov from a verified sender", "2026-11-12", None)
    ]
    assert en["released_at"] == "2026-11-20T12:00:00Z" and en["expires_at"] == "2026-11-22T12:00:00Z"
    it = render(conn, qid, "it")
    assert it is not None and it["text"] == "Acquisto (dal 12 nov): risulta davvero «Consegna avvenuta»?"
    assert it["sources"][0]["label"] == "Una mail del 12 nov da un mittente verificato"
    assert [r["label"] for r in it["replies"]] == ["Sì", "No", "Non ora", "Non chiedermelo più"]
    assert it["note"] == "Lo dice solo il mittente: pisa non ha visto nient'altro che lo confermi."
    assert matter and edge


def test_the_ref_opens_the_existing_mail_view_when_the_queue_knows_the_mail(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    held_delivery(conn, blobs)
    qid = by_kind(conn, release(conn), "confirm_step")
    shop = conn.execute(
        "SELECT id FROM perception.observation WHERE actor_ids @> %s",
        (Jsonb([{"scheme": "mailto", "value": f"orders@{SHOP}"}]),),
    ).fetchone()
    assert shop is not None
    conn.execute(
        "INSERT INTO perception.intake (sense, source_ref, sent_at, enqueued_at, state, observation_id) "
        "VALUES ('mail', 'gm-77', now(), now(), 'done', %s)",
        (shop[0],),
    )  # the loop's queue (design 1.2): the card reads only the mail's id and its observation
    card = render(conn, qid)
    assert card is not None and [s["ref"] for s in card["sources"]] == ["email:gm-77"]


def test_get_reads_write_nothing_and_release_nothing(conn: psycopg.Connection, blobs: BlobStore) -> None:
    held_delivery(conn, blobs)
    with conn.transaction():
        questions.refresh(conn, TYPES, TABLE, CONFIG)  # a candidate, never released
    before = conn.execute("SELECT id, state, released_at FROM perception.question ORDER BY id").fetchall()
    log = conn.execute("SELECT count(*) FROM perception.change_log").fetchone()
    first = cards.listing(conn, NOW, "en", **PARTS)
    assert first["questions"] == [] and first["budget"] == {"per_day": 3, "released_today": 0}
    assert first["day"] == "2026-11-20"
    assert cards.listing(conn, NOW, "en", **PARTS) == first
    assert (
        conn.execute("SELECT id, state, released_at FROM perception.question ORDER BY id").fetchall()
        == before
    )
    assert conn.execute("SELECT count(*) FROM perception.change_log").fetchone() == log
    (qid,) = release(conn)
    again = cards.listing(conn, NOW + timedelta(hours=1), "en", **PARTS)
    assert [c["id"] for c in again["questions"]] == [str(qid)] and again["budget"]["released_today"] == 1
    assert cards.listing(conn, NOW + timedelta(hours=1), "en", **PARTS) == again
    assert (
        cards.listing(conn, NOW + timedelta(days=3), "en", **PARTS)["questions"] == []
    )  # expired: not listed
    assert cards.listing(conn, NOW, "en", **PARTS) == cards.listing(conn, NOW, "en", **PARTS)


def test_a_question_the_config_does_not_release_has_no_card(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    held_delivery(conn, blobs)
    (qid,) = release(conn)
    only_contradictions = questions.Config(**{**CONFIG.__dict__, "kinds": ("contradiction",)})
    assert cards.render(conn, qid, "en", **{**PARTS, "config": only_contradictions}) is None


def test_identity_and_overdue_are_never_released(conn: psycopg.Connection) -> None:
    for n, kind in enumerate(("identity", "overdue", "confirm_step"), 1):
        conn.execute(
            "INSERT INTO perception.question (id, kind, about, options, value, cost) "
            "VALUES (%s, %s, %s, '[]', 5, 1)",
            (UUID(int=n), kind, Jsonb([{"kind": "edge", "id": str(UUID(int=900 + n)), "value": 5.0}])),
        )
    with conn.transaction():
        done = questions.release(conn, NOW, CONFIG, ZONE, types=TYPES)
    assert done.released == (UUID(int=3),)  # the only kind of the three the catalog releases
    everything = questions.Config(**{**CONFIG.__dict__, "kinds": questions.KINDS})
    with conn.transaction():
        more = questions.release(conn, NOW, everything, ZONE, types=TYPES)
    assert set(more.released) == {UUID(int=1), UUID(int=2)}  # a config that lists them still asks


def test_no_card_or_line_carries_any_token_of_the_mail(conn: psycopg.Connection, blobs: BlobStore) -> None:
    held_delivery(conn, blobs)
    release(conn)
    seen = [cards.listing(conn, NOW, lang, **PARTS) for lang in ("en", "it")]
    seen += [
        cards.maybe_late(conn, NOW, lang, labels=LABELS, types=TYPES, zone=ZONE) for lang in ("en", "it")
    ]
    text = json.dumps(seen, ensure_ascii=False)
    assert "Mallory" not in text and "Quuxington" not in text and "LO-1001" not in text
    assert "orders@" not in text and SHOP not in text and "Lumen" not in text and "http" not in text
    assert "<" not in text and "mailto" not in text


# -- contradictions: a date or an amount, shown by code (D15)
# --------------------------------------------------


def contradiction_store(conn: psycopg.Connection, blobs: BlobStore, name: str, a: str, b: str) -> UUID:
    """An event of a purchase whose `name` two sources state differently; the matter (a contradiction needs
    one to be asked about)."""
    _STORE.update(conn=conn, blobs=blobs)
    shop = text_obs("<m1@shop.example>", "The order was placed.")
    user = text_obs("<c1@chat.example>", "It was placed another way.", author="owner", sense="chat")
    matter = node(conn, "matter.purchase", says(conn, shop), cls="matter")
    ev = node(conn, "event.order_placed", says(conn, shop), (name, "attribute", a), cls="event")
    facet(conn, ev, name, b, says(conn, user))
    edge(conn, ev, matter, "part_of", says(conn, shop))
    with conn.transaction():
        found = contradiction.detect(conn, (ev, matter), types=TYPES)
    assert [c.slot for c in found.found] == [name]
    return matter


@pytest.mark.parametrize(
    ("lang", "text", "choices"),
    [
        ("en", "two sources disagree on the amount. Which is right?", ["89.00 EUR", "98.50 EUR"]),
        ("it", "due fonti non concordano su l'importo. Qual è giusto?", ["89,00 EUR", "98,50 EUR"]),
    ],
)
def test_a_contradiction_on_an_amount_shows_both_sides_by_code(
    conn: psycopg.Connection, blobs: BlobStore, lang: str, text: str, choices: list[str]
) -> None:
    contradiction_store(conn, blobs, "amount", "€ 89,00", "98.50 eur")
    ((qid,),) = [(q,) for q in release(conn)]
    card = render(conn, qid, lang)
    assert card is not None and card["kind"] == "contradiction"
    assert card["text"].endswith(text) and card["text"].startswith(("Purchase (since ", "Acquisto (dal "))
    sides = [c["label"] for c in card["choices"]]
    assert sorted(sides) == sorted(choices) and [c["code"] for c in card["choices"]] == ["a", "b"]
    assert [(r["code"], r["label"]) for r in card["replies"]][1] == (
        "no",
        "Neither" if lang == "en" else "Nessuna delle due",
    )


def test_a_contradiction_on_a_date_shows_the_two_times_in_the_users_zone(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    contradiction_store(conn, blobs, "when", "2026-12-17T09:30:00Z", "2026-12-18T09:30:00Z")
    ((qid,),) = [(q,) for q in release(conn)]
    en, it = render(conn, qid, "en"), render(conn, qid, "it")
    assert en is not None and it is not None
    assert {c["label"] for c in en["choices"]} == {"Thu 17 Dec, 10:30", "Fri 18 Dec, 10:30"}
    assert {c["label"] for c in it["choices"]} == {"gio 17 dic, 10:30", "ven 18 dic, 10:30"}
    assert "disagree on the date" in en["text"] and "non concordano su la data" in it["text"]


@pytest.mark.parametrize(
    ("name", "a", "b"),
    [
        ("when", "next friday", "2026-12-18T09:30:00Z"),  # words are outside text: never shown
        ("when", "2026-12-17T09:30:00Z/2026-12-24T09:30:00Z", "2026-12-30T09:30:00Z"),  # a week: not asked
        ("amount", "1.234", "98.50"),  # could be read two ways
        ("amount", "about 90 euros", "98.50"),
    ],
)
def test_a_contradiction_code_cannot_show_is_never_asked(
    conn: psycopg.Connection, blobs: BlobStore, name: str, a: str, b: str
) -> None:
    contradiction_store(conn, blobs, name, a, b)
    assert release(conn) == []
    assert conn.execute(
        "SELECT count(*) FROM perception.question WHERE kind = 'contradiction'"
    ).fetchone() == (1,)


def test_a_contradiction_about_a_colour_or_a_name_is_never_asked(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    _STORE.update(conn=conn, blobs=blobs)
    shop = text_obs("<m1@shop.example>", "The lamp is brass.")
    user = text_obs("<c1@chat.example>", "The lamp is black.", author="owner", sense="chat")
    matter = node(conn, "matter.purchase", says(conn, shop), cls="matter")
    lamp = node(conn, "product", says(conn, shop), ("colour", "attribute", "brass"))
    other = node(conn, "product", says(conn, user), ("colour", "attribute", "black"))
    for n in (lamp, other):
        edge(conn, matter, n, "role", says(conn, shop), "item")
    with conn.transaction():
        assert contradiction.detect(conn, (matter,), types=TYPES).found
    assert release(conn) == []


# -- maybe late (design 5.2)
# -----------------------------------------------------------------------------------


def late(conn: psycopg.Connection, now: datetime, lang: str = "en") -> dict[str, Any]:
    return cards.maybe_late(conn, now, lang, labels=LABELS, types=TYPES, zone=ZONE)


def check(conn: psycopg.Connection, now: datetime) -> overdue.Checked:
    with conn.transaction():
        return overdue.check(conn, now, TYPES, ZONE)


def anchored_order(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """The user wrote to the shop about the order; the shop's mail confirms it: the opening step is the user's
    own and an anchored party's."""
    the_user(conn, blobs)
    matter = run(conn, blobs, sent(), opener())["n1"]
    run(conn, blobs, shop_mail(), event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    return matter


def test_an_anchored_matters_missed_step_is_a_quiet_line_with_its_source(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    anchored_order(conn, blobs)
    assert check(conn, NOW).raised
    en, it = late(conn, NOW), late(conn, NOW, "it")
    (line,) = en["items"]
    assert en["day"] == "2026-11-20"
    assert (
        line["text"] == "Purchase (since 12 Nov): “Shipment” was expected by 17 Nov. pisa hasn't seen it yet."
    )
    assert (line["matter"], line["event"], line["due_on"]) == (
        {"kind": "purchase", "since": "2026-11-12"}, "shipped", "2026-11-17",
    )  # fmt: skip
    assert (
        line["id"]
        and {s["kind"] for s in line["sources"]} <= {"verified_mail", "own_mail"}
        and line["sources"]
    )
    assert it["items"][0]["text"] == (
        "Acquisto (dal 12 nov): era previsto «Spedizione partita» entro il 17 nov. "
        "pisa non l'ha ancora visto."
    )
    assert late(conn, NOW) == en  # a pure read, twice the same
    assert conn.execute("SELECT count(*) FROM perception.question WHERE state = 'released'").fetchone() == (
        0,
    )


def test_an_unanchored_mail_alone_never_puts_a_line_on_the_day_page(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    from tests.test_perception_expectations import ordered

    miss = datetime(2026, 11, 18, 8, tzinfo=UTC)  # the purchase awaits its shipment to 17 Nov, a day's grace

    ordered(conn, blobs)  # the shop's mail opens the purchase: no mail of the user's, no anchor
    assert check(conn, miss).raised
    assert overdue.surprises(conn) and late(conn, miss)["items"] == []


def test_a_line_leaves_when_withdrawn_after_three_days_and_is_never_more_than_three(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = anchored_order(conn, blobs)
    check(conn, NOW)
    assert len(late(conn, NOW)["items"]) == 1
    assert late(conn, NOW + timedelta(days=3, minutes=1))["items"] == []  # detected 3 days ago: gone
    conn.execute(
        "UPDATE perception.surprise SET state = 'withdrawn', withdrawn_at = %s WHERE kind = 'overdue'", (NOW,)
    )
    assert late(conn, NOW)["items"] == []  # its step arrived
    conn.execute("UPDATE perception.surprise SET state = 'open', withdrawn_at = NULL WHERE kind = 'overdue'")
    conn.execute("UPDATE perception.matter_head SET status = 'closed' WHERE matter_id = %s", (matter,))
    assert late(conn, NOW)["items"] == []  # its matter ended
    conn.execute("UPDATE perception.matter_head SET status = 'open' WHERE matter_id = %s", (matter,))
    # more than three alarms: the three latest due, newest first
    row = conn.execute("SELECT * FROM perception.surprise WHERE kind = 'overdue'").fetchone()
    assert row is not None
    cols = [d.name for d in conn.execute("SELECT * FROM perception.surprise LIMIT 0").description or []]
    base = dict(zip(cols, row, strict=True))
    for n in range(1, 5):
        copy = {
            **base,
            "id": uuid4(),
            "due_at": base["due_at"] + timedelta(hours=n),
            "idem": uuid4().bytes * 2,
        }
        conn.execute(
            sql.SQL("INSERT INTO perception.surprise ({}) VALUES ({})").format(
                sql.SQL(", ").join(map(sql.Identifier, copy)),
                sql.SQL(", ").join(sql.Placeholder() * len(copy)),
            ),
            [Jsonb(v) if isinstance(v, dict | list) else v for v in copy.values()],
        )
    items = late(conn, NOW)["items"]
    assert len(items) == 3 and [i["due_on"] for i in items] == sorted(
        (i["due_on"] for i in items), reverse=True
    )


def test_no_line_is_a_question_a_push_or_a_task(conn: psycopg.Connection, blobs: BlobStore) -> None:
    anchored_order(conn, blobs)
    check(conn, NOW)
    release(conn)
    assert conn.execute("SELECT count(*) FROM perception.question WHERE kind = 'overdue'").fetchone() == (
        0,
    ) or (
        conn.execute(
            "SELECT count(*) FROM perception.question WHERE kind = 'overdue' AND state = 'released'"
        ).fetchone()
        == (0,)
    )  # a candidate may exist; the catalog never releases one (D15)
    assert late(conn, NOW)["items"] and not [
        c for c in cards.listing(conn, NOW, "en", **PARTS)["questions"] if c["kind"] == "overdue"
    ]


# -- answering and taking an answer back (design 5.3)
# ----------------------------------------------------------

CATALOG = load()
GATE = GateCatalog(CATALOG)
LOCK = 7_999_105


class Recorder:
    """The loop's `after_answer`, as the façade passes it."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, conn: psycopg.Connection) -> None:
        self.calls += 1


def kit(blobs: BlobStore) -> reply.Kit:
    return reply.Kit(CATALOG, lambda o: gate_check(o, GATE), blobs, TYPES, "strict", CONFIG, LABELS)


def say(conn: psycopg.Connection, blobs: BlobStore, qid: UUID, said: str, *, answer_id: str = "tap-1",
        choice: str | None = None, now: datetime = NOW,
        after: Recorder | None = None) -> dict[str, Any]:  # fmt: skip
    return reply.answer(
        conn, kit(blobs), question=qid, reply=said, choice=choice, answer_id=answer_id, device="iphone-1",
        op_id=f"op-{answer_id}", now=now, lock=LOCK, after=after or Recorder(),
    )  # fmt: skip


def observations(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM perception.observation WHERE sense = 'answer'").fetchone()
    return int(row[0]) if row else -1


def asked(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    held_delivery(conn, blobs)
    return by_kind(conn, release(conn), "confirm_step")


def code(refused: pytest.ExceptionInfo[PisaError]) -> tuple[str, int]:
    return refused.value.code, refused.value.http_status


@pytest.mark.parametrize(
    ("said", "state"),
    [("yes", "answered"), ("no", "answered"), ("not_now", "snoozed"), ("never", "dismissed")],
)
def test_an_answer_is_signed_noted_and_says_until_when_it_can_be_undone(
    conn: psycopg.Connection, blobs: BlobStore, said: str, state: str
) -> None:
    qid = asked(conn, blobs)
    after = Recorder()
    done = say(conn, blobs, qid, said, after=after)
    assert done == {"question": str(qid), "state": state, "undo_until": "2026-11-21T12:00:00Z"}
    assert (
        observations(conn) == 1 and after.calls == 1
    )  # the loop's refresh and know ran, in the same transaction
    row = conn.execute(
        "SELECT trust, proof, proof_ref FROM perception.observation WHERE sense = 'answer'"
    ).fetchone()
    assert row == ("owner_proven", "device_signature", "op-tap-1")


@pytest.mark.parametrize("said", ["yes", "no", "not_now", "never"])
def test_the_same_answer_again_is_the_first_result_and_applies_nothing_twice(
    conn: psycopg.Connection, blobs: BlobStore, said: str
) -> None:
    qid = asked(conn, blobs)
    after = Recorder()
    first = say(conn, blobs, qid, said, after=after)
    held = world(conn)
    supports = conn.execute("SELECT count(*) FROM perception.support WHERE kind = 'owner'").fetchone()
    again = say(conn, blobs, qid, said, now=NOW + timedelta(minutes=5), after=after)
    assert again == first and after.calls == 1  # the same answer, the same undo time
    assert observations(conn) == 1 and world(conn) == held
    assert conn.execute("SELECT count(*) FROM perception.support WHERE kind = 'owner'").fetchone() == supports


def test_another_answer_on_an_answered_question_is_409_and_an_expired_one_is_410(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    qid = asked(conn, blobs)
    say(conn, blobs, qid, "no")
    with pytest.raises(PisaError) as decided:
        say(conn, blobs, qid, "yes", answer_id="tap-2")
    assert code(decided) == ("question_decided", 409)
    assert (decided.value.message, decided.value.action) == (
        "This question was answered already.",
        "Refresh the list",
    )
    other = UUID(int=12)
    conn.execute(
        "INSERT INTO perception.question "
        "(id, kind, about, options, value, cost, state, released_at, expires_at) "
        "VALUES (%s, 'confirm_matter', '[]', '[]', 1, 1, 'released', %s, %s)",
        (other, NOW, NOW + timedelta(days=2)),
    )
    with pytest.raises(PisaError) as reused:  # an answer id already used, for another question
        say(conn, blobs, other, "no", answer_id="tap-1", now=NOW + timedelta(minutes=1))
    assert code(reused) == ("question_decided", 409) and observations(conn) == 1
    with pytest.raises(PisaError) as expired:
        say(conn, blobs, other, "yes", answer_id="tap-9", now=NOW + timedelta(days=2, seconds=1))
    assert code(expired) == ("question_expired", 410)
    assert (expired.value.message, expired.value.action) == ("This question has expired.", "Refresh the list")


def test_an_unknown_or_unreleased_question_is_404_and_a_choice_is_a_contradictions_yes_only(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    qid = asked(conn, blobs)
    with pytest.raises(PisaError) as unknown:
        say(conn, blobs, UUID(int=404), "yes")
    assert code(unknown) == ("not_found", 404)
    with pytest.raises(PisaError) as stray:
        say(conn, blobs, qid, "yes", choice="a")  # a choice where none belongs
    assert code(stray) == ("validation_failed", 400)
    assert observations(conn) == 0
    contradiction_store(conn, blobs, "amount", "89.00", "98.50")
    c = by_kind(conn, release(conn, NOW + timedelta(days=1)), "contradiction")
    with pytest.raises(PisaError) as missing:
        say(conn, blobs, c, "yes", now=NOW + timedelta(days=1))  # a yes needs its choice
    assert code(missing) == ("validation_failed", 400)
    done = say(conn, blobs, c, "yes", choice="a", now=NOW + timedelta(days=1), answer_id="tap-5")
    assert done["state"] == "answered"
    assert say(conn, blobs, c, "yes", choice="a", now=NOW + timedelta(days=1), answer_id="tap-5") == done


def test_the_lock_is_waited_for_five_seconds_then_nothing_is_done(
    conn: psycopg.Connection, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert reply.LOCK_WAIT_MS == 5_000
    qid = asked(conn, blobs)
    monkeypatch.setattr(reply, "LOCK_WAIT_MS", 200)
    with psycopg.connect(make_conninfo(conn.info.dsn, password=conn.info.password), autocommit=True) as other:
        with other.transaction():
            other.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            before = world(conn)
            with pytest.raises(reply.Busy):
                say(conn, blobs, qid, "yes")
            with pytest.raises(reply.Busy):
                reply.undo(conn, kit(blobs), question=qid, now=NOW, lock=LOCK, after=Recorder())
            assert observations(conn) == 0 and world(conn) == before
    assert say(conn, blobs, qid, "yes")["state"] == "answered"  # the lock is free again


def test_undo_puts_the_world_back_and_the_question_is_released_again(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    held_delivery(conn, blobs)
    before = world(conn)
    qid = by_kind(conn, release(conn), "confirm_step")
    released_at, expires_at = conn.execute(
        "SELECT released_at, expires_at FROM perception.question WHERE id = %s", (qid,)
    ).fetchone() or (None, None)
    for said in ("yes", "no", "not_now", "never"):
        say(conn, blobs, qid, said, answer_id=f"tap-{said}")
        after = Recorder()
        out = reply.undo(conn, kit(blobs), question=qid, now=NOW + timedelta(hours=1), lock=LOCK, after=after)
        assert out == {"question": str(qid), "state": "released"} and after.calls == 1
        assert conn.execute(
            "SELECT state, reply, released_at, expires_at, answer_observation FROM perception.question "
            "WHERE id = %s",
            (qid,),
        ).fetchone() == ("released", None, released_at, expires_at, None)
        assert observations(conn) == 0 and world(conn) == before
        say(
            conn, blobs, qid, "no", answer_id=f"again-{said}", now=NOW + timedelta(hours=2)
        )  # asked and answered again
        reply.undo(conn, kit(blobs), question=qid, now=NOW + timedelta(hours=3), lock=LOCK, after=Recorder())


def test_undo_is_for_24_hours_and_for_an_answer(conn: psycopg.Connection, blobs: BlobStore) -> None:
    qid = asked(conn, blobs)
    with pytest.raises(PisaError) as nothing:
        reply.undo(conn, kit(blobs), question=qid, now=NOW, lock=LOCK, after=Recorder())
    assert code(nothing) == ("undo_expired", 409)
    say(conn, blobs, qid, "yes")
    with pytest.raises(PisaError) as late_:
        reply.undo(
            conn,
            kit(blobs),
            question=qid,
            now=NOW + timedelta(hours=24, seconds=1),
            lock=LOCK,
            after=Recorder(),
        )
    assert code(late_) == ("undo_expired", 409) and observations(conn) == 1
    with pytest.raises(PisaError) as gone:
        reply.undo(conn, kit(blobs), question=UUID(int=404), now=NOW, lock=LOCK, after=Recorder())
    assert code(gone) == ("not_found", 404)


def test_only_the_slots_the_catalog_names_are_asked_about(conn: psycopg.Connection, blobs: BlobStore) -> None:
    contradiction_store(conn, blobs, "amount", "89.00", "98.50")
    dates_only = questions.Config(**{**CONFIG.__dict__, "slots": ("when",)})
    assert release(conn, config=dates_only) == []  # an amount code can show, but this config does not ask it
    assert by_kind(conn, release(conn), "contradiction")


def test_the_quiet_lines_reach_no_briefing_no_push_and_no_task() -> None:
    """The day page reads `maybe_late` when the app opens (`GET /v1/perception/maybe_late`); nothing else in
    the server reads it, so a line is never in `Briefing.text`, never spoken, never a notification or a
    task."""
    root = Path(__file__).resolve().parents[1] / "pisa"
    users = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*.py")
        if "perception.live.cards" in p.read_text(encoding="utf-8")
        or "live import cards" in p.read_text(encoding="utf-8")
    )
    # the loop's façade, which the routes call; and the open list (D-188), a pull the chat tool serves: it
    # reads `cards._clean_opening` for the same bar (a matter a clean opening stands under), never
    # `maybe_late`
    assert set(users) <= {"services/perception_live.py", "perception/live/open_list.py"}
