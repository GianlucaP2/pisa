"""Code's corroboration pass (`pisa.perception.store.copass`, spec 3.5) on a real store: each structure route
(`parent`, `thread`, `uid`, A1's ruling 2, a soft key a field map read from a structured record, and the event
agreement `same_event`, with what it never ties: two outside texts, two of the user's spans for another's
step, one item's two claims), what
confirms and what only corroborates, no support from an instruction, quoted or read span, one item with two
claims tied to nothing, idempotence, the nightly pass, the support dying with either end, and a property
test that the pass never raises a model-made edge without a structure fact."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, LiteralString, cast
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

import psycopg
import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st
from psycopg import sql

from pisa.catalog import load
from pisa.perception.store import copass, graph
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.graph import Op, Support, Target
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from pisa.perception.tools import fieldmap
from pisa.perception.tools import words as wordmod
from pisa.perception.tools.executor import execute
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, RFC6901, envelope, frag, seg, span
from tests.test_perception_party_address import anchors_the_shop

CATALOG = load()
TYPES = CATALOG.graph
MAPS = fieldmap.load(TYPES, CATALOG.senses)
RECORDS = copass.records_of(MAPS, TYPES.facets_of, TYPES.events)
TRACKING = "ZX-7731-204"


def passes(_obs: Any) -> Verdict:
    return Verdict(True, (), {}, ())


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_copass"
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


# -- synthetic observations ----------------------------------------------------------------------------------


def mail(
    subject: str,
    body: str,
    *,
    author: str = "counterpart",
    thread: str | None = None,
    parent: str | None = None,
    when: str = "2026-11-12T08:00:00Z",
    sense: str = "mail",
    source: str = "pisa:mail/acct-1",
    revision: str = "",
    proof: str = "none",
    sender: str | None = None,
) -> dict[str, Any]:
    """A message (or a chat turn) with one body sentence per line: segments s1, s2, ...; `sender` its `From`
    address (for the party anchors), else none."""
    ref: dict[str, Any] = {"revision": revision}
    if thread is not None:
        ref["thread"] = thread
    if parent is not None:
        ref["parent"] = parent
    lines = body.split("\n")
    return envelope(
        source,
        f"pisa.obs.{sense}.message",
        subject,
        when,
        {
            "sense": sense,
            "channel": "imap_owned" if sense == "mail" else "app_capture",
            "account_class": "personal",
            "ref": ref,
            "times": {"valid": {"start": when}, "captured": when, "clock": {"basis": "header"}},
            "actor": {
                "role": author,
                **(
                    {
                        "ids": [
                            {"scheme": "mailto", "value": sender},
                            {"scheme": "domain", "value": sender.rpartition("@")[2]},
                        ]
                    }
                    if sender
                    else {}
                ),
            },
            "trust": {"proof": proof},
            "parts": [{"id": "p1", "role": "body", "fidelity": "source", "lang": "en", "text": body}],
            "segments": [
                seg(i, "p1", "sentence", span(body, line), author, "new", True)
                for i, line in enumerate(lines, 1)
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "text_30d"},
            "adapter": {"name": "test.mail", "version": 1},
        },
    )


def courier(
    revision: str, status: str, when: str, *, tracking: str = TRACKING, supersedes: str | None = None
) -> dict[str, Any]:
    """A courier record's revision; `supersedes`: the observation id of the revision the source says it
    replaces (a courier feed that chains its revisions)."""
    record = {"tracking_number": tracking, "status": status, "status_time": when, "note": "Sorting hub"}
    return envelope(
        "pisa:mcp/courier-1",
        "pisa.obs.api.courier.tracking",
        tracking,
        when,
        {
            "sense": "api.courier",
            "channel": "api",
            "account_class": "personal",
            "ref": {"revision": revision, **({"supersedes": supersedes} if supersedes else {})},
            "times": {"valid": {"start": when}, "captured": when, "clock": {"basis": "source_api"}},
            "actor": {"role": "system"},
            "trust": {"proof": "source_auth"},
            "parts": [
                {
                    "id": "p1",
                    "role": "record",
                    "fidelity": "source",
                    "media_type": "application/json",
                    "json": record,
                }
            ],
            "segments": [
                seg(i, "p1", "field", frag(RFC6901, ptr), "system", "structured", True)
                for i, ptr in ((1, "/tracking_number"), (2, "/status"), (3, "/status_time"), (4, "/note"))
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "structured_matter"},
            "adapter": {"name": "test.courier", "version": 1},
        },
    )


def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
    return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}


def opens(segment: str = "s1", event: str = "order_placed") -> list[dict[str, Any]]:
    """A plan that opens a purchase with one event."""
    return [
        step(
            "n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": segment, "slot": "kind"}]
        ),
        step(
            "n2",
            "graph.create_node",
            type=f"event.{event}",
            evidence=[{"segment": segment}],
            attrs={"relation": "opens"},
        ),
        step(
            "n3",
            "graph.create_edge",
            **{"from": "$n2", "to": "$n1", "type": "part_of", "evidence": [{"segment": segment}]},
        ),
    ]


def joins(matter: UUID, *events: tuple[str, str]) -> list[dict[str, Any]]:
    """A plan that adds one event per (segment, kind) into `matter`."""
    plan: list[dict[str, Any]] = []
    for segment, kind in events:
        n = len(plan)
        plan += [
            step(
                f"n{n + 1}",
                "graph.create_node",
                type=f"event.{kind}",
                evidence=[{"segment": segment}],
                attrs={"relation": "advances"},
            ),
            step(
                f"n{n + 2}",
                "graph.create_edge",
                **{
                    "from": f"$n{n + 1}",
                    "to": str(matter),
                    "type": "part_of",
                    "evidence": [{"segment": segment}],
                },
            ),
        ]
    return plan


def run(
    conn: psycopg.Connection,
    blobs: BlobStore,
    obs: dict[str, Any],
    plan: list[dict[str, Any]],
    *,
    cards: list[Card] | None = None,
    actor: str = "model",
) -> dict[str, UUID]:
    ex = execute(
        conn,
        obs,
        plan,
        types=TYPES,
        gate=passes,
        blobs=blobs,
        owner_zone="Europe/Rome",
        cards=cards or [],
        actor=actor,
        field_maps=MAPS,
    )
    assert ex.ingest.status in ("inserted", "revised", "duplicate"), ex.ingest
    assert not ex.refusals, ex.refusals
    return dict(ex.made)


def edge_of(conn: psycopg.Connection, event: UUID) -> tuple[UUID, str]:
    row = conn.execute(
        "SELECT edge_id, grade FROM perception.edge WHERE from_id = %s AND type = 'part_of' "
        "AND upper_inf(sys)",
        (event,),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def routes(conn: psycopg.Connection, edge: UUID) -> list[tuple[str, str]]:
    return [
        (r[0], r[1])
        for r in conn.execute(
            "SELECT kind, route FROM perception.support WHERE target_kind = 'edge' AND target_id = %s "
            "AND route IS NOT NULL ORDER BY kind, route",
            (edge,),
        ).fetchall()
    ]


def count(conn: psycopg.Connection, query: str, *args: Any) -> int:
    row = conn.execute(query, args).fetchone()  # type: ignore[arg-type]
    return int(row[0]) if row else 0


def obs_id(obs: dict[str, Any]) -> bytes:
    return bytes.fromhex(obs["id"].removeprefix("sha256:"))


def first_segment(conn: psycopg.Connection, observation: bytes) -> bytes:
    row = conn.execute(
        "SELECT id FROM perception.segment WHERE observation_id = %s ORDER BY idx LIMIT 1", (observation,)
    ).fetchone()
    assert row is not None
    return bytes(row[0])


# -- the routes ----------------------------------------------------------------------------------------------


def inquiry() -> dict[str, Any]:
    return mail("<a1@mail.example>", "Your order is placed.")


def test_parent_a_reply_and_the_mail_it_answers_corroborate_each_other(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    a = run(conn, blobs, inquiry(), opens())
    matter = a["n1"]
    first, grade = edge_of(conn, a["n2"])
    assert grade == "hypothesis"  # alone, a model's edge
    reply = mail(
        "<b1@lumen-oak.example>",
        "Yes, your order is confirmed.",
        thread="<a1@mail.example>",
        parent="<a1@mail.example>",
        when="2026-11-12T09:00:00Z",
    )
    b = run(
        conn,
        blobs,
        reply,
        joins(matter, ("s1", "shipped")),
        cards=[Card(str(matter), "matter.purchase")],
    )
    second, grade = edge_of(conn, b["n1"])
    assert grade == "corroborated" and routes(conn, second) == [("structure", "parent")]
    assert edge_of(conn, a["n2"]) == (first, "corroborated") and routes(conn, first) == [
        ("structure", "parent")
    ]
    row = conn.execute(
        "SELECT observation_id, partner_observation, added_by FROM perception.support WHERE target_id = %s "
        "AND route = 'parent'",
        (second,),
    ).fetchone()
    assert row is not None and (bytes(row[0]), bytes(row[1]), row[2]) == (
        obs_id(reply),
        obs_id(inquiry()),
        "code",
    )
    # one journal row per support, by code
    journal = conn.execute(
        "SELECT actor, agent, op FROM perception.change_log WHERE op = 'add_support' ORDER BY seq"
    ).fetchall()
    assert journal == [("code", copass.AGENT_INGEST, "add_support")] * 2


def test_thread_a_reply_and_the_first_message_of_its_thread(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    a = run(conn, blobs, inquiry(), opens())
    matter = a["n1"]
    late = mail(
        "<c1@lumen-oak.example>",
        "Your order has shipped.",
        thread="<a1@mail.example>",
        parent="<x9@elsewhere.example>",
        when="2026-11-13T09:00:00Z",
    )
    c = run(conn, blobs, late, joins(matter, ("s1", "shipped")), cards=[Card(str(matter), "matter.purchase")])
    edge, grade = edge_of(conn, c["n1"])
    assert grade == "corroborated" and routes(conn, edge) == [("structure", "thread")]


def test_two_items_that_only_share_a_thread_id_tie_by_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    first = mail(
        "t-1", "I ordered a lamp.", author="owner", thread="conv-1", sense="chat", source="pisa:chat/i"
    )
    a = run(conn, blobs, first, opens(event="order_placed"))
    second = mail(
        "t-2",
        "It has shipped.",
        author="owner",
        thread="conv-1",
        sense="chat",
        source="pisa:chat/i",
        when="2026-11-13T09:00:00Z",
    )
    b = run(
        conn, blobs, second, joins(a["n1"], ("s1", "shipped")), cards=[Card(str(a["n1"]), "matter.purchase")]
    )
    assert edge_of(conn, b["n1"])[1] == "hypothesis" and routes(conn, edge_of(conn, b["n1"])[0]) == []


def fieldmap_run(
    conn: psycopg.Connection, blobs: BlobStore, obs: dict[str, Any], cards: list[fieldmap.Candidate]
) -> None:
    """The field map's plan for a record, run by code (no model call)."""
    fp = fieldmap.plan_for(obs, MAPS, TYPES, cards)
    assert fp.ok and not fp.skipped, fp.skipped
    run(conn, blobs, obs, [dict(x) for x in fp.plan], cards=[c.card for c in cards], actor="code")


def candidates(conn: psycopg.Connection) -> list[fieldmap.Candidate]:
    """Every node as a field map's candidate (as the simulator's harness builds them)."""
    out = []
    for node, type_ in conn.execute(
        "SELECT id, type FROM perception.node ORDER BY created_at, id"
    ).fetchall():
        facets = tuple(
            conn.execute(
                "SELECT name, value_shown FROM perception.facet WHERE node_id = %s AND upper_inf(sys) "
                "AND strength IN ('key', 'soft') ORDER BY name",
                (node,),
            ).fetchall()
        )
        roles = tuple(
            (label, str(to))
            for label, to in conn.execute(
                "SELECT label, to_id FROM perception.edge WHERE from_id = %s AND type = 'role' "
                "AND status = 'live' AND upper_inf(sys) ORDER BY label",
                (node,),
            ).fetchall()
        )
        seen = frozenset(
            conn.execute(
                "SELECT DISTINCT o.source, o.subject FROM perception.support s JOIN perception.observation o "
                "ON o.id = s.observation_id WHERE s.target_kind = 'node' AND s.target_id = %s",
                (node,),
            ).fetchall()
        )
        out.append(fieldmap.Candidate(Card(str(node), type_, facets=facets, roles=roles), seen))
    return out


def courier_events(conn: psycopg.Connection) -> list[UUID]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT n.id FROM perception.node n JOIN perception.support s ON s.target_kind = 'node' "
            "AND s.target_id = n.id JOIN perception.observation o ON o.id = s.observation_id "
            "WHERE n.class = 'event' AND o.sense = 'api.courier' ORDER BY o.t_captured"
        ).fetchall()
    ]


def test_uid_two_revisions_of_one_record_only_when_the_source_chains_them(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Two revisions of one record tie by `uid` only when the later names the earlier as the revision it
    supersedes. A courier's statuses, each its own revision of the tracking number with no chain, are one
    source saying it again: they tie the record to itself, never to the matter (gold grades
    them hypotheses: m1-lures)."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), [])
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z"), candidates(conn))
    for made in courier_events(conn):
        edge, grade = edge_of(conn, made)
        assert grade == "hypothesis" and routes(conn, edge) == []


def test_uid_two_chained_revisions_of_one_record(conn: psycopg.Connection, blobs: BlobStore) -> None:
    first = courier("1", "in_transit", "2026-11-14T10:00:00Z")
    fieldmap_run(conn, blobs, first, [])
    chained = courier("2", "delivered", "2026-11-15T10:00:00Z", supersedes=first["id"])
    fieldmap_run(conn, blobs, chained, candidates(conn))
    for made in courier_events(conn):
        edge, grade = edge_of(conn, made)
        assert grade == "corroborated" and routes(conn, edge) == [("structure", "uid")]


def test_uid_two_revisions_of_one_calendar_event(conn: psycopg.Connection, blobs: BlobStore) -> None:
    from tests.perception_examples import fresh

    fieldmap_run(conn, blobs, fresh("c_calendar_event"), [])
    fieldmap_run(conn, blobs, fresh("c_calendar_update"), candidates(conn))
    edges = conn.execute(
        "SELECT edge_id, grade FROM perception.edge WHERE type = 'part_of' AND upper_inf(sys) "
        "ORDER BY edge_id"
    ).fetchall()
    assert len(edges) == 2 and {g for _, g in edges} == {"corroborated"}
    assert all(routes(conn, e) == [("structure", "uid")] for e, _ in edges)


SHOP = "orders@lumen-oak.example"


def label_mail(tracking: str = TRACKING) -> dict[str, Any]:
    """The shop's mail stating the parcel's tracking number (from the shop's own address)."""
    return mail(
        "<l1@lumen-oak.example>",
        f"Your parcel {tracking} has left our store.",
        when="2026-11-13T08:00:00Z",
        sender=SHOP,
    )


def words_of(text: str, segment: str, needle: str) -> dict[str, Any]:
    """A key pointer at `needle`'s words (word ids are sentence.word, 1-based)."""
    at = text.index(needle)
    found = [
        (n, w)
        for n, sentence in enumerate(wordmod.split(text), 1)
        for w, (a, b) in enumerate(sentence, 1)
        if at <= a and b <= at + len(needle)
    ]
    (fs, fw), (ls, lw) = found[0], found[-1]
    return {"segment": segment, "from": f"{segment}.{fs}.{fw}", "to": f"{segment}.{ls}.{lw}", "slot": "key"}


def label_plan(obs: dict[str, Any]) -> list[dict[str, Any]]:
    key = words_of(obs["data"]["parts"][0]["text"], "s1", TRACKING)
    return [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s1", "slot": "kind"}]),
        step(
            "n2",
            "graph.create_node",
            type="parcel",
            evidence=[{"segment": "s1"}],
            facets=[{"name": "tracking_number", "value": key}],
        ),
        step(
            "n3",
            "graph.create_edge",
            **{
                "from": "$n1",
                "to": "$n2",
                "type": "role",
                "label": "parcel",
                "evidence": [{"segment": "s1"}],
            },
        ),
        step(
            "n4",
            "graph.create_node",
            type="event.shipped",
            evidence=[{"segment": "s1"}],
            attrs={"relation": "opens"},
        ),
        step(
            "n5",
            "graph.create_edge",
            **{"from": "$n4", "to": "$n1", "type": "part_of", "evidence": [{"segment": "s1"}]},
        ),
    ]


def test_soft_key_a_courier_record_confirms_its_own_edge_and_corroborates_the_mails(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The shop's mail states the tracking number, and the shop is the matter's anchored party (the user's
    own mail to it, which states no key): the courier record's own edge is confirmed by the key, and the
    mail's corroborated."""
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    anchors_the_shop(conn, blobs, made["n1"])
    strength = conn.execute(
        "SELECT strength FROM perception.facet WHERE name = 'tracking_number' AND upper_inf(sys)"
    ).fetchone()
    assert strength == ("soft",)  # no validator for a tracking number: a soft key
    assert edge_of(conn, made["n4"])[1] == "hypothesis"
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), candidates(conn))
    (record_event,) = courier_events(conn)
    record_edge, grade = edge_of(conn, record_event)
    assert conn.execute(
        "SELECT to_id FROM perception.edge WHERE edge_id = %s", (record_edge,)
    ).fetchone() == (made["n1"],)
    # the record's own edge: its issuer (the feed's courier, bound as the carrier) is the matter's party
    assert grade == "confirmed" and routes(conn, record_edge) == [
        ("key_match", "soft_key"),
        ("structure", "soft_key"),
    ]
    # the mail's edge: the same key in an independent structured record corroborates, never confirms
    mail_edge, grade = edge_of(conn, made["n4"])
    assert grade == "corroborated" and routes(conn, mail_edge) == [("structure", "soft_key")]


def test_a_key_no_anchored_author_stated_never_raises_a_grade_and_is_a_key_claim(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's W9 ruling (b), W8-4's principle: keys count only from anchored senders or the user. The shop's
    mail here has no sender that could anchor, so the tracking number it states ties nothing by key: the
    courier record's edge and the mail's own stay where their evidence puts them (their key facts kept, held,
    counted for no grade), and each is named by a key claim. (`test_replay`'s key-claim tests: a claim
    whatever the state does with the step, applied or held.)"""
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), candidates(conn))
    (record_event,) = courier_events(conn)
    record_edge, record_grade = edge_of(conn, record_event)
    mail_edge, mail_grade = edge_of(conn, made["n4"])
    assert (record_grade, mail_grade) == ("hypothesis", "hypothesis")
    held = conn.execute(
        "SELECT DISTINCT target_id FROM perception.support WHERE route = 'soft_key' AND state = 'held'"
    ).fetchall()
    assert {r[0] for r in held} == {record_edge, mail_edge}
    claims = conn.execute(
        "SELECT node_b FROM perception.surprise WHERE kind = 'key_claim' AND state = 'open'"
    ).fetchall()
    assert {r[0] for r in claims} == {record_event, made["n4"]}


def test_the_user_s_own_statement_of_the_key_still_confirms_the_record(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The same key stated by the user (`owner_proven`) instead: the record's own edge is confirmed by the
    key, as before the ruling, and nothing is held or claimed."""
    turn = user_turn(f"My parcel {TRACKING} has left the store.")
    made = run(conn, blobs, turn, label_plan(turn))
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), candidates(conn))
    (record_event,) = courier_events(conn)
    record_edge, grade = edge_of(conn, record_event)
    assert grade == "confirmed" and routes(conn, record_edge) == [
        ("key_match", "soft_key"),
        ("structure", "soft_key"),
    ]
    assert edge_of(conn, made["n4"])[1] == "corroborated"
    assert count(conn, "SELECT count(*) FROM perception.support WHERE state = 'held'") == 0
    assert count(conn, "SELECT count(*) FROM perception.surprise WHERE kind = 'key_claim'") == 0


def test_a_key_never_lifts_an_edge_into_a_matter_whose_members_collide(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's collision rule (the auditor's m1-faults-mixed case: purchases that share an order number and a
    tracking number become one matter): once the matter's members state conflicting values for one slot (one
    parcel delivered on two days that do not meet), every code key fact of its edges is held (`state =
    'held'`): kept, counted for no grade. No edge stays confirmed, each is a key claim, and the state does
    not move on a held key. Without the collision, the record confirms as before (the shop that states the
    key is the matter's anchored party)."""
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    anchors_the_shop(conn, blobs, made["n1"])
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), candidates(conn))
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z"), candidates(conn))
    assert {edge_of(conn, e)[1] for e in courier_events(conn)} == {"confirmed"}
    assert count(conn, "SELECT count(*) FROM perception.support WHERE state = 'held'") == 0
    # the same parcel "delivered" again five days later: two deliveries that do not meet
    fieldmap_run(conn, blobs, courier("3", "delivered", "2026-11-20T10:00:00Z"), candidates(conn))
    edges = [edge_of(conn, e) for e in courier_events(conn)]
    assert len(edges) == 3 and all(g != "confirmed" for _, g in edges)
    assert edge_of(conn, made["n4"])[1] != "confirmed"
    assert count(conn, "SELECT count(*) FROM perception.support WHERE state = 'held'") > 0
    other = (
        "SELECT count(*) FROM perception.support WHERE state = 'held' AND route IS DISTINCT FROM 'soft_key'"
    )
    assert count(conn, other) == 0
    claims = conn.execute(
        "SELECT slot FROM perception.surprise u WHERE u.kind = 'key_claim' AND u.state = 'open'"
    ).fetchall()
    assert len(claims) >= 3
    # a later pass holds nothing twice and adds no support
    before = count(conn, "SELECT count(*) FROM perception.support")
    with conn.transaction():
        copass.corroborate(conn, [made["n1"]], corroboration="strict", records=RECORDS, types=TYPES)
    assert count(conn, "SELECT count(*) FROM perception.support") == before


def test_soft_key_without_the_issuer_bound_corroborates_only(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The anchored shop's key, and a record whose issuer is not bound as the matter's carrier: the record's
    edge is corroborated, never confirmed."""
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    anchors_the_shop(conn, blobs, made["n1"])
    fp = fieldmap.plan_for(courier("1", "in_transit", "2026-11-14T10:00:00Z"), MAPS, TYPES, candidates(conn))
    plan = [
        dict(x)
        for x in fp.plan
        if not (x["tool"] == "graph.create_edge" and x["arguments"].get("label") == "carrier")
    ]
    run(
        conn,
        blobs,
        courier("1", "in_transit", "2026-11-14T10:00:00Z"),
        plan,
        cards=[c.card for c in candidates(conn)],
        actor="code",
    )
    (record_event,) = courier_events(conn)
    record_edge, grade = edge_of(conn, record_event)
    assert grade == "corroborated" and routes(conn, record_edge) == [("structure", "soft_key")]
    assert edge_of(conn, made["n4"])[1] == "corroborated"


def test_soft_key_two_records_of_one_feed_are_not_independent(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), [])
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z"), candidates(conn))
    assert count(conn, "SELECT count(*) FROM perception.support WHERE route = 'soft_key'") == 0


def test_a_bound_record_s_chain_is_no_fact_about_the_matter(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The binder joined a record that shares no key to a matter, and its next revision (chained to it by the
    source) followed it: the `uid` route between the two revisions ties them to each other, not to the
    matter, so both stay hypotheses. A mail of the matter that states the record's key ties the records to
    the matter (the other end is no association); the mail's own edge gets nothing from the records (their
    end is)."""
    from pisa.perception.store import binder as bindermod
    from pisa.perception.tools.executor import execute_record

    order = mail("<o1@lumen-oak.example>", "Your order is placed.", when="2026-11-14T09:30:00Z", sender=SHOP)
    matter = run(conn, blobs, order, opens())["n1"]
    anchors_the_shop(conn, blobs, matter)  # the shop is the matter's anchored party
    weights = bindermod.weights_from(
        {"format": "binder-1", "bar": 0.0, "margin": 0.0, "weights": {"dt": {"le_1h": 2.0}}}
    )
    first = courier("1", "in_transit", "2026-11-14T10:00:00Z")
    for record in (first, courier("2", "delivered", "2026-11-15T10:00:00Z", supersedes=first["id"])):
        execute_record(
            conn, record, maps=MAPS, binder=weights, types=TYPES, gate=passes,
            blobs=blobs, owner_zone="Europe/Rome", field_maps=MAPS,
        )  # fmt: skip
    assert count(conn, "SELECT count(*) FROM perception.binding WHERE outcome = 'bound'") == 1
    records = [edge_of(conn, e) for e in courier_events(conn)]
    assert len(records) == 2
    for edge, grade in records:
        assert grade == "hypothesis" and routes(conn, edge) == []
        assert count(conn, "SELECT count(*) FROM perception.edge WHERE edge_id = %s", edge) == 1  # no regrade
        assert count(conn, "SELECT to_id = %s FROM perception.edge WHERE edge_id = %s", matter, edge) == 1
    assert copass.facts_for(conn, matter, RECORDS) == []
    # without the binding row the two revisions would tie each other by uid: the row is what holds them back
    with conn.transaction():
        conn.execute("SAVEPOINT probe")
        conn.execute("DELETE FROM perception.binding")
        assert {f.route for f in copass.facts_for(conn, matter, RECORDS)} == {"uid"}
        conn.execute("ROLLBACK TO SAVEPOINT probe")
    # a later mail binds the key into the matter (a parcel in its role): the matter's side now holds the
    # key, a non-associated end, which ties each record to the matter
    label = mail(
        "<l2@lumen-oak.example>", f"Your parcel {TRACKING} is on its way.", when="2026-11-15T12:00:00Z",
        sender=SHOP,
    )  # fmt: skip
    key = words_of(label["data"]["parts"][0]["text"], "s1", TRACKING)
    plan = [
        *joins(matter, ("s1", "shipped")),
        step(
            "n3",
            "graph.create_node",
            type="parcel",
            evidence=[{"segment": "s1"}],
            facets=[{"name": "tracking_number", "value": key}],
        ),
        step(
            "n4",
            "graph.create_edge",
            **{
                "from": str(matter),
                "to": "$n3",
                "type": "role",
                "label": "parcel",
                "evidence": [{"segment": "s1"}],
            },
        ),
    ]
    made = run(conn, blobs, label, plan, cards=[Card(str(matter), "matter.purchase")])
    for edge, _ in records:
        assert edge_of_grade(conn, edge) == "corroborated" and routes(conn, edge) == [
            ("structure", "soft_key")
        ]
    mail_edge, grade = edge_of(conn, made["n1"])
    assert grade == "hypothesis" and routes(conn, mail_edge) == []


def test_a_validated_key_in_a_record_confirms(conn: psycopg.Connection, blobs: BlobStore) -> None:
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    anchors_the_shop(conn, blobs, made["n1"])  # the shop that states the key is the matter's anchored party
    # stand-in for a key that passed its validator: the facet is a `key` (raised in a later transaction)
    row = conn.execute("SELECT id FROM perception.facet WHERE name = 'tracking_number'").fetchone()
    assert row is not None
    facet = row[0]
    with conn.transaction():
        assert graph.raise_key(conn, Op("owner"), facet).accepted
    fp = fieldmap.plan_for(courier("1", "in_transit", "2026-11-14T10:00:00Z"), MAPS, TYPES, candidates(conn))
    plan = [
        dict(x)
        for x in fp.plan
        if not (x["tool"] == "graph.create_edge" and x["arguments"].get("label") == "carrier")
    ]
    run(
        conn,
        blobs,
        courier("1", "in_transit", "2026-11-14T10:00:00Z"),
        plan,
        cards=[c.card for c in candidates(conn)],
        actor="code",
    )
    (record_event,) = courier_events(conn)
    assert edge_of(conn, record_event)[1] == "confirmed"  # validated, no issuer needed
    assert routes(conn, edge_of(conn, made["n4"])[0]) == [
        ("key_match", "soft_key"),
        ("structure", "soft_key"),
    ]


# -- same_event: two events of one kind that are one event --------------------------------------------------


def user_turn(
    text: str, *, subject: str = "t-1", thread: str | None = None, sense: str = "chat"
) -> dict[str, Any]:
    """The user's own words through the signed app (`owner_proven`)."""
    return mail(
        subject, text, author="owner", sense=sense, source=f"pisa:{sense}/i", thread=thread,
        when="2026-11-14T09:00:00Z", proof="device_signature",
    )  # fmt: skip


def shipped_by(obs: dict[str, Any], matter: UUID, conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    made = run(
        conn, blobs, obs, joins(matter, ("s1", "shipped")), cards=[Card(str(matter), "matter.purchase")]
    )
    return edge_of(conn, made["n1"])[0]


def test_same_event_a_key_both_state_ties_the_shops_mail_and_the_users_turn(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    shop_edge, grade = edge_of(conn, made["n4"])
    assert grade == "hypothesis"
    turn = user_turn(f"My parcel {TRACKING} has left the store.")
    user_edge = shipped_by(turn, made["n1"], conn, blobs)
    for edge in (shop_edge, user_edge):
        assert routes(conn, edge) == [("structure", "same_event")]
        assert edge_of_grade(conn, edge) == "corroborated"
    row = conn.execute(
        "SELECT observation_id, partner_observation FROM perception.support WHERE target_id = %s "
        "AND route = 'same_event'",
        (user_edge,),
    ).fetchone()
    assert row is not None and (bytes(row[0]), bytes(row[1])) == (obs_id(turn), obs_id(label))


def test_same_event_never_between_two_outside_texts(conn: psycopg.Connection, blobs: BlobStore) -> None:
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    carrier = mail(
        "<k1@carrier.example>", f"Parcel {TRACKING} is on its way.", author="third_party",
        when="2026-11-14T08:00:00Z",
    )  # fmt: skip
    edge = shipped_by(carrier, made["n1"], conn, blobs)
    assert routes(conn, edge) == [] and edge_of_grade(conn, edge) == "hypothesis"


def test_same_event_never_between_two_of_the_users_spans_for_anothers_step(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    conn.execute("UPDATE perception.observation SET trust = 'outside', actor_role = 'owner' WHERE id = %s",
                 (obs_id(label),))  # fmt: skip
    conn.execute("UPDATE perception.segment SET author = 'owner' WHERE observation_id = %s", (obs_id(label),))
    turn = user_turn(f"My parcel {TRACKING} has left the store.")  # owner_proven: one side is no outside text
    edge = shipped_by(turn, made["n1"], conn, blobs)
    # `shipped` is a step anyone may author, not the user's: the user's two spans never agree on it
    assert ("structure", "same_event") not in routes(conn, edge)


def test_same_event_one_thread_or_one_item_through_two_senses(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    a = run(
        conn,
        blobs,
        mail("<a9@shop.example>", "Your parcel has shipped.", thread="conv-7"),
        opens(event="shipped"),
    )
    edge = shipped_by(user_turn("It has shipped.", thread="conv-7"), a["n1"], conn, blobs)
    assert routes(conn, edge) == [("structure", "same_event")]
    b = run(
        conn,
        blobs,
        mail("rec-5", "Your parcel has shipped.", when="2026-11-15T08:00:00Z"),
        opens(event="shipped"),
    )
    edge = shipped_by(user_turn("It has shipped.", subject="rec-5", sense="voice"), b["n1"], conn, blobs)
    assert routes(conn, edge) == [("structure", "same_event")]


def test_same_event_a_restatement_agrees_with_nothing(conn: psycopg.Connection, blobs: BlobStore) -> None:
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    shop_edge = edge_of(conn, made["n4"])[0]
    turn = user_turn(f"A reminder: parcel {TRACKING} has left the store.")  # a reminder's shape
    plan = joins(made["n1"], ("s1", "shipped"))
    plan[0]["arguments"]["attrs"] = {"relation": "restates"}
    again = run(conn, blobs, turn, plan, cards=[Card(str(made["n1"]), "matter.purchase")])
    assert routes(conn, edge_of(conn, again["n1"])[0]) == [] and routes(conn, shop_edge) == []


def test_same_event_needs_one_kind_and_a_tie(conn: psycopg.Connection, blobs: BlobStore) -> None:
    label = label_mail()
    made = run(conn, blobs, label, label_plan(label))
    turn = user_turn(f"My parcel {TRACKING} was delivered.")
    other = run(
        conn,
        blobs,
        turn,
        joins(made["n1"], ("s1", "delivered")),
        cards=[Card(str(made["n1"]), "matter.purchase")],
    )
    assert routes(conn, edge_of(conn, other["n1"])[0]) == []  # another kind: no agreement
    untied = user_turn("It has left the store.", subject="t-2")
    assert routes(conn, shipped_by(untied, made["n1"], conn, blobs)) == []  # one kind, no tie


# -- what never supports -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spoil",
    [
        "UPDATE perception.segment SET instruction = true WHERE observation_id = %s",
        "UPDATE perception.segment SET origin = 'quoted' WHERE observation_id = %s",
        "UPDATE perception.part SET fidelity = 'reading' WHERE observation_id = %s",
        "UPDATE perception.support SET as_read = true WHERE observation_id = %s",
    ],
    ids=["instruction", "quoted", "reading", "as_read"],
)
def test_no_support_from_an_instruction_a_quote_or_a_reading(
    conn: psycopg.Connection, blobs: BlobStore, spoil: str
) -> None:
    a = run(conn, blobs, inquiry(), opens())
    conn.execute(
        cast(LiteralString, spoil), (obs_id(inquiry()),)
    )  # the partner side is spoiled after the fact
    reply = mail(
        "<b1@lumen-oak.example>", "Yes, confirmed.", parent="<a1@mail.example>", when="2026-11-12T09:00:00Z"
    )
    b = run(
        conn,
        blobs,
        reply,
        joins(a["n1"], ("s1", "shipped")),
        cards=[Card(str(a["n1"]), "matter.purchase")],
    )
    assert count(conn, "SELECT count(*) FROM perception.support WHERE route IS NOT NULL") == 0
    assert edge_of(conn, b["n1"])[1] == "hypothesis"


def test_one_item_with_two_claims_is_an_end_of_no_fact(conn: psycopg.Connection, blobs: BlobStore) -> None:
    a = run(conn, blobs, inquiry(), opens())
    reply = mail(
        "<b1@lumen-oak.example>",
        "Yes, your order is confirmed.\nIt was delivered today.",
        parent="<a1@mail.example>",
        when="2026-11-12T09:00:00Z",
    )
    b = run(
        conn,
        blobs,
        reply,
        joins(a["n1"], ("s1", "shipped"), ("s2", "delivered")),
        cards=[Card(str(a["n1"]), "matter.purchase")],
    )
    assert count(conn, "SELECT count(*) FROM perception.support WHERE route IS NOT NULL") == 0
    assert {edge_of(conn, e)[1] for e in (a["n2"], b["n1"], b["n3"])} == {"hypothesis"}


# -- idempotence, the nightly pass, erasure ------------------------------------------------------------------


def raw_world(conn: psycopg.Connection, blobs: BlobStore) -> tuple[UUID, UUID, UUID]:
    """The inquiry and its reply, ingested, with model edges written by the primitives (no pass yet)."""
    observations = [inquiry(), mail("<b1@lumen-oak.example>", "Yes.", parent="<a1@mail.example>")]
    with conn.transaction():
        for o in observations:
            ingest(conn, o, gate=passes, blobs=blobs)
        ids = [obs_id(o) for o in observations]
        segs = [first_segment(conn, i) for i in ids]
        model = Op("model", turn_id=uuid4())
        matter = graph.create_node(
            conn,
            model,
            type="matter.purchase",
            cls="matter",
            supports=[Support("evidence", "model", ids[0], segs[0])],
        ).target_id
        edges = []
        for i, s in zip(ids, segs, strict=True):
            ev = Support("evidence", "model", i, s)
            node = graph.create_node(
                conn, Op("model", turn_id=uuid4()), type="event.shipped", cls="event", supports=[ev]
            ).target_id
            assert node is not None and matter is not None
            w = graph.create_edge(
                conn,
                Op("model", turn_id=uuid4()),
                from_id=node,
                to_id=matter,
                type="part_of",
                supports=[ev],
                corroboration="strict",
            )
            assert w.target_id is not None
            edges.append(w.target_id)
    assert matter is not None
    return matter, edges[0], edges[1]


def test_a_second_pass_adds_nothing(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter, first, second = raw_world(conn, blobs)
    with conn.transaction():
        done = copass.corroborate(conn, [matter], corroboration="strict", records=RECORDS)
    assert sorted(done.added) == sorted([(first, "structure", "parent"), (second, "structure", "parent")])
    rows = count(conn, "SELECT count(*) FROM perception.change_log")
    with conn.transaction():
        again = copass.corroborate(conn, [matter], corroboration="strict", records=RECORDS)
    assert again.added == () and count(conn, "SELECT count(*) FROM perception.change_log") == rows


def test_the_nightly_pass_takes_the_changed_matters_and_then_none(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter, first, second = raw_world(conn, blobs)
    assert copass.changed_matters(conn) == [matter]
    with conn.transaction():
        done = copass.nightly(conn, corroboration="two_reads", records=RECORDS)
    assert len(done.added) == 2 and {edge_of_grade(conn, e) for e in (first, second)} == {"corroborated"}
    assert copass.changed_matters(conn) == []
    with conn.transaction():
        assert copass.nightly(conn, corroboration="two_reads", records=RECORDS).added == ()
    agents = conn.execute(
        "SELECT DISTINCT agent FROM perception.change_log WHERE op IN ('add_support', 'copass_nightly')"
    ).fetchall()
    assert agents == [(copass.AGENT_NIGHTLY,)]
    with pytest.raises(graph.NotInTransaction):
        copass.nightly(conn, corroboration="strict")


def edge_of_grade(conn: psycopg.Connection, edge: UUID) -> str:
    row = conn.execute(
        "SELECT grade FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", (edge,)
    ).fetchone()
    assert row is not None
    return row[0]


def test_the_support_dies_with_either_end(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter, first, _ = raw_world(conn, blobs)
    with conn.transaction():
        copass.corroborate(conn, [matter], corroboration="strict", records=RECORDS)
    with conn.transaction():  # erase the reply: the inquiry's support named it as its other end
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (obs_id(raw_reply()),))
    assert count(conn, "SELECT count(*) FROM perception.support WHERE route IS NOT NULL") == 0
    with conn.transaction():
        assert graph.regrade(conn, Target("edge", first), corroboration="strict").grade == "hypothesis"


def raw_reply() -> dict[str, Any]:
    return mail("<b1@lumen-oak.example>", "Yes.", parent="<a1@mail.example>")


def test_a_route_support_is_code_s_with_both_ends(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter, first, _ = raw_world(conn, blobs)
    one, two = obs_id(inquiry()), obs_id(raw_reply())
    s1, s2 = first_segment(conn, one), first_segment(conn, two)
    bad = [
        Support("structure", "code", one, s1, route="parent"),  # no other end
        Support("evidence", "model", one, s1, route="parent", partner_observation=two, partner_segment=s2),
        Support("structure", "code", one, s1, route="nearby", partner_observation=two, partner_segment=s2),
        Support("structure", "code", one, s1, route="parent", partner_observation=two, partner_segment=s1),
    ]
    with conn.transaction():
        for s in bad:
            w = graph.add_support(conn, Op("code"), Target("edge", first), s, corroboration="strict")
            assert not w.accepted, s
    assert matter is not None


# -- the property: no raise without a structure fact ---------------------------------------------------------

SUBJECTS = ["<m1@x.example>", "<m2@x.example>", "<m3@x.example>", "r-1"]
item = st.fixed_dictionaries(
    {
        "subject": st.sampled_from(SUBJECTS),
        "thread": st.none() | st.sampled_from([*SUBJECTS, "conv-1"]),
        "parent": st.none() | st.sampled_from(SUBJECTS),
        "sense": st.sampled_from(["mail", "chat"]),
        "revision": st.sampled_from(["", "1", "2"]),
        "claims": st.integers(min_value=1, max_value=2),
    }
)


def tied(a: dict[str, Any], b: dict[str, Any], opener: dict[str, Any]) -> bool:
    """The structure facts, stated again from the observations' own columns (the test's oracle). `opener` is
    the item whose evidence opened the matter: the revisions of its chain are no `uid` end (these items name
    no `supersedes`)."""
    if a["sense"] == b["sense"] and a["subject"] == b["subject"]:
        opened = bool(opener["revision"]) and (b["source"], b["subject"]) == (
            opener["source"],
            opener["subject"],
        )
        return a["source"] == b["source"] and bool(a["revision"]) and bool(b["revision"]) and not opened
    return (
        a["parent"] == b["subject"]
        or b["parent"] == a["subject"]
        or a["thread"] == b["subject"]
        or b["thread"] == a["subject"]
    )


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(item, min_size=1, max_size=5))
def test_the_pass_never_raises_a_model_edge_without_a_structure_fact(
    conn: psycopg.Connection, blobs: BlobStore, items: list[dict[str, Any]]
) -> None:
    conn.execute(
        "TRUNCATE perception.observation, perception.node, perception.change_log, perception.blob CASCADE"
    )
    world = []
    with conn.transaction():
        matter = None
        for n, it in enumerate(items):
            source = f"pisa:{it['sense']}/a"
            body = "\n".join(f"Claim {n} {k}." for k in range(it["claims"]))
            o = mail(
                it["subject"],
                body,
                thread=it["thread"],
                parent=it["parent"],
                sense=it["sense"],
                source=source,
                revision=it["revision"],
            )
            if ingest(conn, o, gate=passes, blobs=blobs).status == "duplicate":
                continue
            oid = obs_id(o)
            segs = [
                bytes(r[0])
                for r in conn.execute(
                    "SELECT id FROM perception.segment WHERE observation_id = %s ORDER BY idx", (oid,)
                ).fetchall()
            ]
            if matter is None:
                matter = graph.create_node(
                    conn,
                    Op("model", turn_id=uuid4()),
                    type="matter.purchase",
                    cls="matter",
                    supports=[Support("evidence", "model", oid, segs[0])],
                ).target_id
            assert matter is not None
            edges = []
            for s in segs:
                ev = Support("evidence", "model", oid, s)
                op = Op("model", turn_id=uuid4())
                node = graph.create_node(conn, op, type="event.shipped", cls="event", supports=[ev]).target_id
                assert node is not None
                w = graph.create_edge(
                    conn,
                    op,
                    from_id=node,
                    to_id=matter,
                    type="part_of",
                    supports=[ev],
                    corroboration="strict",
                )
                assert w.target_id is not None
                edges.append(w.target_id)
            world.append({**it, "source": source, "id": oid, "edges": edges})
        assert matter is not None
        copass.corroborate(conn, [matter], corroboration="two_reads", records=RECORDS)
    for x in world:
        partners = [y for y in world if y["id"] != x["id"] and len(y["edges"]) == 1 and tied(x, y, world[0])]
        for edge in x["edges"]:
            grade = edge_of_grade(conn, edge)
            ends = conn.execute(
                "SELECT observation_id, partner_observation FROM perception.support WHERE target_id = %s "
                "AND route IS NOT NULL",
                (edge,),
            ).fetchall()
            if len(x["edges"]) > 1 or not partners:  # two claims in one item, or no fact: never raised
                assert grade == "hypothesis" and ends == []
                continue
            assert grade == "corroborated" and ends
            event("an edge raised")
            for own, other in ends:
                assert bytes(own) == x["id"] and any(bytes(other) == y["id"] for y in partners)
