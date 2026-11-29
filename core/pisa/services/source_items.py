"""The source layer's store: one `source_item` for each thing a source said or changed (a mail, a chat turn, a
calendar change), its `source_chunk` rows (the text in spans of one author and one origin), and the purge's
reach over them (`services/intake_purge.py`).

Kernel rules, the same for every source:
- `source` is a name of a shape (`SOURCE_SHAPE`), never a list in the schema: a catalog names the sources
  (the catalog validates the name when it lands; until then the shape is the whole check);
- the text of an item goes at `purge_at`, which is at most `ITEM_TEXT_KEPT` after it was recorded: a source
  may keep text shorter, never longer;
- a source's adapter (`ports.sources.SourceAdapter`) gives structure only: spans with an author and an origin,
  the facts the source states in fields. Whether an item is trusted is the kernel's call, not the adapter's.

Two seams are named for what replaces them:
- `mail_segments`: the mail adapter's cut. Today it is one span for the text the sender just wrote (the v2
  quote cut, done by the connector) and one for the history under it. The mail segmenter replaces it.
- `chunk_segments`: the kernel's chunker. Today it is one chunk for each span. Sentence chunking replaces it.
"""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from pisa.domain import retention as rules
from pisa.domain.errors import PisaError
from pisa.domain.mail_segments import Chunk as MailChunk
from pisa.domain.mail_segments import cut_plain
from pisa.ports.sources import Author, Origin, RawItem, Segment, SourceAdapter

SOURCE_SHAPE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
OWNER_SOURCE = "owner"  # reserved: what the owner said about Pisa's work (a correction); no adapter has it

# what cut an item's chunks (`source_item.chunker`)
NO_CHUNKS = 0  # none written: the text, if any, is read from the adapter's own copy
COPIED = 1  # the v2 quote cut, copied by migration 0029; old rows are not cut again
ONE_PER_SPAN = 2  # `mail_segments` + `chunk_segments` as they are today (also a chat turn)

TRUSTS = ("owner", "known", "unknown", "lookalike")


def check_source(source: str) -> str:
    """The source's name, or a validation error. By shape only until the catalog names the sources."""
    if not SOURCE_SHAPE.fullmatch(source):
        raise PisaError(
            "validation_failed", "A source's name is lower case letters, digits and _.", "Fix the name"
        )
    return source


def purge_at_for(recorded_at: datetime, declared: datetime | None = None) -> datetime:
    """When the item's text goes: what the source declares, never later than `ITEM_TEXT_KEPT` after the item
    was recorded."""
    cap = recorded_at + rules.ITEM_TEXT_KEPT
    return min(declared, cap) if declared is not None else cap


@dataclass(frozen=True)
class Chunk:
    idx: int
    seg: int
    author: Author
    origin: Origin
    text: str


def chunk_segments(segments: Sequence[Segment]) -> list[Chunk]:
    """The kernel's chunker (a seam): one chunk for each span with text, numbered from 0. Spans with no text
    are left out."""
    kept = [s for s in segments if s.text.strip()]
    return [Chunk(i, i, s.author, s.origin, s.text.strip()) for i, s in enumerate(kept)]


def mail_segments(
    *, new_text: str | None, quoted: str | None, owner_authored: bool, body: str | None = None
) -> list[Segment]:
    """The mail adapter's cut (a seam): the text the sender just wrote (`new_text`, by the connector's v2
    rules; the plain `body` when it made none), then the history under it. Its author is the owner when the
    message is theirs, else the other side. Pure."""
    head = new_text if new_text is not None else (cut_plain(body).new_text if body else None)
    out: list[Segment] = []
    if head and head.strip():
        out.append(Segment(head, "owner" if owner_authored else "counterpart", "new"))
    if quoted and quoted.strip():
        out.append(Segment(quoted, "unknown", "quoted"))
    return out


def segments_of_chunks(chunks: Sequence[MailChunk], owner_authored: bool) -> list[Segment]:
    """The mail segmenter's chunks as the kernel's spans. The subject is not text of the mail; a chunk whose
    author the connector could not name (it does not know the owner's addresses) is the owner's when the
    message is theirs, else the other side's."""
    out: list[Segment] = []
    for c in chunks:
        if c.subject or not c.text.strip():
            continue
        author: Author = c.author if c.author in ("owner", "counterpart", "third_party") else "unknown"  # type: ignore[assignment]
        if author == "unknown" and c.origin == "new":
            author = "owner" if owner_authored else "counterpart"
        origin: Origin = c.origin  # type: ignore[assignment]
        out.append(Segment(c.text, author, origin))
    return out


async def store_item(
    conn: AsyncConnection,
    *,
    source: str,
    ref: str,
    thread_ref: str | None = None,
    parent_ref: str | None = None,
    occurred_at: datetime,
    recorded_at: datetime | None = None,
    declared_purge_at: datetime | None = None,
    segments: Sequence[Segment] = (),
    structured: dict[str, object] | None = None,
    trust: str = "unknown",
    chunker: int = ONE_PER_SPAN,
    read: bool = False,
) -> tuple[str, bool]:
    """The item for `(source, ref)`: its id, and whether this call made it. An item that exists is left as it
    is (its chunks are written once). Run it inside the caller's transaction."""
    check_source(source)
    if trust not in TRUSTS:
        raise PisaError("validation_failed", f"Unknown trust {trust!r}.", "Use one of the kernel's")
    when = recorded_at or datetime.now(UTC)
    row = await (
        await conn.execute(
            "INSERT INTO source_item (source, source_ref, thread_ref, parent_ref, occurred_at, recorded_at, "
            "purge_at, structured, trust, chunker, read_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (source, source_ref) DO NOTHING RETURNING id::text",
            (
                source,
                ref,
                thread_ref,
                parent_ref,
                occurred_at,
                when,
                purge_at_for(when, declared_purge_at),
                Jsonb(structured) if structured is not None else None,
                trust,
                chunker,
                when if read else None,
            ),
        )
    ).fetchone()
    if row is None:
        found = await item_id(conn, source, ref)
        assert found is not None
        return found, False
    item = row[0]
    chunks = chunk_segments(segments)
    if chunks:
        async with conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO source_chunk (item_id, idx, seg, author, origin, text) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                [(uuid.UUID(item), c.idx, c.seg, c.author, c.origin, c.text) for c in chunks],
            )
    return item, True


async def store_raw(conn: AsyncConnection, adapter: SourceAdapter, raw: RawItem, *, trust: str) -> str:
    """The item an adapter's raw item makes: its spans and its stated facts come from the adapter (pure), the
    trust from the kernel. The item's id."""
    found, _ = await store_item(
        conn,
        source=adapter.name,
        ref=raw.ref,
        thread_ref=raw.thread_ref,
        parent_ref=raw.parent_ref,
        occurred_at=raw.occurred_at,
        segments=adapter.segments(raw),
        structured=dict(s) if (s := adapter.structured(raw)) is not None else None,
        trust=trust,
    )
    return found


async def item_id(conn: AsyncConnection, source: str, ref: str) -> str | None:
    row = await (
        await conn.execute(
            "SELECT id::text FROM source_item WHERE source = %s AND source_ref = %s", (source, ref)
        )
    ).fetchone()
    return row[0] if row else None


async def store_mail(
    conn: AsyncConnection,
    *,
    message_id: str,
    thread_id: str,
    sent_at: datetime,
    new_text: str | None,
    quoted: str | None,
    body: str | None,
    owner_authored: bool,
    chunks: Sequence[MailChunk] = (),
) -> str:
    """The item for a stored mail (the mail adapter's rows stay in `email_messages`). Its id. `chunks`: what
    the mail segmenter cut; without them (a mail whose cut is not at hand) the seam `mail_segments` cuts."""
    made, _ = await store_item(
        conn,
        source="mail",
        ref=message_id,
        thread_ref=thread_id,
        occurred_at=sent_at,
        segments=segments_of_chunks(chunks, owner_authored)
        if chunks
        else mail_segments(new_text=new_text, quoted=quoted, owner_authored=owner_authored, body=body),
        trust="owner" if owner_authored else "unknown",
    )
    return made


async def store_chat_turn(conn: AsyncConnection, *, turn: str, words: str, now: datetime) -> str:
    """The item for one chat turn: one span, the owner's words. A turn that has an item (a second event in
    the same turn) shares it. Its id."""
    made, _ = await store_item(
        conn,
        source="chat",
        ref=turn,
        occurred_at=now,
        recorded_at=now,
        segments=[Segment(words, "owner", "new")],
        trust="owner",
        read=True,
    )
    return made


async def set_mail_owner(conn: AsyncConnection, message_ids: Sequence[str], owner: bool) -> None:
    """The owner confirmed (or took back) an address: the mail items it wrote are theirs (or not), and the
    text they wrote is theirs (or the other side's)."""
    if not message_ids:
        return
    to_trust, was_trust = ("owner", "unknown") if owner else ("unknown", "owner")
    author, was_author = ("owner", "counterpart") if owner else ("counterpart", "owner")
    await conn.execute(
        "UPDATE source_chunk c SET author = %s FROM source_item i "
        "WHERE c.item_id = i.id AND i.source = 'mail' "
        "AND i.source_ref = ANY(%s) AND i.trust = %s AND c.origin = 'new' AND c.author = %s",
        (author, list(message_ids), was_trust, was_author),
    )
    await conn.execute(
        "UPDATE source_item SET trust = %s WHERE source = 'mail' AND source_ref = ANY(%s) AND trust = %s",
        (to_trust, list(message_ids), was_trust),
    )


async def purge_refs(conn: AsyncConnection, source: str, refs: Sequence[str]) -> int:
    """The source deleted these: their items go (their chunks and events with them). The adapter's `purge`,
    for a source whose own rows are items only."""
    if not refs:
        return 0
    cur = await conn.execute(
        "DELETE FROM source_item WHERE source = %s AND source_ref = ANY(%s)", (source, list(refs))
    )
    return cur.rowcount


async def new_text(conn: AsyncConnection, item: str) -> str | None:
    """What the sender just wrote, from the item's chunks: the spans of origin `new`, in order. None when
    there are none, or their text has gone."""
    rows = await (
        await conn.execute(
            "SELECT text FROM source_chunk WHERE item_id = %s AND origin = 'new' AND text IS NOT NULL "
            "ORDER BY idx",
            (uuid.UUID(item),),
        )
    ).fetchall()
    return "\n".join(r[0] for r in rows) if rows else None


async def mark_read(conn: AsyncConnection, item: str, at: datetime) -> None:
    """The extraction ran on this item (the re-triage reads only what has not been)."""
    await conn.execute(
        "UPDATE source_item SET read_at = coalesce(read_at, %s) WHERE id = %s", (at, uuid.UUID(item))
    )


async def set_labels(conn: AsyncConnection, item: str, labels: Sequence[tuple[int, str, str]]) -> None:
    """What the extraction decided for each chunk it read: (idx, label, origin). The label is kept for every
    chunk; the origin is applied only as a demotion (new -> quoted or forwarded), and the author of a
    demoted chunk is then unknown. A model's word never promotes a chunk."""
    for idx, label, origin in labels:
        demote = origin in ("quoted", "forwarded")
        await conn.execute(
            "UPDATE source_chunk SET label = %s, "
            "author = CASE WHEN %s AND origin = 'new' THEN 'unknown' ELSE author END, "
            "origin = CASE WHEN %s AND origin = 'new' THEN %s ELSE origin END "
            "WHERE item_id = %s AND idx = %s",
            (label, demote, demote, origin, uuid.UUID(item), idx),
        )
