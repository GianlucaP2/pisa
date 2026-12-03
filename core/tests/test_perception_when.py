"""Stated times (`pisa.perception.when`, spec 4.2 V10): code resolves a `when` pointer's words through the
product's ICU path (`pisa.domain.when`), or a record's field by structure, against the capture time and the
user's zone, or keeps the words. Pure: the span's own language, every language agreeing when there is no
tag, a field in its record's zone, the stored form and when two times disagree, and which kinds schedule
their time. The replay's guard (`when_time_or_key_changed`) on resolved periods. On a real store: the
support keeps the period, the event gets its `when` facet, "yesterday" in a chat is valid yesterday and
sorts before the mail that came first, a scheduled time keeps the observation's valid time, words ICU cannot
read stay words, a calendar row's move is a reschedule, and a booking mail and its calendar row that
disagree on the time are one contradiction (and agree when only the words differ)."""

import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from pisa.perception import when
from pisa.perception.store import replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.migrate import migrate
from pisa.perception.tools.prompt import Card
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh
from tests.test_perception_copass import TYPES, candidates, fieldmap_run, mail, run, step, words_of
from tests.test_perception_replay import APPOINTMENT, event, outcomes

ROME = "Europe/Rome"
CAPTURED = datetime(2026, 11, 6, 10, 0, tzinfo=UTC)


def at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# -- pure: words -------------------------------------------------------------------------------------------


def test_words_resolve_in_the_span_s_language_against_the_capture_and_the_user_s_zone() -> None:
    got = when.from_words("Thu 12 Nov, 10:30", lang="en", captured=CAPTURED, zone=ROME, direction="forward")
    assert got == when.Stated(at("2026-11-12T09:30:00Z"), at("2026-11-12T09:30:00Z"), "instant")
    assert got is not None and got.canonical() == "2026-11-12T09:30:00Z"
    day = when.from_words("yesterday", lang="en", captured=CAPTURED, zone=ROME, direction="back")
    assert day is not None and day.precision == "day"
    assert day.canonical() == "2026-11-04T23:00:00Z/2026-11-05T23:00:00Z"  # the user's day, in UTC


def test_with_no_language_tag_every_language_that_reads_the_words_must_agree() -> None:
    def read(text: str) -> when.Stated | None:
        return when.from_words(text, lang=None, captured=CAPTURED, zone=ROME, direction="forward")

    assert read("ieri") is not None  # the day before, in Italian and in Romanian alike
    assert read("mar 17 nov, 15:00") == when.Stated(
        at("2026-11-17T14:00:00Z"), at("2026-11-17T14:00:00Z"), "instant"
    )  # Italian "mar" is Tuesday beside a month, never March
    assert read("3/4") is None  # March or April by region: the words decide nothing


def test_untagged_words_are_read_first_in_the_user_s_language_english_and_the_store_s() -> None:
    assert when.known_languages("it", ("de", "en", "it-IT")) == ("it", "en", "de", "it-IT")
    assert when.known_languages(None) == ("en",) and when.known_languages("", ("de",)) == ("en", "de")

    def read(text: str, known: tuple[str, ...]) -> when.Stated | None:
        return when.from_words(
            text, lang=None, captured=CAPTURED, zone=ROME, direction="forward", known=known
        )

    # the user's Italian reads a day-month date: English alone cannot, and every language together disagrees
    april = when.Stated(at("2027-04-02T22:00:00Z"), at("2027-04-03T22:00:00Z"), "day")
    assert read("3/4", ("it", "en")) == april
    assert read("3/4", ("en",)) is None
    # an American reading among the known languages: the known languages disagree, and the words stay words
    assert read("3/4", ("it", "en-US")) is None
    # nothing known reads it: every other language is tried, and they agree
    assert read("ieri", ("en", "de")) is not None
    # a known language that reads it decides, and the rest are never tried
    assert read("Mi 25.11., 08:15", ("it", "en", "de")) == when.Stated(
        at("2026-11-25T07:15:00Z"), at("2026-11-25T07:15:00Z"), "instant"
    )


def test_a_read_in_the_known_languages_builds_only_their_tables() -> None:
    """v0.1.7's lazy order (A1's ruling 7): a process that meets only the known languages never builds the
    other ICU languages' tables (about 6 s and 240 MB together); a miss in all of them does. Fresh processes,
    so no other test's tables count."""
    script = (
        "from datetime import UTC, datetime\n"
        "from pisa.perception import when\n"
        "from pisa.domain import when as dates\n"
        "at = datetime(2026, 11, 6, 10, 0, tzinfo=UTC)\n"
        "read = lambda t: when.from_words(t, lang=None, captured=at, zone='Europe/Rome', direction='forward',"
        " known=('it', 'en', 'de'))\n"
        "assert read('mar 17 nov, 15:00') is not None and read('Mi 25.11., 08:15') is not None\n"
        "print(dates.tables_built())\n"
        "read('by Friday')\n"
        "print(dates.tables_built())\n"
    )
    out = subprocess.run(  # noqa: S603 (this interpreter, a fixed script)
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    ).stdout
    known, after_miss = (int(x) for x in out.split())
    assert known == 3  # it, en, de: nothing else
    assert after_miss > 100  # words no known language reads: every language is tried


def test_words_the_reader_cannot_read_whole_stay_words() -> None:
    for text in ("by Friday", "soon", "end of the month", ""):
        assert when.from_words(text, lang="en", captured=CAPTURED, zone=ROME, direction="forward") is None


# -- pure: fields ------------------------------------------------------------------------------------------


def test_a_field_is_read_by_structure_in_the_record_s_own_zone() -> None:
    wall = when.from_field("2026-11-20T10:30:00", zone=ROME)
    assert wall is not None and wall.canonical() == "2026-11-20T09:30:00Z"
    offset = when.from_field("2026-11-20T10:30:00+01:00", zone="UTC")
    assert offset == wall
    day = when.from_field("2026-11-20", zone=ROME)
    assert day is not None and day.precision == "day" and day.end - day.start == timedelta(days=1)
    assert when.from_field("tomorrow", zone=ROME) is None
    assert when.from_field(42, zone=ROME) is None
    assert when.from_field("2026-03-29T02:30:00", zone=ROME) is None  # the hour the clocks skip
    record = {"id": "p1", "media_type": when.JSCALENDAR, "json": {"start": "x", "timeZone": "Europe/Rome"}}
    assert when.record_zone(record) == ROME
    assert when.record_zone({**record, "media_type": "application/json"}) is None
    assert when.record_zone({**record, "json": {"timeZone": "Not/AZone"}}) is None


def test_two_times_disagree_only_when_their_periods_do_not_meet() -> None:
    instant, other = "2026-11-12T09:30:00Z", "2026-11-13T09:30:00Z"
    day = "2026-11-11T23:00:00Z/2026-11-12T23:00:00Z"
    assert when.disjoint(instant, instant) is False
    assert when.disjoint(instant, other) is True
    assert when.disjoint(instant, day) is False and when.disjoint(day, instant) is False
    assert when.disjoint(other, day) is True
    assert when.disjoint(day, "2026-11-12T23:00:00Z/2026-11-13T23:00:00Z") is True  # two days back to back
    assert when.disjoint(instant, "thu 12 nov") is None  # words: no period to compare
    assert when.disjoint(instant, "2026-11-12T09:30:13Z") is False  # stated to the minute, a record's seconds


def test_a_kind_schedules_its_time_when_a_playbook_rule_tracks_it() -> None:
    assert "appointment" in when.schedules(TYPES)
    assert "delivered" not in when.schedules(TYPES) and "order_placed" not in when.schedules(TYPES)
    assert when.direction_of("appointment", TYPES) == "forward"
    assert when.direction_of("delivered", TYPES) == "back"
    assert when.direction_of(None, TYPES) == "forward"


# -- pure: the replay's guard ------------------------------------------------------------------------------

DAY17 = (at("2026-11-17T14:00:00Z"), at("2026-11-17T14:00:00Z"))
DAY18 = (at("2026-11-18T08:30:00Z"), at("2026-11-18T08:30:00Z"))


def timed(kind: str, n: int, period: tuple[datetime, datetime] | None, words: bytes, **kw: Any) -> Any:
    return replace(event(kind, n, "corroborated", when=words, **kw), when_at=period)


def test_a_move_is_told_from_a_restatement_by_the_resolved_time_not_the_words() -> None:
    book = timed("appointment", 0, DAY17, b"a" * 32, relation="opens")
    same = timed("appointment", 1, DAY17, b"b" * 32)  # other words, the same time: the calendar's row
    moved = timed("appointment", 2, DAY18, b"c" * 32)
    assert [o[0] for o in outcomes(APPOINTMENT, [book, same])] == ["applied", "again"]
    assert outcomes(APPOINTMENT, [book, same, moved])[2] == ("applied", "booked", "rescheduled")
    back = timed("appointment", 3, DAY18, b"d" * 32)  # the move restated in other words
    assert outcomes(APPOINTMENT, [book, moved, back])[2][0] == "again"


def test_an_opening_statement_never_moves_the_time() -> None:
    book = timed("appointment", 0, DAY17, b"a" * 32, relation="opens")
    other = timed("appointment", 1, DAY18, b"c" * 32, relation="opens")  # disagrees: a contradiction
    assert outcomes(APPOINTMENT, [book, other])[1] == ("again", "booked", "booked")


def test_words_count_only_where_neither_side_resolved() -> None:
    book = timed("appointment", 0, None, b"a" * 32)
    moved_words = timed("appointment", 1, None, b"b" * 32)
    assert outcomes(APPOINTMENT, [book, moved_words])[1][0] == "applied"
    resolved = timed("appointment", 1, DAY18, b"b" * 32)  # one side resolved, the other not: unknown
    assert outcomes(APPOINTMENT, [book, resolved])[1][0] == "again"


def test_the_same_step_from_another_source_gives_the_matter_its_time() -> None:
    book = timed("appointment", 0, None, b"a" * 32)  # the mail's words did not resolve
    row = timed("appointment", 1, DAY17, b"r" * 32, relation="opens")  # the calendar row's field did
    moved = timed("appointment", 2, DAY18, b"c" * 32)
    kept = timed("appointment", 2, DAY17, b"c" * 32)
    assert outcomes(APPOINTMENT, [book, row, moved])[2][0] == "applied"
    assert outcomes(APPOINTMENT, [book, row, kept])[2][0] == "again"


# -- the store ---------------------------------------------------------------------------------------------


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_when"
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


def opening(kind: str, segment: str, matter: str, **event: Any) -> list[dict[str, Any]]:
    return [
        step(
            "n1",
            "graph.create_node",
            type=f"matter.{matter}",
            evidence=[{"segment": segment, "slot": "kind"}],
        ),
        step(
            "n2",
            "graph.create_node",
            type=f"event.{kind}",
            evidence=[{"segment": segment}],
            attrs={"relation": "opens"},
            **event,
        ),
        step(
            "n3",
            "graph.create_edge",
            **{"from": "$n2", "to": "$n1", "type": "part_of", "evidence": [{"segment": segment}]},
        ),
    ]


def joining(matter: UUID, kind: str, segment: str, relation: str, **event: Any) -> list[dict[str, Any]]:
    return [
        step(
            "n1",
            "graph.create_node",
            type=f"event.{kind}",
            evidence=[{"segment": segment}],
            attrs={"relation": relation},
            **event,
        ),
        step(
            "n2",
            "graph.create_edge",
            **{"from": "$n1", "to": str(matter), "type": "part_of", "evidence": [{"segment": segment}]},
        ),
    ]


def time_words(text: str, segment: str, needle: str) -> dict[str, Any]:
    pointer = words_of(text, segment, needle)
    del pointer["slot"]
    return pointer


def event_row(conn: psycopg.Connection, node: UUID) -> tuple[Any, ...]:
    """(lower(valid), the `when` support's period, its precision, the `when` facet's stored value)"""
    row = conn.execute(
        "SELECT lower(n.valid), s.when_valid, s.when_precision, (SELECT value_norm FROM perception.facet f "
        "WHERE f.node_id = n.id AND f.name = 'when' AND upper_inf(f.sys)) FROM perception.node n "
        "LEFT JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = n.id AND s.slot = 'when' "
        "WHERE n.id = %s",
        (node,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_yesterday_in_a_chat_is_valid_yesterday_and_sorts_before_the_mail(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    order = mail("<o1@lumen-oak.example>", "Your order LO-48213 is confirmed.", when="2026-11-12T08:00:00Z")
    made = run(conn, blobs, order, opening("order_placed", "s1", "purchase"))
    text = "I ordered a brass desk lamp from Lumen & Oak yesterday."
    turn = mail("<c1@chat.example>", text, author="owner", sense="chat", when="2026-11-13T07:02:11Z")
    chat = run(
        conn,
        blobs,
        turn,
        joining(made["n1"], "order_placed", "s1", "advances", when=time_words(text, "s1", "yesterday")),
        cards=[Card(str(made["n1"]), "matter.purchase")],
    )
    valid, period, precision, stored = event_row(conn, chat["n1"])
    assert precision == "day" and period.lower == at("2026-11-11T23:00:00Z")  # 12 Nov, the user's day
    assert valid == at("2026-11-11T23:00:00Z") and stored == "2026-11-11T23:00:00Z/2026-11-12T23:00:00Z"
    ordered = [e.event_id for e in sorted(replay.load(conn, made["n1"]), key=lambda e: e.order)]
    assert ordered == [chat["n1"], made["n2"]]  # said a day later, it happened first


def test_a_scheduled_time_keeps_the_observation_s_valid_time(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    text = "Your appointment is booked for Thu 12 Nov, 10:30."
    booked = mail("<b1@physio.example>", text, when="2026-11-06T10:00:00Z")
    made = run(
        conn,
        blobs,
        booked,
        opening("appointment", "s1", "appointment", when=time_words(text, "s1", "Thu 12 Nov, 10:30")),
    )
    valid, period, precision, stored = event_row(conn, made["n2"])
    assert valid == at("2026-11-06T10:00:00Z")  # the booking was made then; its time is what it states
    assert precision == "instant" and period.lower == period.upper == at("2026-11-12T09:30:00Z")
    assert stored == "2026-11-12T09:30:00Z"
    (e,) = replay.load(conn, made["n1"])
    assert e.when_at == (at("2026-11-12T09:30:00Z"), at("2026-11-12T09:30:00Z"))


def test_words_the_reader_cannot_resolve_stay_words(conn: psycopg.Connection, blobs: BlobStore) -> None:
    text = "Your appointment is at the end of the month."
    booked = mail("<b2@physio.example>", text, when="2026-11-06T10:00:00Z")
    made = run(
        conn,
        blobs,
        booked,
        opening("appointment", "s1", "appointment", when=time_words(text, "s1", "the end of the month")),
    )
    valid, period, precision, stored = event_row(conn, made["n2"])
    assert (valid, period, precision, stored) == (at("2026-11-06T10:00:00Z"), None, None, None)
    quote = conn.execute(
        "SELECT quote FROM perception.support WHERE target_id = %s AND slot = 'when'", (made["n2"],)
    ).fetchone()
    assert quote == ("the end of the month",)


def test_a_calendar_row_states_its_time_in_its_own_zone_and_its_move_is_a_reschedule(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    fieldmap_run(conn, blobs, fresh("c_calendar_event"), [])
    fieldmap_run(conn, blobs, fresh("c_calendar_update"), candidates(conn))
    rows = conn.execute(
        "SELECT f.value_norm FROM perception.facet f JOIN perception.node n ON n.id = f.node_id "
        "WHERE n.class = 'event' AND f.name = 'when' AND upper_inf(f.sys) ORDER BY f.value_norm"
    ).fetchall()
    assert [r[0] for r in rows] == ["2026-11-20T09:30:00Z", "2026-11-21T08:00:00Z"]  # Rome, from timeZone
    found = conn.execute("SELECT id FROM perception.node WHERE type = 'matter.appointment'").fetchone()
    assert found is not None
    matter = found[0]
    head = conn.execute("SELECT state FROM perception.matter_head WHERE matter_id = %s", (matter,)).fetchone()
    assert head == ("rescheduled",)


def booking_against_calendar(conn: psycopg.Connection, blobs: BlobStore, words: str) -> list[tuple[Any, ...]]:
    """A venue's booking mail, then the calendar row of the same booking (20 Nov, 10:30 in Rome) joined to its
    matter as the same opening step; the open contradictions after it."""
    text = f"Your appointment is booked for {words}."
    booked = mail("<b3@physio.example>", text, when="2026-11-10T08:00:00Z")
    made = run(
        conn, blobs, booked, opening("appointment", "s1", "appointment", when=time_words(text, "s1", words))
    )
    row = fresh("c_calendar_event")
    run(
        conn,
        blobs,
        row,
        joining(made["n1"], "appointment", "s1", "opens", when={"segment": "s1"}),
        cards=[Card(str(made["n1"]), "matter.appointment")],
        actor="code",
    )
    outcome = conn.execute(
        "SELECT reasons[1] FROM perception.matter_state WHERE matter_id = %s ORDER BY seq", (made["n1"],)
    ).fetchall()
    assert [o[0] for o in outcome] == ["applied", "again"]  # one step, seen twice
    return conn.execute(
        "SELECT scope, slot FROM perception.surprise WHERE kind = 'contradiction' AND state = 'open'"
    ).fetchall()


def test_a_booking_mail_and_its_calendar_row_disagreeing_on_the_time_are_one_contradiction(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    assert booking_against_calendar(conn, blobs, "Thu 19 Nov, 10:30") == [("event", "when")]


def test_the_same_time_in_other_words_is_no_contradiction(conn: psycopg.Connection, blobs: BlobStore) -> None:
    assert booking_against_calendar(conn, blobs, "Fri 20 Nov, 10:30") == []
