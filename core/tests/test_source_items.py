"""The source layer's kernel: items and chunks stored once, a source named by shape, text that goes at 30
days at the latest, an adapter that gives structure only, the owner's corrections that no purge and no
disconnect take, and the erase families that split the table between them. Synthetic data only."""

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest

from pisa.domain.errors import PisaError
from pisa.ports.sources import Changes, RawItem, Segment, SourceAdapter
from pisa.services import corrections, erase, intake_purge, source_items
from tests.mail_world import rows, with_conn

AT = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


class PaperMail:
    """A source that is not Gmail: a stack of letters, one segment each. It names itself, cuts nothing by
    words, and never says whom to trust."""

    name = "paper_mail"

    async def changes(self, cursor: str | None) -> Changes:
        return Changes((), (), "0")

    def segments(self, raw: RawItem) -> Sequence[Segment]:
        return [Segment(str(raw.payload), "counterpart", "new")]

    def structured(self, raw: RawItem) -> dict[str, object] | None:
        return {"stamp": "2026-11-18"}

    async def purge(self, refs: Sequence[str]) -> int:
        return len(refs)


def test_a_source_is_named_by_its_shape_only() -> None:
    assert source_items.check_source("paper_mail") == "paper_mail"
    for bad in ("Mail", "mail ", "1mail", "m", "a" * 33, "mail-box", ""):
        with pytest.raises(PisaError):
            source_items.check_source(bad)


def test_text_goes_at_thirty_days_at_the_latest() -> None:
    assert source_items.purge_at_for(AT) == AT + timedelta(days=30)
    assert source_items.purge_at_for(AT, AT + timedelta(days=7)) == AT + timedelta(
        days=7
    )  # a source may keep less
    assert source_items.purge_at_for(AT, AT + timedelta(days=90)) == AT + timedelta(days=30)  # never more


def test_the_chunker_and_the_mail_cut_are_one_chunk_for_each_span() -> None:
    segs = source_items.mail_segments(
        new_text="Thanks, noted.", quoted="> the older line", owner_authored=False
    )
    assert segs == [
        Segment("Thanks, noted.", "counterpart", "new"),
        Segment("> the older line", "unknown", "quoted"),
    ]
    mine = source_items.mail_segments(new_text="Sent.", quoted="", owner_authored=True)
    assert mine == [Segment("Sent.", "owner", "new")]
    # a mail with no cut text is cut as the v2 rules cut its body
    plain = source_items.mail_segments(
        new_text=None, quoted=None, owner_authored=False, body="Hello.\n\n> old"
    )
    assert [(s.text, s.origin) for s in plain] == [("Hello.", "new")]
    chunks = source_items.chunk_segments([*segs, Segment("  ", "unknown", "quoted")])
    assert [(c.idx, c.seg, c.author, c.origin) for c in chunks] == [
        (0, 0, "counterpart", "new"),
        (1, 1, "unknown", "quoted"),
    ]


def test_an_adapter_gives_structure_and_the_kernel_stores_it(db) -> None:  # type: ignore[no-untyped-def]
    adapter = PaperMail()
    assert isinstance(adapter, SourceAdapter)
    raw = RawItem("letter-1", "stack-1", None, AT, "Your parcel is at the depot.")

    async def work(conn: Any) -> tuple[str, bool]:
        first = await source_items.store_raw(conn, adapter, raw, trust="known")
        again, made = await source_items.store_item(
            conn,
            source="paper_mail",
            ref="letter-1",
            occurred_at=AT,
            segments=[Segment("x", "unknown", "new")],
        )
        assert again == first and not made  # once: the chunks are not written a second time
        return first, made

    first, _ = with_conn(db, work)
    assert rows(db, "SELECT source, thread_ref, trust, structured, chunker, read_at FROM source_item") == [
        ("paper_mail", "stack-1", "known", {"stamp": "2026-11-18"}, source_items.ONE_PER_SPAN, None)
    ]
    assert rows(
        db, "SELECT idx, author, origin, text FROM source_chunk WHERE item_id = %s", uuid.UUID(first)
    ) == [(0, "counterpart", "new", "Your parcel is at the depot.")]
    purge_at = rows(db, "SELECT purge_at - recorded_at FROM source_item")[0][0]
    assert purge_at == timedelta(days=30)
    with pytest.raises(PisaError):  # the kernel validates the name, and the trust
        with_conn(db, lambda c: source_items.store_item(c, source="Paper", ref="r", occurred_at=AT))
    with pytest.raises(PisaError):
        with_conn(
            db,
            lambda c: source_items.store_item(c, source="paper_mail", ref="r2", occurred_at=AT, trust="sure"),
        )


def test_a_chat_turn_is_one_item_for_all_its_events(db) -> None:  # type: ignore[no-untyped-def]
    async def work(conn: Any) -> tuple[str, str]:
        a = await source_items.store_chat_turn(conn, turn="turn-1", words="Ho già spedito", now=AT)
        b = await source_items.store_chat_turn(conn, turn="turn-1", words="Ho già spedito", now=AT)
        return a, b

    a, b = with_conn(db, work)
    assert a == b
    assert rows(db, "SELECT count(*) FROM source_chunk") == [(1,)]
    assert rows(db, "SELECT trust, read_at, purge_at - recorded_at FROM source_item") == [
        ("owner", AT, timedelta(days=30))
    ]


# --- the owner's corrections ---------------------------------------------------------------------------------  # noqa: E501


def _correct(db: psycopg.Connection, subject: str, reason: str, at: datetime, **more: Any) -> str:
    return with_conn(
        db,
        lambda c: corrections.write(
            c, subject_kind="item_event", subject_id=subject, reason=reason, at=at, **more
        ),
    )


def test_a_correction_is_the_owners_assertion_and_a_later_one_supersedes(db) -> None:  # type: ignore[no-untyped-def]
    event = str(uuid.uuid4())
    item = str(uuid.uuid4())
    first = _correct(db, event, "not_a_task", AT, was={"kind": "request_to_owner", "playbook": "matter"},
                     item_id=item, note="this was a newsletter")  # fmt: skip
    second = _correct(
        db, event, "wrong_sender", AT + timedelta(hours=1), sender_rule=("orders", "mute"), item_id=item
    )
    got = rows(
        db,
        "SELECT id::text, provenance, source, source_ref, quote, confidence, valid_to IS NULL, "
        "superseded_by::text FROM assertion WHERE predicate = 'correction' ORDER BY recorded_at, valid_from",
    )
    assert got == [
        (first, "owner", "owner", item, None, 1.0, False, second),
        (second, "owner", "owner", item, None, 1.0, True, None),
    ]
    value = rows(db, "SELECT value FROM assertion WHERE id = %s", uuid.UUID(second))[0][0]
    assert value["sender_rule"] == {"brand": "orders", "action": "mute"} and value["reason"] == "wrong_sender"
    for bad in ({"reason": "Not A Code"}, {"reason": "ok", "note": "x" * 201}):
        with pytest.raises(PisaError):
            _correct(db, event, bad.pop("reason"), AT, **bad)
    with pytest.raises(PisaError):
        with_conn(db, lambda c: corrections.write(c, subject_kind="task", subject_id="t", reason="ok", at=AT))


def test_corrections_survive_the_purge_and_a_disconnect(db) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    old = now - timedelta(days=40)
    event, item = str(uuid.uuid4()), str(uuid.uuid4())
    made = _correct(
        db, event, "not_a_task", old, was={"kind": "order_placed"}, item_id=item, note="a note of theirs"
    )
    db.execute("UPDATE assertion SET recorded_at = %s WHERE id = %s", (old, uuid.UUID(made)))
    # what a source said, as old: its quote goes with the nightly pass; the owner's row has none to lose
    db.execute(
        "INSERT INTO assertion (subject_kind, subject_id, predicate, valid_from, recorded_at, quote, source) "
        "VALUES ('entity', 'e', 'shipped', %s, %s, 'it shipped', 'mail'), ('entity', 'e', 'told', %s, %s, "
        "'their own words', 'owner')",
        (old, old, old, old),
    )
    with_conn(db, lambda c: intake_purge.purge(c, now))
    assert rows(
        db, "SELECT source, quote FROM assertion WHERE predicate IN ('shipped', 'told') ORDER BY source"
    ) == [
        ("mail", None),
        ("owner", "their own words"),  # an owner row is not source text
    ]
    kept = rows(
        db, "SELECT value->>'note', value->'was', source_ref FROM assertion WHERE id = %s", uuid.UUID(made)
    )
    assert kept == [("a note of theirs", {"kind": "order_placed"}, item)]
    # a disconnect takes what the sources gave, and the owner's rows stay
    for source in ("mail", "calendar"):
        with_conn(db, lambda c, s=source: intake_purge.purge_derived(c, s))
    assert rows(db, "SELECT source FROM assertion ORDER BY source") == [("owner",), ("owner",)]


# --- erase: one table, two families ---------------------------------------------------------------------------  # noqa: E501


def test_erase_families_take_their_own_sources_and_the_owners_rows_apart(db, app_settings) -> None:  # type: ignore[no-untyped-def]
    old = datetime.now(UTC) - timedelta(days=400)
    for source, ref in (("mail", "m1"), ("calendar", "c1"), ("chat", "turn-1")):
        db.execute(
            "INSERT INTO source_item (source, source_ref, occurred_at, recorded_at, purge_at) VALUES (%s, %s, %s, %s, %s)",  # noqa: E501
            (source, ref, old, old, old + timedelta(days=30)),
        )
    for who in ("mail", "owner"):
        db.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, valid_from, recorded_at, source) "
            "VALUES ('entity', 'e', 'p', %s, %s, %s)",
            (old, old, who),
        )
    tomorrow = date.today() + timedelta(days=1)

    def erased(family: str) -> dict[str, int]:
        async def go() -> dict[str, int]:
            async with await psycopg.AsyncConnection.connect(
                app_settings.database_url, autocommit=True
            ) as conn:
                preview, _ = await erase.count(conn, family, tomorrow, app_settings.timezone)
                await erase.delete(conn, family, tomorrow, app_settings.timezone)
                return preview

        return asyncio.run(go())

    def left() -> list[tuple[Any, ...]]:
        return rows(
            db,
            "SELECT 'item', source FROM source_item UNION ALL SELECT 'assertion', source FROM assertion ORDER BY 1, 2",  # noqa: E501
        )

    assert erased("mail")["source_item"] == 2  # mail and calendar: not the conversation
    assert left() == [("assertion", "owner"), ("item", "chat")]  # "erase mail" keeps what the owner told Pisa
    assert erased("messages")["source_item"] == 1  # their conversations take their turns' items
    assert left() == [("assertion", "owner")]
    assert erased("learn")["assertion"] == 1  # what they told Pisa about its work goes with their own erase
    assert left() == []


def test_a_mail_is_stored_as_the_segmenter_cut_it(db) -> None:  # type: ignore[no-untyped-def]
    from pisa.domain.mail_segments import Chunk

    chunks = (
        Chunk("Subject line", "unknown", "new", subject=True),
        Chunk("Thanks, noted.", "unknown", "new"),
        Chunk("> an older line", "third_party", "quoted", source_ref="m0"),
        Chunk("-- \nAda", "unknown", "signature"),
    )
    with_conn(
        db,
        lambda c: source_items.store_mail(
            c, message_id="m1", thread_id="t", sent_at=AT, new_text="Thanks, noted.", quoted="> an older line",  # noqa: E501
            body=None, owner_authored=True, chunks=chunks,
        ),
    )  # fmt: skip
    assert rows(db, "SELECT idx, author, origin, text FROM source_chunk ORDER BY idx") == [
        (
            0,
            "owner",
            "new",
            "Thanks, noted.",
        ),  # the subject is not text of the mail; an unnamed author is the owner's
        (1, "third_party", "quoted", "> an older line"),
        (2, "unknown", "signature", "-- \nAda"),
    ]
