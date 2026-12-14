"""The user's answers and corrections (`pisa.perception.store.answers`, spec 3.5, 4.4 and 7's M6 row): each is
an `owner_proven` observation first (the real adapter and gate), then `owner` supports, the only way a grade
becomes `confirmed` by the owner; a held terminal step acts only after the user's yes; the one tap confirms a
matter the user opened and its key facts; a no rejects; not now and never act on nothing; every correction
(unlink, move, split, merge, forget); and erasing the answer undoes its effect, as a property test."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg import sql

from pisa.catalog import load
from pisa.perception import calibrator as cal
from pisa.perception.store import answers, expectation, graph, overdue, questions, replay
from pisa.perception.store import erase as eraser
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import world
from pisa.perception.store.gate import GateCatalog, check
from pisa.perception.store.graph import Op, Support
from pisa.perception.store.migrate import migrate
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import candidates, courier, fieldmap_run
from tests.test_perception_owner_open import chat, opener_plan
from tests.test_perception_owner_open import run as run_plan

CATALOG = load()
TYPES = CATALOG.graph
GATE = GateCatalog(CATALOG)
# every kind the store can ask: the product's catalog releases four of them (D15), and what an answer
# to the others does is the store's, tested here
CONFIG = replace(questions.load_config(), kinds=questions.KINDS)
TABLE = cal.Table()
ZONE = "Europe/Rome"
NOW = datetime(2026, 11, 16, 18, 0, tzinfo=UTC)
_TAPS = iter(range(1, 10**6))


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_answers"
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


# -- helpers -----------------------------------------------------------------------------------------------


def tap(conn: psycopg.Connection, blobs: BlobStore, **fields: str) -> bytes:
    """The user's signed tap, through the real adapter and gate."""
    n = next(_TAPS)
    raw = {"answer_id": f"tap-{n}", "said_at": (NOW + timedelta(minutes=n)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    raw |= {"device": "iphone-1", "op_id": f"op-tap-{n}", **fields}
    return answers.record(conn, raw, catalog=CATALOG, gate=lambda o: check(o, GATE), blobs=blobs)


def held_purchase(conn: psycopg.Connection, blobs: BlobStore) -> UUID:
    """A courier feed: shipped (applied), then delivered, held for its grade (V14)."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), [])
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z"), candidates(conn))
    row = conn.execute("SELECT id FROM perception.node WHERE class = 'matter'").fetchone()
    assert row is not None
    return row[0]


def head(conn: psycopg.Connection, matter: UUID) -> tuple[str, str, str]:
    row = conn.execute(
        "SELECT state, standing, status FROM perception.matter_head WHERE matter_id = %s", (matter,)
    ).fetchone()
    assert row is not None
    return row[0], row[1], row[2]


def released(conn: psycopg.Connection) -> list[tuple[UUID, str]]:
    with conn.transaction():
        questions.refresh(conn, TYPES, TABLE, CONFIG)
        questions.release(conn, NOW, CONFIG, ZONE)
    return conn.execute(
        "SELECT id, kind FROM perception.question WHERE state = 'released' ORDER BY id"
    ).fetchall()


def reply(conn: psycopg.Connection, blobs: BlobStore, qid: UUID, said: str, **extra: str) -> bytes:
    obs = tap(conn, blobs, question=str(qid), reply=said, **extra)
    answers.answer(conn, qid, said, obs, types=TYPES, rule="strict", now=NOW, config=CONFIG, **extra)
    return obs


def erase(conn: psycopg.Connection, blobs: BlobStore, obs: bytes) -> None:
    eraser.erase(conn, [obs], types=TYPES, rule="strict", blobs=blobs)


def edge_row(conn: psycopg.Connection, edge: UUID) -> tuple[str, str | None, str]:
    row = conn.execute(
        "SELECT grade, confirmed_by, status FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)",
        (edge,),
    ).fetchone()
    assert row is not None
    return row[0], row[1], row[2]


def held_edge(conn: psycopg.Connection, matter: UUID) -> UUID:
    row = conn.execute(
        "SELECT edge_id FROM perception.matter_state WHERE matter_id = %s "
        "AND reasons[1] = 'needs_confirmation'",
        (matter,),
    ).fetchone()
    assert row is not None
    return row[0]


# -- the answer is an observation -------------------------------------------------------------------------


def test_an_answer_is_an_owner_proven_observation_of_codes(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = tap(conn, blobs, question="00000000-0000-0000-0000-000000000001", reply="yes")
    row = conn.execute(
        "SELECT sense, trust, retention_class, actor_role FROM perception.observation WHERE id = %s", (obs,)
    ).fetchone()
    assert row == ("answer", "owner_proven", "owner_statement", "owner")
    segs = conn.execute(
        "SELECT author, origin, outside FROM perception.segment WHERE observation_id = %s", (obs,)
    ).fetchall()
    assert segs and set(segs) == {("owner", "new", False)}
    with pytest.raises(ValueError, match="answer_reply_unknown"):
        tap(conn, blobs, question="00000000-0000-0000-0000-000000000001", reply="maybe")
    with pytest.raises(ValueError, match="answer_shape"):
        tap(conn, blobs, reply="yes")


# -- yes, no, not now, never --------------------------------------------------------------------------------


def test_the_users_yes_releases_a_held_terminal_step_and_nothing_else_does(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = held_purchase(conn, blobs)
    edge = held_edge(conn, matter)
    assert head(conn, matter) == ("shipped", "provisional", "open")
    (qid, kind), *rest = released(conn)
    assert kind == "confirm_step" and not rest
    # silence: the question expires and nothing acts
    with conn.transaction():
        assert questions.expire(conn, NOW + CONFIG.expire_after) == [qid]
    assert head(conn, matter) == ("shipped", "provisional", "open") and edge_row(conn, edge)[1] is None
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (NOW, NOW + CONFIG.expire_after, qid),
    )
    reply(conn, blobs, qid, "yes")
    assert edge_row(conn, edge) == ("confirmed", "owner", "live")
    assert head(conn, matter) == ("delivered", "confirmed", "closed")
    support = conn.execute(
        "SELECT s.kind, s.added_by, s.verdict, o.sense FROM perception.support s "
        "JOIN perception.observation o "
        "ON o.id = s.observation_id WHERE s.target_kind = 'edge' AND s.target_id = %s AND s.kind = 'owner'",
        (edge,),
    ).fetchall()
    assert support == [("owner", "owner", "yes", "answer")]
    state = conn.execute("SELECT state, reply FROM perception.question WHERE id = %s", (qid,)).fetchone()
    assert state == ("answered", "yes")
    with pytest.raises(answers.AnswerError, match="question_closed"):
        reply(conn, blobs, qid, "no")


def test_the_users_no_rejects_the_step_and_its_erasure_restores_it(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = held_purchase(conn, blobs)
    edge = held_edge(conn, matter)
    before = world(conn)
    (qid, _), *_ = released(conn)
    obs = reply(conn, blobs, qid, "no")
    assert edge_row(conn, edge)[2] == "rejected"
    assert head(conn, matter)[0] == "shipped"
    assert not conn.execute(
        "SELECT 1 FROM perception.matter_state WHERE matter_id = %s AND reasons[1] = 'needs_confirmation'",
        (matter,),
    ).fetchone()
    erase(conn, blobs, obs)
    assert world(conn) == before and edge_row(conn, edge)[2] == "live"
    assert conn.execute("SELECT state FROM perception.question WHERE id = %s", (qid,)).fetchone() == (
        "expired",
    )


def test_not_now_snoozes_and_never_dismisses_and_neither_acts(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    matter = held_purchase(conn, blobs)
    before = world(conn)
    (qid, _), *_ = released(conn)
    reply(conn, blobs, qid, "not_now")
    row = conn.execute(
        "SELECT state, lower(ask_window) FROM perception.question WHERE id = %s", (qid,)
    ).fetchone()
    assert row == ("candidate", NOW + CONFIG.snooze)
    with conn.transaction():
        assert questions.release(conn, NOW + timedelta(hours=1), CONFIG, ZONE).released == ()
        assert questions.release(conn, NOW + CONFIG.snooze, CONFIG, ZONE).released == (qid,)
    reply(conn, blobs, qid, "never")
    assert conn.execute("SELECT state FROM perception.question WHERE id = %s", (qid,)).fetchone() == (
        "dismissed",
    )
    with conn.transaction():
        questions.refresh(conn, TYPES, TABLE, CONFIG)
        assert questions.release(conn, NOW + timedelta(days=5), CONFIG, ZONE).released == ()
    after = world(conn)
    assert after["observation"] != before["observation"]  # the two taps are kept as the user's statements
    assert {k: v for k, v in after.items() if k not in ("observation", "part", "segment")} == {
        k: v for k, v in before.items() if k not in ("observation", "part", "segment")
    }
    assert head(conn, matter)[0] == "shipped"


# -- the one tap ---------------------------------------------------------------------------------------


OPENER = "Ordered the brass lamp from Lumen & Oak, order LO-48455. Expecting it by Friday."


def test_one_tap_confirms_the_users_matter_and_its_key_facts(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = chat("t-1", OPENER, "2026-11-09T19:00:00Z")
    ex = run_plan(conn, blobs, obs, opener_plan(obs))
    matter, opener, role = ex.made["n2"], ex.made["n4"], ex.made["n5"]
    assert head(conn, matter)[1] == "provisional"
    before = world(conn)
    found = released(conn)
    taps = [q for q, k in found if k == "confirm_matter"]
    assert len(taps) == 1
    answer = reply(conn, blobs, taps[0], "yes")
    status = conn.execute("SELECT status FROM perception.node WHERE id = %s", (matter,)).fetchone()
    assert status == ("confirmed",)
    assert edge_row(conn, opener)[:2] == ("confirmed", "owner") and edge_row(conn, role)[:2] == (
        "confirmed",
        "owner",
    )
    keys = conn.execute(
        "SELECT count(*) FROM perception.support s JOIN perception.facet f ON f.id = s.target_id "
        "WHERE s.target_kind = 'facet' AND s.kind = 'owner' AND f.strength IN ('key', 'soft')"
    ).fetchone()
    assert keys == (1,)
    with conn.transaction():
        questions.refresh(conn, TYPES, TABLE, CONFIG)
    assert not [
        r for r in conn.execute("SELECT kind FROM perception.question WHERE state = 'candidate'").fetchall()
    ]
    erase(conn, blobs, answer)
    assert world(conn) == before


# -- merges and corrections -------------------------------------------------------------------------------


def two_orgs(conn: psycopg.Connection, blobs: BlobStore) -> tuple[UUID, UUID, UUID]:
    """A matter and two org nodes code made on the courier records, and a proposal that they are one."""
    matter = held_purchase(conn, blobs)
    seg = conn.execute(
        "SELECT g.observation_id, g.id FROM perception.segment g ORDER BY g.id LIMIT 2"
    ).fetchall()
    with conn.transaction():
        made = [
            graph.create_node(
                conn, Op("code"), type="org", cls="entity",
                supports=[Support("evidence", "code", bytes(s[0]), bytes(s[1]))],
            ).target_id
            for s in seg
        ]  # fmt: skip
    a, b = made
    assert a is not None and b is not None
    with conn.transaction():
        w = graph.propose_same_as(
            conn, Op("model", turn_id=UUID(int=7)), a, b,
            supports=[Support("evidence", "model", bytes(seg[0][0]), bytes(seg[0][1]))],
            corroboration="strict",
        )  # fmt: skip
    assert w.state == "proposed" and w.target_id is not None
    return matter, w.target_id, a


def canon(conn: psycopg.Connection, same_as: UUID) -> int:
    """How many clusters the two ends of the `same_as` edge are in."""
    row = conn.execute(
        "SELECT count(DISTINCT n.canonical_id) FROM perception.node n JOIN perception.edge e "
        "ON n.id IN (e.from_id, e.to_id) WHERE e.edge_id = %s AND upper_inf(e.sys)",
        (same_as,),
    ).fetchone()
    return int(row[0]) if row else 0


def test_a_merge_question_accepts_or_rejects_and_erasure_undoes_either(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    _, same_as, _ = two_orgs(conn, blobs)
    before = world(conn)
    ident = [q for q, k in released(conn) if k == "identity"]
    assert len(ident) == 1
    yes = reply(conn, blobs, ident[0], "yes")
    assert edge_row(conn, same_as) == ("confirmed", "owner", "live") and canon(conn, same_as) == 1
    erase(conn, blobs, yes)
    assert world(conn) == before and edge_row(conn, same_as)[2] == "proposed" and canon(conn, same_as) == 2


def test_every_correction_is_undone_by_erasing_it(conn: psycopg.Connection, blobs: BlobStore) -> None:
    matter, same_as, org = two_orgs(conn, blobs)
    events = conn.execute(
        "SELECT edge_id FROM perception.edge WHERE to_id = %s AND type = 'part_of' AND upper_inf(sys) "
        "ORDER BY edge_id",
        (matter,),
    ).fetchall()
    last = conn.execute(
        "SELECT observation_id, id FROM perception.segment ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert last is not None
    with conn.transaction():
        other = graph.create_node(
            conn, Op("code"), type="matter.purchase", cls="matter",
            supports=[Support("evidence", "code", bytes(last[0]), bytes(last[1]))],
        ).target_id  # fmt: skip
    assert other is not None
    with conn.transaction():
        replay.run(conn, [other], TYPES)  # every matter has a head
    before = world(conn)
    cases: list[dict[str, Any]] = [
        {"correction": "unlink", "edge": events[0][0]},
        {"correction": "move", "edge": events[0][0], "matter": other},
        {"correction": "split", "edge": same_as},
        {"correction": "forget", "node": org},
    ]
    for case in cases:
        fields = {k: str(v) for k, v in case.items()}
        obs = tap(conn, blobs, **fields)
        ids = {k: v for k, v in case.items() if k != "correction"}
        done = answers.correct(conn, case["correction"], obs, types=TYPES, rule="strict", **ids)
        assert done.edges, case
        assert world(conn) != before, case
        erase(conn, blobs, obs)
        assert world(conn) == before, case


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    st.lists(
        st.tuples(st.sampled_from(["confirm_step", "identity"]), st.sampled_from(["yes", "no"])), max_size=3
    )
)
def test_property_erasing_answers_restores_the_world(
    conn: psycopg.Connection, blobs: BlobStore, steps: list[tuple[str, str]]
) -> None:
    """Whatever the user answers, erasing those answers (in any order) gives back the world before them."""
    if conn.execute("SELECT count(*) FROM perception.node").fetchone() == (0,):
        two_orgs(conn, blobs)
    conn.execute(
        "UPDATE perception.question SET state = 'candidate', released_at = NULL, expires_at = NULL, "
        "reply = NULL, answered_at = NULL, choice = NULL, answer_observation = NULL"
    )
    before = world(conn)
    taps = []
    for kind, said in steps:
        found = [q for q, k in released(conn) if k == kind]
        if found:
            taps.append(reply(conn, blobs, found[0], said))
    for obs in reversed(taps):
        erase(conn, blobs, obs)
    assert world(conn) == before


# -- an overdue's no is information (A1's M6 ruling) ----------------------------------------------


def test_an_overdue_no_records_the_absence_and_arms_the_line_again(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Shipped, then nothing: the delivery is overdue; the user's no is an owner-confirmed absence, the line
    is armed again with the playbook's `after_no` window and follow-up, and erasing the no undoes it."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-10T10:00:00Z"), [])
    with conn.transaction():
        overdue.check(conn, NOW, TYPES, ZONE)  # 16 Nov: past the P2D/P4D window and its grace
    before = world(conn)
    found = [q for q, k in released(conn) if k == "overdue"]
    assert len(found) == 1
    obs = reply(conn, blobs, found[0], "no")
    absence = conn.execute("SELECT rule_ref, said_at FROM perception.absence").fetchall()
    assert len(absence) == 1
    rows = conn.execute(
        "SELECT state, on_miss, lower(time_window), upper(time_window) FROM perception.expectation "
        "WHERE event_type = 'delivered|at_pickup_point' ORDER BY lower(time_window)"
    ).fetchall()
    assert [r[:2] for r in rows] == [("missed", "ask"), ("open", "remind")]
    said = absence[0][1]
    assert (rows[1][2], rows[1][3]) == (said + timedelta(days=1), said + timedelta(days=3))
    q = conn.execute("SELECT state, reply FROM perception.question WHERE id = %s", (found[0],)).fetchone()
    assert q == ("answered", "no")
    erase(conn, blobs, obs)
    assert world(conn) == before


def refused_line(conn: psycopg.Connection, matter: UUID) -> tuple[str, UUID | None]:
    """The state of the shipped purchase's `delivery_refused` line (W7-1) and the event of its `met_by`."""
    row = conn.execute(
        "SELECT state, met_by FROM perception.expectation "
        "WHERE matter_id = %s AND event_type = 'delivery_refused'",
        (matter,),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def test_a_held_steps_wait_stays_open_until_its_question_is_answered_and_an_expiry_ends_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """W7-1 with M6-A, as A1's W8-2 ruling (iii) amends it: the delivery is held for its grade, so the shipped
    state's other lines (a refused delivery) stay awaited while its confirm question is unanswered; when the
    question expires unanswered the step stays "still proposed" and the wait stays open (nothing is silenced
    for good: an alarm the question held fires, `store.overdue`); the user's no rejects the step and the wait
    is open; the user's yes applies it and the wait ends."""
    matter = held_purchase(conn, blobs)
    assert refused_line(conn, matter)[0] == "open"
    (qid, kind), *_ = released(conn)
    assert kind == "confirm_step"
    before = world(conn)
    with conn.transaction():
        assert questions.expire(conn, NOW + CONFIG.expire_after) == [qid]
        replay.run(conn, [matter], TYPES)
    assert refused_line(conn, matter)[0] == "open" and world(conn) == before
    assert head(conn, matter) == ("shipped", "provisional", "open")  # still proposed: nothing acted
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (NOW, NOW + CONFIG.expire_after, qid),
    )
    no = reply(conn, blobs, qid, "no")
    assert refused_line(conn, matter)[0] == "open"
    erase(conn, blobs, no)
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (NOW, NOW + CONFIG.expire_after, qid),
    )
    reply(conn, blobs, qid, "yes")
    assert refused_line(conn, matter)[0] == "cancelled" and head(conn, matter)[0] == "delivered"


def test_an_overdue_no_arms_an_awaited_line_with_grace_that_the_late_event_meets(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """M6-A's overdue no with W7-1's grace and withdrawal (the integration's join): the line the no arms
    again is missed only after its window's end plus the line's grace, its alarm is the playbook's follow-up,
    and the late delivery meets it and the original, withdrawing both alarms."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-10T10:00:00Z"), [])
    with conn.transaction():
        # the window ends on Saturday 14 Nov at 10:00 UTC; its grace, one business day, runs to Monday
        assert overdue.check(conn, datetime(2026, 11, 14, 12, 0, tzinfo=UTC), TYPES, ZONE).missed == ()
        assert overdue.check(conn, NOW, TYPES, ZONE).raised
    found = [q for q, k in released(conn) if k == "overdue"]
    reply(conn, blobs, found[0], "no")
    (absence, said) = conn.execute("SELECT id, said_at FROM perception.absence").fetchone()  # type: ignore[misc]
    again = expectation.reopened_id(absence)
    end = said + timedelta(days=3)  # after_no = P1D/P3D from the no
    with conn.transaction():
        assert overdue.check(conn, end + timedelta(hours=1), TYPES, ZONE).missed == ()  # within its grace
        assert overdue.check(conn, end + timedelta(days=1, hours=1), TYPES, ZONE).missed == (again,)
    alarms = {x["expectation"]: x for x in overdue.surprises(conn)}
    assert alarms[again]["state"] == "open"
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-21T10:00:00Z"), candidates(conn))
    alarms = {x["expectation"]: x for x in overdue.surprises(conn)}
    assert len(alarms) == 2 and {x["state"] for x in alarms.values()} == {"withdrawn"}
    assert alarms[again]["met_by"] is not None


@pytest.mark.parametrize(("delivered_at", "said_at", "asked"), [
    ("2026-11-15T10:00:00Z", "2026-11-16T18:30:00Z", False),  # said after the window's end (14 Nov)
    ("2026-11-12T10:00:00Z", "2026-11-13T09:00:00Z", True),  # said before it: the step could still come
])  # fmt: skip
def test_no_overdue_question_once_the_users_no_after_the_windows_end_said_the_step_had_not_come(
    conn: psycopg.Connection, blobs: BlobStore, delivered_at: str, said_at: str, asked: bool
) -> None:
    """W9 item 5: the user said no to "delivered?" after the delivery's window had ended, so the user's own
    word already says the awaited step had not come by its due time: the alarm that fires next is not asked
    about again (the alarm still fires: nothing is silenced). A no said before the window's end settles
    nothing about the wait, and the overdue is asked as before."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-10T10:00:00Z"), [])
    fieldmap_run(conn, blobs, courier("2", "delivered", delivered_at), candidates(conn))
    (qid, kind), *_ = released(conn)
    assert kind == "confirm_step"
    n = next(_TAPS)
    raw = {"answer_id": f"tap-{n}", "said_at": said_at, "device": "iphone-1", "op_id": f"op-tap-{n}"}
    obs = answers.record(
        conn, raw | {"question": str(qid), "reply": "no"}, catalog=CATALOG, gate=lambda o: check(o, GATE),
        blobs=blobs,
    )  # fmt: skip
    answers.answer(conn, qid, "no", obs, types=TYPES, rule="strict", now=NOW, config=CONFIG)
    later = NOW + timedelta(days=2)
    with conn.transaction():
        assert overdue.check(conn, later, TYPES, ZONE).raised
        questions.refresh(conn, TYPES, TABLE, CONFIG)
        questions.release(conn, later, CONFIG, ZONE)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM perception.question WHERE state = 'released'")]
    assert ("overdue" in kinds) is asked
    assert any(x["state"] == "open" for x in overdue.surprises(conn))  # the alarm stands either way


def test_an_overdue_no_line_is_left_by_a_later_step_and_withdrawn_by_implication() -> None:
    """The line the user's no armed again is cancelled with the original when the matter leaves the state
    (a delivery implies the shipment: W7-1's withdrawal by implication), and the absence of a line the matter
    had left before the no arms nothing (pure)."""
    from tests.test_perception_replay import T0, event

    purchase = TYPES.matters["purchase"]
    order, delivered = event("order_placed", 0, "confirmed"), event("delivered", 9 * 24, "confirmed")
    done = replay.replay(purchase, [order, delivered])
    kinds = {order.event_id: "order_placed", delivered.event_id: "delivered"}
    ref = next(f"expect.{i}" for i, x in enumerate(purchase.expect) if x.event == "shipped")
    no = expectation.Absence(UUID(int=5), ref, order.event_id, T0 + timedelta(days=7))
    xs = expectation.derive(UUID(int=9), purchase, done.records, kinds, None, absences=[no])
    again = next(x for x in xs if x.id == expectation.reopened_id(no.id))
    assert (again.state, again.left_by, again.on_miss) == ("cancelled", delivered.event_id, "remind")
    late = expectation.Absence(UUID(int=6), ref, order.event_id, T0 + timedelta(days=10))
    xs = expectation.derive(UUID(int=9), purchase, done.records, kinds, None, absences=[late])
    assert all(x.id != expectation.reopened_id(late.id) for x in xs)


def test_the_users_yes_confirms_a_step_whose_held_keys_count_for_nothing(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """W7-3's collision rule with M6-A's answers (the integration's join): in a matter whose members collide
    (one parcel delivered on two days that do not meet) every code key fact is held and counts for no
    grade; the user's yes still confirms the step they answered for (an `owner` support), the held key
    facts stay held and count for nothing, and erasing the yes takes the step back below `confirmed`."""
    from pisa.perception.store import grade as grademod
    from tests.test_perception_copass import courier_events, edge_of, label_mail, label_plan
    from tests.test_perception_copass import run as run_mail

    label = label_mail()
    run_mail(conn, blobs, label, label_plan(label))
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), candidates(conn))
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z"), candidates(conn))
    fieldmap_run(conn, blobs, courier("3", "delivered", "2026-11-20T10:00:00Z"), candidates(conn))
    edges = [edge_of(conn, e) for e in courier_events(conn)]
    assert all(g != "confirmed" for _, g in edges)
    held_before = conn.execute(
        "SELECT id FROM perception.support WHERE state = 'held' ORDER BY id"
    ).fetchall()
    assert held_before
    asked = [q for q, k in released(conn) if k == "confirm_step"]
    assert asked
    qid = asked[0]
    about = conn.execute("SELECT about FROM perception.question WHERE id = %s", (qid,)).fetchone()
    assert about is not None
    targets = [UUID(a["id"]) for a in about[0] if a["kind"] == "edge"]
    obs = reply(conn, blobs, qid, "yes")
    confirmed = [e for e in targets if edge_row(conn, e)[:2] == ("confirmed", "owner")]
    assert confirmed
    held_after = conn.execute("SELECT id FROM perception.support WHERE state = 'held' ORDER BY id").fetchall()
    assert held_after == held_before  # the user's yes releases no key fact
    held_facts = [
        grademod.SupportFacts(
            kind="key_match",
            added_by="code",
            observation_id=b"x",
            sense="mail",
            trust="outside",
            state="held",
        )
    ]
    assert not any(replay.counts(f) for f in held_facts)
    erase(conn, blobs, obs)
    assert all(edge_row(conn, e)[0] != "confirmed" for e in confirmed)


def test_only_an_anchored_author_is_verified(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """`party.author_anchored`: the user's own capture is anchored; a mail from a sender no party of the
    matter anchors (no mail of the user to it, no word of the user) is not."""
    from pisa.perception.store import party
    from pisa.perception.store.ingest import ingest
    from tests.test_perception_owner_open import mail

    matter = held_purchase(conn, blobs)
    own = tap(conn, blobs, question=str(UUID(int=1)), reply="yes")
    doc = mail("Your parcel was delivered.", "m-anchor")
    ingest(conn, doc, gate=lambda o: check(o, GATE), blobs=blobs)
    stranger = bytes.fromhex(doc["id"].removeprefix("sha256:"))
    assert party.author_anchored(conn, matter, own)
    assert not party.author_anchored(conn, matter, stranger)


# -- A1's ruling on outside-only claims: a yes is the user's own statement, never the sender's --------------


def anchored_claim(conn: psycopg.Connection, blobs: BlobStore) -> tuple[UUID, UUID]:
    """The user's own mail to the shop anchors it; the shop confirms the order; then a mail from the shop's
    own (anchored) address says the parcel was delivered, which nothing else states: a terminal step only
    outside text states, held for it. (matter, the claim's `part_of` edge)."""
    from tests.test_perception_party_address import SHOP, bind, event, mail, opener, sent, the_user
    from tests.test_perception_party_address import run as run_mail

    the_user(conn, blobs)
    matter = run_mail(conn, blobs, sent(), opener())["n1"]
    confirmed = mail(
        "<a1@lumen-oak.example>", f"orders@{SHOP}", ["Your order LO-1001 is confirmed.", "Lumen"],
        "2026-11-12T08:00:00Z",
    )  # fmt: skip
    run_mail(conn, blobs, confirmed, event(matter, "order_placed") + bind(matter, "seller", "s2"), matter)
    claim = mail(
        "<a2@lumen-oak.example>", f"orders@{SHOP}",
        ["Your order LO-1001 was delivered this morning.", "Lumen"],
        "2026-11-14T08:00:00Z",
    )  # fmt: skip
    made = run_mail(conn, blobs, claim, event(matter, "delivered"), matter)
    return matter, made["n22"]


def tables(conn: psycopg.Connection) -> dict[str, str]:
    """A digest of the rows of every table of the database, by `schema.table`: the perception store's and the
    product's own (where any outward request or proposal would live)."""
    rows = conn.execute("SELECT schemaname, relname FROM pg_stat_user_tables ORDER BY 1, 2").fetchall()
    out = {}
    for schema, table in rows:
        q = sql.SQL("SELECT md5(coalesce(string_agg(t::text, ',' ORDER BY t::text), '')) FROM {}.{} t")
        row = conn.execute(q.format(sql.Identifier(schema), sql.Identifier(table))).fetchone()
        out[f"{schema}.{table}"] = row[0] if row is not None else ""
    return out


def changed(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {t for t in before.keys() | after.keys() if before.get(t) != after.get(t)}


def test_a_yes_to_an_outside_only_claim_is_the_users_own_event_and_its_erasure_restores_the_world(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A careless yes to an anchored sender's false claim: the step moves (terminal included) as the user's
    statement, by an event the owner made (`by` `your_yes`, in its record too); the sender's edge keeps its
    grade and gets no owner support; the card says only the sender says this; erasing the yes restores the
    world byte for byte, and so does erasing a no."""
    matter, claim = anchored_claim(conn, blobs)
    held = conn.execute(
        "SELECT reasons[1] FROM perception.matter_state WHERE edge_id = %s", (claim,)
    ).fetchone()
    assert held == ("outside_only",) and head(conn, matter)[0] == "ordered"
    grade_before = edge_row(conn, claim)
    asked = [q for q, k in released(conn) if k == "confirm_step"]
    assert len(asked) == 1
    labels = questions.load_labels()
    for lang, note in (
        ("en", "Only the sender says this: pisa has seen nothing else that confirms it."),
        ("it", "Lo dice solo il mittente: pisa non ha visto nient'altro che lo confermi."),
    ):
        card = questions.card(conn, asked[0], config=CONFIG, labels=labels, types=TYPES, lang=lang)
        assert card["source"] == "verified" and card["sender"] == "orders@lumen-oak.example"
        assert card["only_sender"] is True and card["note"] == note
    before = world(conn)
    digests = tables(conn)
    yes = reply(conn, blobs, asked[0], "yes")
    assert head(conn, matter)[:1] == ("delivered",) and head(conn, matter)[2] == "closed"
    assert edge_row(conn, claim) == grade_before  # the sender's edge: no confirmation, no owner verdict
    assert not conn.execute(
        "SELECT 1 FROM perception.support WHERE target_kind = 'edge' AND target_id = %s AND kind = 'owner'",
        (claim,),
    ).fetchone()
    step = conn.execute(
        "SELECT ms.edge_id, n.made_by, n.attrs ->> 'by' FROM perception.matter_state ms "
        "JOIN perception.node n ON n.id = ms.event_id WHERE ms.matter_id = %s AND ms.applied "
        "AND ms.to_state = 'delivered'",
        (matter,),
    ).fetchone()
    assert step is not None and step[1:] == ("owner", "your_yes")
    kinds = conn.execute(
        "SELECT DISTINCT kind, added_by FROM perception.support "
        "WHERE target_kind = 'edge' AND target_id = %s",
        (step[0],),
    ).fetchall()
    assert kinds == [("owner", "owner")]  # the step's support is the owner's alone
    done = replay.at(conn, TYPES, matter)
    assert done is not None
    rec = next(r for r in done.records if r.applied and r.to_state == "delivered")
    assert rec.by == "your_yes" and rec.doc()["by"] == "your_yes"
    assert all("by" not in r.doc() for r in done.records if r is not rec)
    # nothing outward: no row written anywhere outside the perception store
    assert all(t.startswith("perception.") for t in changed(digests, tables(conn)))
    erase(conn, blobs, yes)
    assert world(conn) == before and head(conn, matter)[0] == "ordered"
    # the user's no: the sender's claim is rejected, nothing moves, and its erasure restores the world too
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (NOW, NOW + CONFIG.expire_after, asked[0]),
    )
    no = reply(conn, blobs, asked[0], "no")
    assert head(conn, matter)[0] == "ordered" and edge_row(conn, claim)[2] == "rejected"
    erase(conn, blobs, no)
    assert world(conn) == before


def alarms(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    """Every overdue surprise as stored (its id, expectation, state, times and the event that met it)."""
    return conn.execute(
        "SELECT id, expectation_id, slot, state, due_at, detected_at, withdrawn_at, met_by, cleared_at "
        "FROM perception.surprise WHERE kind = 'overdue' ORDER BY id"
    ).fetchall()


def test_a_yes_to_an_outside_only_claim_ends_the_wait_it_answers_and_a_no_or_an_undo_reopens_it(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's W8-2 ruling (i): the user's yes to a step only the anchored sender's text states ends the wait
    of the state the step leaves, as the user's own event (`by` `your_yes`): the expectation is cancelled,
    left by that event, and its alarm withdrawn; the sender's edge is never confirmed. Erasing the yes
    reopens the wait and its alarm byte for byte; a no leaves it as it was, and so does erasing the no."""
    matter, claim = anchored_claim(conn, blobs)
    asked = [q for q, k in released(conn) if k == "confirm_step"]
    assert len(asked) == 1
    with conn.transaction():  # 20 Nov: the shipment's window (to 17 Nov) and its grace have run out
        overdue.check(conn, datetime(2026, 11, 20, 9, 0, tzinfo=UTC), TYPES, ZONE)
    wait = conn.execute(
        "SELECT id FROM perception.expectation WHERE matter_id = %s AND event_type = 'shipped'", (matter,)
    ).fetchone()
    assert wait is not None
    assert [(a[1], a[3]) for a in alarms(conn)] == [(wait[0], "open")]
    grade_before = edge_row(conn, claim)
    before, alarmed = world(conn), alarms(conn)
    yes = reply(conn, blobs, asked[0], "yes")
    row = conn.execute(
        "SELECT x.state, n.made_by, n.attrs ->> 'by' FROM perception.expectation x "
        "JOIN perception.node n ON n.id = (SELECT event_id FROM perception.matter_state ms "
        "WHERE ms.matter_id = x.matter_id AND ms.applied AND ms.to_state = 'delivered') WHERE x.id = %s",
        (wait[0],),
    ).fetchone()
    assert row == ("cancelled", "owner", "your_yes")  # left by the user's own event
    (sid, _, _, state, _, _, withdrawn_at, met_by, _), *_ = alarms(conn)
    assert state == "withdrawn" and withdrawn_at is not None and met_by is not None
    assert edge_row(conn, claim) == grade_before  # the sender's edge is never confirmed by the yes
    erase(conn, blobs, yes)
    assert world(conn) == before and alarms(conn) == alarmed  # the wait and its alarm, byte for byte
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (NOW, NOW + CONFIG.expire_after, asked[0]),
    )
    no = reply(conn, blobs, asked[0], "no")
    assert conn.execute("SELECT state FROM perception.expectation WHERE id = %s", (wait[0],)).fetchone() == (
        "missed",
    )
    assert alarms(conn) == alarmed and head(conn, matter)[0] == "ordered"
    erase(conn, blobs, no)
    assert world(conn) == before and alarms(conn) == alarmed and sid == alarmed[0][0]


def key_joined_sale(conn: psycopg.Connection, blobs: BlobStore) -> tuple[UUID, UUID]:
    """W8-2's key join, as A1's W8-3 ruling 1 narrows it: the user's own mail of a sale states the parcel's
    tracking number, so the courier's records join the sale by association (`binding` `joined`); the
    delivery, a terminal step on a hypothesis, is held for its grade. (sale, the delivery's `part_of`
    edge)."""
    from tests.test_perception_expectations import SALE_TRACKING, record, sale_with_label

    sale = sale_with_label(
        conn, blobs, f"I have shipped order SW-30417 with tracking number {SALE_TRACKING}.", own=True
    )
    shipped = courier("1", "in_transit", "2026-11-13T10:00:00Z")
    assert record(conn, blobs, shipped).joined == "sale"
    record(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z", supersedes=shipped["id"]))
    row = conn.execute(
        "SELECT ms.edge_id, ms.reasons[1] FROM perception.matter_state ms JOIN perception.node n "
        "ON n.id = ms.event_id WHERE ms.matter_id = %s AND n.type = 'event.delivered'",
        (sale,),
    ).fetchone()
    assert row is not None and row[1] == "needs_confirmation"
    return sale, row[0]


def test_an_answer_never_raises_a_key_join_above_hypothesis(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's W8-2 ruling 4: the user's yes to a step a key-joined courier record states (its membership in the
    sale rests on the sale's own mail naming the tracking number, an association) never raises that edge
    above hypothesis: the yes is the user's own event (`by` `your_yes`), the step moves on the user's word,
    and erasing the yes restores the world. The mail that named the tracking number is the user's own, so the
    card carries no `only_sender` note (W8-5, A1's W8-4 ruling 2: there is no other sender to name)."""
    sale, edge = key_joined_sale(conn, blobs)
    asked = [q for q, k in released(conn) if k == "confirm_step"]
    assert len(asked) == 1
    card = questions.card(
        conn, asked[0], config=CONFIG, labels=questions.load_labels(), types=TYPES, lang="en"
    )
    stating = questions.key_join(conn, sale, edge)
    assert stating is not None and len(stating) == 1  # the mail that named the tracking number
    # the card's source and sender are that mail's (the user's own: verified, no sender address shown), and
    # with no sender to name it carries no `only_sender` note
    assert card["only_sender"] is False and card["source"] == "verified" and "note" not in card
    assert card["sender"] == questions.sender(conn, stating[0]) is None
    before = world(conn)
    yes = reply(conn, blobs, asked[0], "yes")
    assert edge_row(conn, edge)[0] == "hypothesis"
    assert not conn.execute(
        "SELECT 1 FROM perception.support WHERE target_kind = 'edge' AND target_id = %s AND kind = 'owner'",
        (edge,),
    ).fetchone()
    step = conn.execute(
        "SELECT n.made_by, n.attrs ->> 'by' FROM perception.matter_state ms JOIN perception.node n "
        "ON n.id = ms.event_id WHERE ms.matter_id = %s AND ms.applied AND ms.to_state = 'delivered'",
        (sale,),
    ).fetchone()
    assert step == ("owner", "your_yes") and head(conn, sale)[0] == "delivered"
    erase(conn, blobs, yes)
    assert world(conn) == before


def test_the_answers_path_imports_and_writes_nothing_outward(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """Seen from perception: settling a step by the user's answer produces no outward request or
    proposal. The answers, questions and replay modules load no module that can send or pay (services,
    connectors, the planner, the API, workers, the brain), and an answer writes only to the perception
    schema, in the tables an answer's effect lives in."""
    import subprocess
    import sys

    probe = (
        "import sys; import pisa.perception.store.answers, pisa.perception.store.questions, "
        "pisa.perception.store.replay; "
        "print(sorted(m for m in sys.modules if m.split('.')[:2] in "
        "(['pisa','services'], ['pisa','connectors'], ['pisa','planner'], ['pisa','api'], "
        "['pisa','workers'], ['pisa','brain'])))"
    )
    done = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True)  # noqa: S603
    assert done.stdout.strip() == "[]"
    matter = held_purchase(conn, blobs)
    (qid, _), *_ = released(conn)
    obs = tap(conn, blobs, question=str(qid), reply="yes")
    digests = tables(conn)
    answers.answer(conn, qid, "yes", obs, types=TYPES, rule="strict", now=NOW, config=CONFIG)
    assert head(conn, matter)[0] == "delivered"
    written = changed(digests, tables(conn))
    assert written <= {
        f"perception.{t}"
        for t in (
            "edge", "node", "support", "question", "matter_state", "matter_head", "expectation", "surprise",
            "change_log", "absence",
        )
    }, written  # fmt: skip


def test_no_merge_question_when_a_key_says_the_two_differ(conn: psycopg.Connection, blobs: BlobStore) -> None:
    """W8-1 (needless questions): a proposed merge whose two ends state one key with two values is settled by
    the key (they are two): no identity question is asked; with one value, or none, it is."""
    from pisa.perception.store.graph import FacetSpec

    _, same_as, _ = two_orgs(conn, blobs)
    ends = conn.execute(
        "SELECT from_id, to_id FROM perception.edge WHERE edge_id = %s AND upper_inf(sys)", (same_as,)
    ).fetchone()
    assert ends is not None
    seg = conn.execute("SELECT observation_id, id FROM perception.segment ORDER BY id LIMIT 1").fetchone()
    assert seg is not None
    support = (Support("evidence", "code", bytes(seg[0]), bytes(seg[1])),)

    def kinds() -> set[str]:
        return {c.kind for c in questions.candidates(conn, TYPES, TABLE, CONFIG)}

    assert "identity" in kinds()
    with conn.transaction():
        w = graph.add_facet(
            conn, Op("code"), ends[0], FacetSpec("vat_id", "it00000000001", "key", "", None, support)
        )
        assert w.accepted, w
    assert "identity" in kinds()  # one end states it: nothing settled
    with conn.transaction():
        w = graph.add_facet(
            conn, Op("code"), ends[1], FacetSpec("vat_id", "it00000000002", "key", "", None, support)
        )
        assert w.accepted, w
    assert "identity" not in kinds()


# -- A1's W8-3 ruling 2: an unanchored claim that would end a wait is asked, with `only_sender` -----------

MISS = datetime(2026, 11, 18, 8, tzinfo=UTC)  # the shipment of `ordered` is missed (its window and grace)
LATER = datetime(2026, 11, 19, 9, tzinfo=UTC)  # past the released question's expiry: its valve


def shop_says(
    conn: psycopg.Connection,
    blobs: BlobStore,
    lines: list[str],
    kind: str,
    *,
    sender: str = "orders@lumen-oak.example",
    auth: str | None = None,
    when: str = "2026-11-16T19:00:00Z",
) -> tuple[UUID, UUID]:
    """The purchase of `ordered` awaits its shipment; a mail from `sender` (a shop the user never wrote to:
    no anchor) states the step `kind` on its first line. (matter, the claim's `part_of` edge)."""
    from tests.test_perception_copass import joins
    from tests.test_perception_copass import run as run_mail
    from tests.test_perception_expectations import ordered
    from tests.test_perception_party_address import mail

    matter = ordered(conn, blobs)
    obs = mail(f"<w{len(lines)}{kind}@{sender.rpartition('@')[2]}>", sender, lines, when, auth=auth)
    made = run_mail(
        conn, blobs, obs, joins(matter, ("s1", kind)), cards=[Card(str(matter), "matter.purchase")]
    )
    return matter, made["n2"]


def missed_check(conn: psycopg.Connection, at: datetime) -> overdue.Checked:
    with conn.transaction():
        return overdue.check(conn, at, TYPES, ZONE)


def test_an_unanchored_claim_that_ends_a_wait_is_asked_and_its_alarm_held_and_a_yes_ends_the_wait(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A1's W8-3 ruling 2: the shop, an author no party anchors, says the order was cancelled, which would end
    the shipment's wait. Outside text never ends a wait on its own (ruling 2), but the step is now a held
    step with a confirm question: its card says only the sender says this (`only_sender`, the catalog's
    note, the sender unverified), and while the question is pending the shipment's alarm is held under the
    release valve (W8-3, `store.overdue`). The user's yes ends the wait as the user's own event (`by`
    `your_yes`), the shop's edge never confirmed; erasing the yes restores the world byte for byte; a no keeps
    the wait, whose alarm then fires."""
    matter, claim = shop_says(conn, blobs, ["Your order was cancelled."], "cancelled")
    held = conn.execute(
        "SELECT reasons[1] FROM perception.matter_state WHERE edge_id = %s", (claim,)
    ).fetchone()
    assert held == ("outside_only",) and head(conn, matter)[0] == "ordered"
    asked = [q for q, k in released(conn) if k == "confirm_step"]
    assert len(asked) == 1
    about = conn.execute("SELECT about FROM perception.question WHERE id = %s", (asked[0],)).fetchone()
    assert about is not None and {a["kind"] for a in about[0]} == {"matter", "edge", "node"}  # the claim only
    for lang in ("en", "it"):
        card = questions.card(
            conn, asked[0], config=CONFIG, labels=questions.load_labels(), types=TYPES, lang=lang
        )
        assert card["only_sender"] is True and card["note"] == CONFIG.notes["only_sender"][lang]
        assert card["source"] == "unverified" and card["sender"] == "orders@lumen-oak.example"
    wait = conn.execute(
        "SELECT id FROM perception.expectation WHERE matter_id = %s AND event_type = 'shipped'", (matter,)
    ).fetchone()
    assert wait is not None
    done = missed_check(conn, MISS)  # the grace ran out; the released question holds the alarm to its expiry
    assert done.held == (wait[0],) and done.raised == () and alarms(conn) == []
    grade_before = edge_row(conn, claim)
    before = world(conn)
    yes = reply(conn, blobs, asked[0], "yes")
    assert head(conn, matter)[0] == "cancelled" and edge_row(conn, claim) == grade_before
    step = conn.execute(
        "SELECT n.made_by, n.attrs ->> 'by' FROM perception.matter_state ms JOIN perception.node n "
        "ON n.id = ms.event_id WHERE ms.matter_id = %s AND ms.applied AND ms.to_state = 'cancelled'",
        (matter,),
    ).fetchone()
    assert step == ("owner", "your_yes")
    assert conn.execute("SELECT state FROM perception.expectation WHERE id = %s", (wait[0],)).fetchone() == (
        "cancelled",
    )
    assert missed_check(conn, LATER).raised == () and alarms(conn) == []
    erase(conn, blobs, yes)
    assert world(conn) == before
    conn.execute(
        "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s WHERE id = %s",
        (NOW, NOW + CONFIG.expire_after, asked[0]),
    )
    no = reply(conn, blobs, asked[0], "no")
    assert head(conn, matter)[0] == "ordered" and edge_row(conn, claim)[2] == "rejected"
    done = missed_check(conn, MISS + timedelta(hours=1))  # nothing holds the alarm any more: it fires
    assert done.held == () and [(a[1], a[3]) for a in alarms(conn)] == [(wait[0], "open")]
    erase(conn, blobs, no)


@pytest.mark.parametrize(
    ("lines", "kind", "sender", "auth"),
    [
        # a lure: the real order delivered, from an unanchored sender: no line awaits it, it cancels nothing
        (["Your order was delivered this morning."], "delivered", "orders@lumen-oak.example", None),
        # a spoofed sender: the shop's From with no aligned pass the user's server found (`unaligned`)
        (["Your order was cancelled."], "cancelled", "orders@lumen-oak.example", "unaligned"),
        # a look-alike of the shop the matter already heard from (one edit of its domain)
        (["Your order was cancelled."], "cancelled", "orders@lumenoak.example", None),
    ],
)
def test_a_lure_or_a_spoofed_claim_never_gets_the_wait_question_and_holds_no_alarm(
    conn: psycopg.Connection, blobs: BlobStore, lines: list[str], kind: str, sender: str, auth: str | None
) -> None:
    """A1's W8-3 ruling 2, its limit: lures, injected and spoofed lines keep W8-1's treatment (no question
    about an unanchored outside claim). A claimed step no line of the state awaits that does not cancel the
    matter (the real order "delivered", skipping its shipment) is no claim that ends a wait; a sender the
    user's server found unaligned, or a look-alike of a sender the matter already heard from, is in doubt.
    None is asked, and the shipment's alarm fires when its grace runs out."""
    from tests.test_perception_copass import joins
    from tests.test_perception_copass import run as run_mail
    from tests.test_perception_party_address import mail

    matter, claim = shop_says(conn, blobs, lines, kind, sender=sender, auth=auth)
    if sender != "orders@lumen-oak.example":  # the shop the look-alike imitates wrote to the matter before
        real = mail("<real@lumen-oak.example>", "orders@lumen-oak.example", ["Thanks for your order."],
                    "2026-11-13T10:00:00Z")  # fmt: skip
        run_mail(
            conn,
            blobs,
            real,
            joins(matter, ("s1", "waiting_note")),
            cards=[Card(str(matter), "matter.purchase")],
        )
    assert conn.execute(
        "SELECT applied FROM perception.matter_state WHERE edge_id = %s", (claim,)
    ).fetchone() == (False,)
    assert [q for q, k in released(conn) if k == "confirm_step"] == []
    done = missed_check(conn, MISS)
    assert done.held == () and len(done.raised) == 1
