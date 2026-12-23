"""They delete, Pisa never does. Their deletion by family and age: `preview` counts what would go, `start`
records the signed deletion and runs it in the background (the phone never waits on it), once the API has
checked the phone's signature (`device` challenge, op `erase`, the target `<family>:<YYYY-MM-DD>`, like
shortening `messages_retention`). `job` reads its state and counts (no second signature for a retry).

one job at a time (a lock held for the whole job), keyset batches, a table finished only when
nothing still qualifies, counts that survive a resume. The preview counts what the delete
removes, the rows that cascade from them ("with their children") and an email-sourced gift idea too; the
cutoff is the date's first instant in the zone Pisa follows (`owner_context`), never later than the moment
they asked (tomorrow: all of it, today's too) and never a date after tomorrow; a guard row (a cap's, a
dedupe's) is never newer than the family's rule allows (`rules.at`).

Only the API's `/v1/data/erase` starts a deletion: no conversation tool, night job or outside text
imports it (a test checks the importers); the 15-minute maintenance only resumes one they signed
(`run_pending`). Logs carry the family, the date and counts, never content.
"""

import asyncio
import contextlib
import json
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, LiteralString
from zoneinfo import ZoneInfo

import psycopg
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.catalog.graph import GraphTypes
from pisa.domain import erase as rules
from pisa.domain import retention as retention_rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.infra import locks as lock_ids
from pisa.logging import get_logger
from pisa.perception.store import erase as perception_erase
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.grade import Corroboration
from pisa.services import mail_hold, retention

# app_meta: the off-site copy's last upload (written by the backup recipe, docs-site/self-hosting.md)
OFFSITE_KEY = "offsite_backup_at"
# an email-sourced gift idea goes with its email (the note): the notes the `mail` family takes with it
_MAIL_NOTES: LiteralString = (
    "FROM person_notes n WHERE n.source = 'email' AND NOT EXISTS "
    "(SELECT 1 FROM email_messages m WHERE m.id = split_part(n.source_ref, '#', 1) "
    "AND NOT coalesce(({mail}), false))"
)
# a waiting-for or a proposed promise Pisa read from a mail lives as long as its mail row
# (their own confirmed promise is theirs: it stays)
_MAIL_INTENTIONS: LiteralString = (
    "FROM intentions i WHERE i.source IN ('sent_mail', 'received_mail') AND (i.kind = 'waiting_for' OR "
    "i.state = 'proposed') AND NOT EXISTS (SELECT 1 FROM email_messages m WHERE m.id = i.source_ref "
    "AND NOT coalesce(({mail}), false))"
)
# what a mail batch arriving while the erase runs leaves (E1's residual): the mail's own rows, dated by the
# mail, swept again in the erase's last transaction ...
_ARRIVING = ("email_messages", "email_threads", "email_correspondents")
# ... and the items of mail older than the date but stored after the moment they asked (the part takes items
# by when they were stored): Pisa's copy of a mail goes with the mail. `%s` twice: the mail's cutoff
_MAIL_ITEMS: LiteralString = (
    "SELECT m.* FROM source_item m WHERE m.source = 'mail' AND m.occurred_at < %s AND m.recorded_at >= %s"
)
_log = get_logger("pisa.erase")


@dataclass(frozen=True)
class Perception:
    """What the erase reaches perception's store with: the graph's types and the corroboration rule (the
    regrade and the replay after an erase), and the blob store (a blob no part names loses its key). Built
    once by the runtime; without it, a family whose parts include perception's refuses while the store holds
    rows (`PerceptionNotWired`) rather than skip them."""

    types: GraphTypes
    rule: Corroboration
    blobs: BlobStore


def _older(part: rules.Part) -> LiteralString:
    """The part's clause; a conversation message also keeps the safe rule (a live row cites it)."""
    if part.table == "messages":
        return retention.GOING
    return f"({part.older}) AND ({part.where})" if part.where else part.older


def _family(family: str) -> tuple[rules.Part, ...]:
    parts = rules.FAMILIES.get(family)  # type: ignore[call-overload]
    if parts is None:
        raise PisaError(
            "validation_failed",
            f"There is no family {family!r} to delete.",
            "Pick one of: " + ", ".join(rules.FAMILIES),
        )
    return parts


def _mail_part() -> rules.Part:
    return next(p for p in rules.FAMILIES["mail"] if p.table == "email_messages")


def check(before: date, tz: str, now: datetime) -> None:
    """A day after tomorrow in their zone is refused (400); tomorrow means all of it, up to now."""
    if rules.future(before, tz, now):
        raise PisaError(
            "validation_failed",
            f"{before.isoformat()} is after tomorrow: only what is older than a day that came can go "
            "(tomorrow: all of it, today's too).",
            "Pick tomorrow or an earlier day",
        )


# --- the catalog: primary keys and the children that cascade ------------------------------------------------


async def _key(conn: AsyncConnection, table: str) -> list[str]:
    """The table's primary key columns ([] when it has none: the row's ctid then)."""
    rows = await (
        await conn.execute(
            "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
            "AND a.attnum = ANY (i.indkey) WHERE i.indrelid = %s::regclass AND i.indisprimary "
            "ORDER BY array_position(i.indkey::int2[], a.attnum)",
            (table,),
        )
    ).fetchall()
    return [str(r[0]) for r in rows]


async def _cascades(conn: AsyncConnection, table: str) -> list[tuple[str, list[str], list[str]]]:
    """(child, its columns, the parent's columns) of each foreign key to `table` with ON DELETE CASCADE."""
    rows = await (
        await conn.execute(
            "SELECT c.conrelid::regclass::text, "
            "(SELECT array_agg(a.attname ORDER BY k.n) FROM unnest(c.conkey) WITH ORDINALITY k(num, n) "
            " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num), "
            "(SELECT array_agg(a.attname ORDER BY k.n) FROM unnest(c.confkey) WITH ORDINALITY k(num, n) "
            " JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num) "
            "FROM pg_constraint c WHERE c.contype = 'f' AND c.confdeltype = 'c' "
            "AND c.confrelid = %s::regclass AND c.conrelid <> c.confrelid ORDER BY 1",
            (table,),
        )
    ).fetchall()
    return [(str(r[0]), list(r[1]), list(r[2])) for r in rows]


def _cols(alias: str, columns: list[str]) -> sql.Composable:
    return sql.SQL("({})").format(sql.SQL(", ").join(sql.Identifier(alias, c) for c in columns))


async def _children(
    conn: AsyncConnection, table: str, rows: sql.Composable, params: tuple[Any, ...], depth: int = 0
) -> dict[str, int]:
    """How many rows cascade (at any depth) from `table`'s rows that `rows` selects (`SELECT m.* FROM table
    m WHERE ...`), per child table."""
    out: dict[str, int] = {}
    if depth > 6:
        return out
    for child, columns, parent_columns in await _cascades(conn, table):
        alias = f"c{depth}"
        picked = sql.SQL(
            "SELECT {alias}.* FROM {child} {alias} WHERE {mine} IN (SELECT {theirs} FROM ({rows}) p)"
        ).format(
            alias=sql.Identifier(alias),
            child=sql.Identifier(child),
            mine=_cols(alias, columns),
            theirs=sql.SQL(", ").join(sql.Identifier("p", c) for c in parent_columns),
            rows=rows,
        )
        row = await (
            await conn.execute(sql.SQL("SELECT count(*) FROM ({}) x").format(picked), params)
        ).fetchone()
        n = int(row[0]) if row else 0
        if n:
            out[child] = out.get(child, 0) + n
            for grandchild, m in (await _children(conn, child, picked, params, depth + 1)).items():
                out[grandchild] = out.get(grandchild, 0) + m
    return out


def _selected(part: rules.Part) -> sql.Composable:
    return sql.SQL("SELECT m.* FROM {} m WHERE {}").format(sql.Identifier(part.table), sql.SQL(_older(part)))


# --- perception: the provenance parts -------------------------------------------------------------------


def _sync_url(conn: AsyncConnection) -> str:
    """A connection string for a synchronous connection to the same database (perception's store is sync)."""
    return make_conninfo(conn.info.dsn, password=conn.info.password or None)


@contextmanager
def _perception_locked(sync: psycopg.Connection) -> Iterator[None]:
    """The PERCEPTION advisory lock for the run: the live loop's writes (an item's store, the hour, the night,
    an answer) and this erase never interleave: a mail being erased is not read into the store meanwhile."""
    sync.execute("SELECT pg_advisory_lock(%s)", (lock_ids.PERCEPTION,))
    try:
        yield
    finally:
        sync.execute("SELECT pg_advisory_unlock(%s)", (lock_ids.PERCEPTION,))


async def _perception_present(conn: AsyncConnection) -> bool:
    row = await (await conn.execute("SELECT to_regclass('perception.observation') IS NOT NULL")).fetchone()
    return bool(row and row[0])


def _cut(part: rules.Provenance, before: date, tz: str, now: datetime) -> datetime:
    cut = rules.at(part, before, tz, now)
    assert isinstance(cut, datetime)  # a provenance part counts in instants, never in days
    return cut


def _everything(cut: datetime, now: datetime) -> bool:
    """The cutoff is "all of it, up to now" (tomorrow in their zone), not a day: the part's `at` is never
    later than the moment they asked, so only this is equal to it."""
    return cut >= now + rules.ASKED


async def _perception_count(
    conn: AsyncConnection,
    part: rules.Provenance,
    before: date,
    tz: str,
    now: datetime,
    kit: Perception | None,
) -> dict[str, int]:
    """Per perception table, the rows the erase would remove (the erase itself, rolled back)."""
    if not await _perception_present(conn):
        return {}
    cut = _cut(part, before, tz, now)
    since = None if _everything(cut, now) else cut
    if kit is None:  # not wired: the observations alone (the derived rows are known only by erasing)
        row = await (
            await conn.execute(
                "SELECT count(*) FROM perception.observation WHERE (%s::text[] IS NULL OR sense = ANY(%s)) "
                "AND (%s::timestamptz IS NULL OR t_captured < %s)",
                (part.senses and list(part.senses), part.senses and list(part.senses), since, since),
            )
        ).fetchone()
        return {"observation": int(row[0])} if row and row[0] else {}
    url = _sync_url(conn)

    def work() -> dict[str, int]:
        with psycopg.connect(url, autocommit=True) as sync, _perception_locked(sync):
            return perception_erase.count(
                sync,
                senses=part.senses,
                channel=None,
                before=since,
                types=kit.types,
                rule=kit.rule,
                blobs=kit.blobs,
            )

    return await asyncio.to_thread(work)


async def _perception_delete(
    conn: AsyncConnection,
    part: rules.Provenance,
    before: date,
    tz: str,
    now: datetime,
    tables: dict[str, int],
    children: dict[str, int],
    erase_id: uuid.UUID | None,
    kit: Perception | None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Erase perception's observations of the part's senses before the cutoff, and what rests on them
    alone, in batches (`retention_rules.BATCH`, at most the eraser's), each in its own transaction on a
    synchronous connection, and the job's counts written in that same transaction: a batch is counted if
    and only if it went. "All of it, up to now" with `journal` also empties the journal."""
    if not await _perception_present(conn):
        return tables, children
    cut = _cut(part, before, tz, now)
    everything = _everything(cut, now)
    if kit is None:
        left = await _perception_count(conn, part, before, tz, now, None)
        if left:
            raise PerceptionNotWired("perception")
        return tables, children
    url = _sync_url(conn)

    def work() -> tuple[dict[str, int], dict[str, int]]:
        gone_tables, gone_children = dict(tables), dict(children)

        def inside(done: perception_erase.Erased) -> None:
            for table, n in done.rows.items():
                if table == "observation":
                    gone_tables["perception.observation"] = gone_tables.get("perception.observation", 0) + n
                else:
                    key = f"perception.{table}"
                    gone_children[key] = gone_children.get(key, 0) + n
            if erase_id is not None:
                sync.execute(
                    "UPDATE erase_jobs SET tables = %s, children = %s WHERE id = %s",
                    (Jsonb(gone_tables), Jsonb(gone_children), erase_id),
                )

        with psycopg.connect(url, autocommit=True) as sync, _perception_locked(sync):
            batch = min(retention_rules.BATCH, perception_erase.BATCH)
            if everything and part.journal:
                perception_erase.erase_all(
                    sync, types=kit.types, rule=kit.rule, blobs=kit.blobs, batch=batch, inside=inside
                )
            else:
                perception_erase.sweep(
                    sync, senses=part.senses, channel=None, before=None if everything else cut,
                    types=kit.types, rule=kit.rule, blobs=kit.blobs, batch=batch, inside=inside,
                )  # fmt: skip
        return gone_tables, gone_children

    return await asyncio.to_thread(work)


# --- preview and delete -------------------------------------------------------------------------------------


async def count(
    conn: AsyncConnection,
    family: str,
    before: date,
    tz: str,
    now: datetime | None = None,
    *,
    perception: Perception | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Per table, how many rows `delete` would remove now; and the rows that go with them (cascading
    children, an email-sourced gift idea), per table."""
    now = now or datetime.now(UTC)
    tables: dict[str, int] = {}
    children: dict[str, int] = {}
    for part in _family(family):
        params = (rules.at(part, before, tz, now),)
        row = await (
            await conn.execute(sql.SQL("SELECT count(*) FROM ({}) x").format(_selected(part)), params)
        ).fetchone()
        tables[part.table] = int(row[0]) if row else 0
        for child, n in (await _children(conn, part.table, _selected(part), params)).items():
            children[child] = children.get(child, 0) + n
    if family == "mail":
        mail = _mail_part()
        notes = sql.SQL(_MAIL_NOTES.replace("{mail}", mail.older))
        row = await (
            await conn.execute(
                sql.SQL("SELECT count(*) {}").format(notes), (rules.at(mail, before, tz, now),)
            )
        ).fetchone()
        children["person_notes"] = int(row[0]) if row else 0
        mine = sql.SQL(_MAIL_INTENTIONS.replace("{mail}", mail.older))
        row = await (
            await conn.execute(sql.SQL("SELECT count(*) {}").format(mine), (rules.at(mail, before, tz, now),))
        ).fetchone()
        children["intentions"] = int(row[0]) if row else 0
        cut = rules.at(mail, before, tz, now)
        late = sql.SQL(_MAIL_ITEMS)
        row = await (
            await conn.execute(sql.SQL("SELECT count(*) FROM ({}) x").format(late), (cut, cut))
        ).fetchone()
        tables["source_item"] += int(row[0]) if row else 0
        children = _add(children, await _children(conn, "source_item", late, (cut, cut)))
    for provenance in rules.PROVENANCE.get(family, ()):  # type: ignore[call-overload]
        counted = await _perception_count(conn, provenance, before, tz, now, perception)
        if counted.get("observation"):
            tables["perception.observation"] = counted.pop("observation")
        counted.pop("observation", None)
        for table, n in counted.items():
            children[f"perception.{table}"] = n
    return tables, children


Progress = Callable[[dict[str, int], dict[str, int]], Awaitable[None]]
PASSES = 20  # sweeps of one table before the job gives up (rows that keep qualifying: someone keeps writing)


class EraseIncomplete(Exception):
    """A table whose rows kept qualifying after every sweep (the job fails with this class)."""


class PerceptionNotWired(EraseIncomplete):
    """Perception's store holds rows this erase reaches and this process has no eraser for them: the job is
    left for a process that has one (like a connection that went), never failed and never skipped."""


def _batch(part: rules.Part, columns: list[str], after: bool) -> sql.Composed:
    """A keyset batch: the next keys after the last one, in key order, locked so the
    children's count and the delete see the same rows. Returns each row's address, then its key."""
    keyed = columns != ["ctid"]
    key = sql.SQL(", ").join(sql.Identifier("m", c) for c in columns) if keyed else sql.SQL("m.ctid")
    shown = key if keyed else sql.SQL("m.ctid::text")
    last = sql.SQL(", ").join(sql.Placeholder() for _ in columns) if keyed else sql.SQL("%s::tid")
    return sql.SQL(
        "SELECT m.ctid::text, {shown} FROM {t} m WHERE ({w}){after} ORDER BY {key} LIMIT %s FOR UPDATE OF m"
    ).format(
        shown=shown,
        t=sql.Identifier(part.table),
        w=sql.SQL(_older(part)),
        after=sql.SQL(" AND ({}) > ({})").format(key, last) if after else sql.SQL(""),
        key=key,
    )


async def _left(conn: AsyncConnection, part: rules.Part, params: tuple[Any, ...]) -> int:
    """How many rows still qualify (a table is finished only when this is 0)."""
    row = await (
        await conn.execute(sql.SQL("SELECT count(*) FROM ({}) x").format(_selected(part)), params)
    ).fetchone()
    return int(row[0]) if row else 0


def _add(into: dict[str, int], more: dict[str, int]) -> dict[str, int]:
    out = dict(into)
    for name, n in more.items():
        out[name] = out.get(name, 0) + n
    return out


def _mail_cut(before: date, tz: str, now: datetime) -> datetime:
    """The instant the mail family's own rows go before (`m.sent_at < %s`)."""
    cut = rules.at(_mail_part(), before, tz, now)
    assert isinstance(cut, datetime)  # the mail's own rows count in instants
    return cut


async def _note_floor_day(
    conn: AsyncConnection,
    before: date,
    tz: str,
    now: datetime,
    chosen: sql.Composable,
    params: tuple[Any, ...],
) -> None:
    """Of the `email_messages` rows `chosen` selects, about to go, the ids sent on the day the erase's cutoff
    falls inside: a date with no time can't be compared with it (`mail_hold.Floor`)."""
    day = mail_hold.day_inside(_mail_cut(before, tz, now), tz)
    if day is None:
        return
    query = sql.SQL("SELECT x.id FROM ({}) x WHERE x.sent_at >= %s").format(chosen)
    rows = await (await conn.execute(query, (*params, rules.cutoff(day, tz)))).fetchall()
    await mail_hold.note_day(conn, day, [str(r[0]) for r in rows])


async def _arrived(
    conn: AsyncConnection,
    before: date,
    tz: str,
    now: datetime,
    tables: dict[str, int],
    children: dict[str, int],
) -> tuple[dict[str, int], dict[str, int]]:
    """The mail family's re-check, in the erase's last transaction: a mail batch the sync stored while the
    erase ran (between perception's step and the mail rows, or after their sweep) goes too. A re-check, not a
    lock shared with the sync: the items of a batch stored before the job got its turn are dated after the
    moment they asked, so no lock would take them. The intake reads none of it meanwhile
    (`services.intake`)."""
    for part in _family("mail"):
        if part.table not in _ARRIVING:
            continue
        params = (rules.at(part, before, tz, now),)
        children = _add(children, await _children(conn, part.table, _selected(part), params))
        if part.table == "email_messages":
            await _note_floor_day(conn, before, tz, now, _selected(part), params)
        cur = await conn.execute(
            sql.SQL("DELETE FROM {} m WHERE {}").format(sql.Identifier(part.table), sql.SQL(_older(part))),
            params,
        )
        tables = _add(tables, {part.table: max(cur.rowcount, 0)})
    cut = rules.at(_mail_part(), before, tz, now)
    late = sql.SQL(_MAIL_ITEMS)
    children = _add(children, await _children(conn, "source_item", late, (cut, cut)))
    cur = await conn.execute(
        sql.SQL("DELETE FROM source_item WHERE id IN (SELECT x.id FROM ({}) x)").format(late), (cut, cut)
    )
    return _add(tables, {"source_item": max(cur.rowcount, 0)}), children


async def delete(
    conn: AsyncConnection,
    family: str,
    before: date,
    tz: str,
    now: datetime | None = None,
    progress: Progress | None = None,
    *,
    tables: dict[str, int] | None = None,
    children: dict[str, int] | None = None,
    erase_id: uuid.UUID | None = None,
    perception: Perception | None = None,
    finish: Progress | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Delete the family's rows older than `before`, in keyset batches (`retention_rules.BATCH`), until what
    still qualifies counts 0. `tables`/`children`: what a resumed job already took; each
    batch adds to them and `progress` writes them in the batch's own transaction. Per table, how many went
    in all; and the rows that went with them. `finish` marks the job done, in the last transaction."""
    now = now or datetime.now(UTC)
    tables, children = dict(tables or {}), dict(children or {})
    # derived copies first: if perception's step fails for good, the mail is kept and the job fails, never the
    # reverse (a family's own rows gone while pisa's copies of them stand). A resume repeats the step, which
    # finds nothing left to take once it went through.
    for provenance in rules.PROVENANCE.get(family, ()):  # type: ignore[call-overload]
        tables, children = await _perception_delete(
            conn, provenance, before, tz, now, tables, children, erase_id, perception
        )
    for part in _family(family):
        params = (rules.at(part, before, tz, now),)
        columns = await _key(conn, part.table) or ["ctid"]
        tables.setdefault(part.table, 0)
        for _ in range(PASSES):
            last: tuple[Any, ...] | None = None
            while True:  # one sweep, keyset: never the same rows twice
                async with conn.transaction():
                    rows = await (
                        await conn.execute(
                            _batch(part, columns, last is not None),
                            (*params, *(last or ()), retention_rules.BATCH),
                        )
                    ).fetchall()
                    if not rows:
                        break
                    last = tuple(rows[-1][1:])
                    tids = [str(r[0]) for r in rows]
                    chosen = sql.SQL("SELECT m.* FROM {} m WHERE m.ctid = ANY (%s::text[]::tid[])").format(
                        sql.Identifier(part.table)
                    )
                    taken = await _children(conn, part.table, chosen, (tids,))
                    if part.table == "email_messages":
                        await _note_floor_day(conn, before, tz, now, chosen, (tids,))
                    if part.table == "mailed_invites":  # their events stay foreign once the UIDs go
                        await conn.execute(
                            "UPDATE calendar_events SET mailed = true WHERE ical_uid IN "
                            "(SELECT uid FROM mailed_invites WHERE ctid = ANY (%s::text[]::tid[]))",
                            (tids,),
                        )
                    # their own deletion is the one that may remove an intention (its trigger)
                    await conn.execute("SELECT set_config('pisa.erase', 'on', true)")
                    cur = await conn.execute(
                        sql.SQL("DELETE FROM {} WHERE ctid = ANY (%s::text[]::tid[])").format(
                            sql.Identifier(part.table)
                        ),
                        (tids,),
                    )
                    went = _add(tables, {part.table: max(cur.rowcount, 0)})
                    with_them = _add(children, taken)
                    if progress is not None:  # counted with the delete: both commit or neither
                        await progress(went, with_them)
                tables, children = went, with_them
            if not await _left(conn, part, params):
                break
        else:
            raise EraseIncomplete(part.table)
    async with conn.transaction():
        if family == "mail":
            # no batch is stored between this re-check and the job being done: the sync's writes wait for
            # this transaction, and one already being written is waited for here, then taken
            await conn.execute("LOCK TABLE email_messages IN SHARE ROW EXCLUSIVE MODE")
            tables, children = await _arrived(conn, before, tz, now, tables, children)
            # the note: an email-sourced gift idea lives as long as its email row
            cur = await conn.execute(
                sql.SQL("DELETE {}").format(sql.SQL(_MAIL_NOTES.replace("{mail}", "false")))
            )
            children = _add(children, {"person_notes": max(cur.rowcount, 0)})
            await conn.execute("SELECT set_config('pisa.erase', 'on', true)")  # their own deletion
            cur = await conn.execute(
                sql.SQL("DELETE {}").format(sql.SQL(_MAIL_INTENTIONS.replace("{mail}", "false")))
            )
            children = _add(children, {"intentions": max(cur.rowcount, 0)})
            if progress is not None:
                await progress(tables, children)
            # the sync never copies back what went (`mail_hold.floor`): the same instant as `m.sent_at < %s`
            await mail_hold.raise_floor(conn, _mail_cut(before, tz, now), tz)
        if finish is not None:
            await finish(tables, children)
    return tables, children


async def kept(conn: AsyncConnection) -> dict[str, int]:
    """The rows kept per family (the Sunday card's cost of keeping). The planner's
    estimates (`pg_class.reltuples`, `pg_stat_user_tables.n_live_tup` before the first ANALYZE), never a
    count(*) over every table."""
    tables = [p.table for parts in rules.FAMILIES.values() for p in parts]
    rows = await (
        await conn.execute(
            "SELECT c.relname, CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint "
            "ELSE coalesce(s.n_live_tup, 0) END FROM pg_class c "
            "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
            "WHERE c.relkind = 'r' AND c.relnamespace = 'public'::regnamespace AND c.relname = ANY (%s)",
            (tables,),
        )
    ).fetchall()
    estimate = {str(name): max(int(n), 0) for name, n in rows}
    kept_here = {
        family: sum(estimate.get(p.table, 0) for p in parts) for family, parts in rules.FAMILIES.items()
    }
    row = await (  # perception's observations (its store is its own schema)
        await conn.execute(
            "SELECT CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint ELSE coalesce(s.n_live_tup, 0) END "
            "FROM pg_class c LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
            "WHERE c.relkind = 'r' AND c.relname = 'observation' AND c.relnamespace = "
            "to_regnamespace('perception')"
        )
    ).fetchone()
    for family in rules.PROVENANCE:
        if not rules.FAMILIES[family]:  # a family with no table of its own: perception's observations
            kept_here[family] = max(int(row[0]), 0) if row else 0
    return kept_here


async def store_size(conn: AsyncConnection) -> int:
    row = await (await conn.execute("SELECT pg_database_size(current_database())")).fetchone()
    return int(row[0]) if row else 0


async def offsite_backup_at(conn: AsyncConnection) -> datetime | None:
    """When the off-site copy last reached its bucket: the backup job records it (app_meta) after each
    upload (docs-site/self-hosting.md); none while there is no backup job."""
    row = await (await conn.execute("SELECT value FROM app_meta WHERE key = %s", (OFFSITE_KEY,))).fetchone()
    if row is None:
        return None
    try:  # a JSON string (an older script wrote the bare text: still read)
        value = json.loads(str(row[0]))
    except ValueError:
        value = str(row[0])
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _total(tables: dict[str, int], children: dict[str, int]) -> int:
    return sum(tables.values()) + sum(children.values())


# --- the job: one at a time, resumable, never stuck ---------------------------------------------------------

# one deletion at a time, whichever process runs it (the API, the 15-minute maintenance): a
# session lock held for the whole job, so jobs queue
LOCK: LiteralString = "SELECT pg_advisory_lock(hashtext('pisa:erase'))"
TRY_LOCK: LiteralString = "SELECT pg_try_advisory_lock(hashtext('pisa:erase'))"
UNLOCK: LiteralString = "SELECT pg_advisory_unlock(hashtext('pisa:erase'))"


async def _unlock(conn: AsyncConnection) -> None:
    """The lock given back before its connection closes: a closed connection's lock is freed only once its
    server process has exited, a moment later, and the next job (or the next API start) could find it held.
    Called whether or not the lock was taken (a cancel can land as it is granted): unlocking a lock not held
    changes nothing."""
    if not conn.broken and not conn.closed:
        with contextlib.suppress(psycopg.Error):  # a connection that can't answer: the lock goes with it
            await conn.execute(UNLOCK)


LISTED = 20  # GET /v1/data/erase: their latest jobs


def _progress(conn: AsyncConnection, erase_id: uuid.UUID) -> Progress:
    """Writes a batch's counts, in the batch's own transaction."""

    async def write(tables: dict[str, int], children: dict[str, int]) -> None:
        await conn.execute(
            "UPDATE erase_jobs SET tables = %s, children = %s WHERE id = %s",
            (Jsonb(tables), Jsonb(children), erase_id),
        )

    return write


async def _work(
    conn: AsyncConnection,
    erase_id: uuid.UUID,
    clock: Callable[[], datetime],
    perception: Perception | None = None,
) -> None:
    """One job, the lock held: counted (the first time), deleted from where it stopped, done."""
    job = await (
        await conn.cursor(row_factory=dict_row).execute(
            "SELECT family, before, tz, device_id, created_at, count, tables, children FROM erase_jobs "
            "WHERE id = %s AND state IN ('queued', 'running')",
            (erase_id,),
        )
    ).fetchone()
    if job is None:
        return  # done (or failed) meanwhile
    now = job["created_at"]  # the guards and month cutoffs of the moment they asked
    if perception is None:  # before any table of the family goes: a family never goes in part
        for part in rules.PROVENANCE.get(job["family"], ()):  # type: ignore[call-overload]
            if await _perception_count(conn, part, job["before"], job["tz"], now, None):
                raise PerceptionNotWired("perception")  # stays queued/running for the worker's resume
    total = job["count"]
    if total is None:  # the count runs inside the job, not before the 202
        total = _total(
            *await count(conn, job["family"], job["before"], job["tz"], now, perception=perception)
        )
    await conn.execute("UPDATE erase_jobs SET state = 'running', count = %s WHERE id = %s", (total, erase_id))

    async def finish(tables: dict[str, int], children: dict[str, int]) -> None:
        await conn.execute(
            "UPDATE erase_jobs SET state = 'done', tables = %s, children = %s, finished_at = %s "
            "WHERE id = %s",
            (Jsonb(tables), Jsonb(children), clock(), erase_id),
        )

    tables, children = await delete(
        conn,
        job["family"],
        job["before"],
        job["tz"],
        now,
        _progress(conn, erase_id),
        tables=job["tables"],
        children=job["children"],
        erase_id=erase_id,
        perception=perception,
        finish=finish,
    )
    _log.info(
        "erased",
        family=job["family"],
        before=job["before"].isoformat(),
        count=_total(tables, children),
        device_id=str(job["device_id"]) if job["device_id"] else None,
        erase_id=str(erase_id),
    )


# SQLSTATE classes a resume outlives: the connection (08), a deadlock or serialization (40), the server going
# down (57P01-57P03). The job stays `running`; the 15-minute resume picks it up, no second signature
_TRANSIENT = ("08", "40", "57P01", "57P02", "57P03")


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, PerceptionNotWired):
        return True  # a process with the eraser finishes it
    if state := getattr(exc, "sqlstate", None):
        return str(state).startswith(_TRANSIENT)
    return isinstance(exc, (psycopg.OperationalError, ConnectionError))


async def _failed(
    conninfo: str, erase_id: uuid.UUID, exc: BaseException, clock: Callable[[], datetime]
) -> None:
    """Item 4: whatever raised, the job is `failed` with the exception's class (never its text);
    a transient database error leaves it for the resume."""
    if _transient(exc):
        _log.warning("erase_interrupted", erase_id=str(erase_id), reason=type(exc).__name__)
        return
    _log.error("erase_failed", erase_id=str(erase_id), reason=type(exc).__name__)
    try:
        async with await AsyncConnection.connect(conninfo, autocommit=True) as conn:
            await conn.execute(
                "UPDATE erase_jobs SET state = 'failed', failure = %s, finished_at = %s "
                "WHERE id = %s AND state IN ('queued', 'running')",
                (type(exc).__name__, clock(), erase_id),
            )
    except Exception as again:  # the database itself is gone: the 15-minute resume finds it running
        _log.error("erase_failed_unrecorded", erase_id=str(erase_id), reason=type(again).__name__)


async def run(
    conninfo: str,
    erase_id: uuid.UUID,
    clock: Callable[[], datetime],
    *,
    perception: Perception | None = None,
) -> None:
    """The API's job: waits its turn on the lock (a connection of its own; the lock given back), runs.
    Cancelled (shutdown), it stays `queued`/`running` for `run_pending`."""
    try:
        async with await AsyncConnection.connect(conninfo, autocommit=True) as conn:
            try:
                await conn.execute(LOCK)
                await _work(conn, erase_id, clock, perception)
            finally:
                await _unlock(conn)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await _failed(conninfo, erase_id, exc, clock)


async def run_pending(
    conninfo: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    *,
    perception: Perception | None = None,
) -> int:
    """Every queued or interrupted job, oldest first, unless another process holds the lock (it runs them).
    The API's start and the 15-minute maintenance call it. Returns how many it ran."""
    ran = 0
    async with await AsyncConnection.connect(conninfo, autocommit=True) as conn:
        try:
            got = await (await conn.execute(TRY_LOCK)).fetchone()
            if not (got and got[0]):
                return 0
            rows = await (
                await conn.execute(
                    "SELECT id FROM erase_jobs WHERE state IN ('queued', 'running') ORDER BY created_at, id"
                )
            ).fetchall()
            for (erase_id,) in rows:
                try:
                    await _work(conn, erase_id, clock, perception)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await _failed(conninfo, erase_id, exc, clock)
                    if conn.broken:
                        break
                ran += 1
        finally:
            await _unlock(conn)
    return ran


def _view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "erase_id": str(row["id"]),
        "family": row["family"],
        "before": row["before"].isoformat(),
        "state": row["state"],
        "count": row["count"],
        "erased": _total(row["tables"], row["children"]),
        "tables": row["tables"],
        "children": row["children"],
        "failure": row["failure"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    }


_COLUMNS: LiteralString = (
    "id, family, before, state, count, tables, children, failure, created_at, finished_at"
)


class EraseService:
    """Their deletions: the preview, the signed delete as a background job (`erase_jobs`), its state."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        owner: Owner,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        perception: Perception | None = None,
    ) -> None:
        self._perception = perception
        self._pool = pool
        self._owner = owner  # the zone Pisa follows (owner_context), not the start-up default
        self._clock = clock
        self._running: set[asyncio.Task[Any]] = set()

    @property
    def _conninfo(self) -> str:
        return str(self._pool.conninfo)

    async def preview(self, family: str, before: date) -> dict[str, Any]:
        _family(family)
        tz, now = self._owner.tz, self._clock()
        check(before, tz, now)
        async with self._pool.connection() as conn:
            tables, children = await count(conn, family, before, tz, now, perception=self._perception)
        return {
            "family": family,
            "before": before.isoformat(),
            "count": _total(tables, children),
            "tables": tables,
            "children": children,
        }

    async def start(self, family: str, before: date, *, device_id: uuid.UUID | None = None) -> dict[str, Any]:
        """Their deletion, already signed (the API's guard): recorded `queued` and answered at once
        (the count runs inside the job). The same family and day while one is queued or running: that
        job, not a second."""
        _family(family)
        tz, now = self._owner.tz, self._clock()
        check(before, tz, now)
        async with self._pool.connection() as conn:
            for _ in range(3):  # the live one may finish between the conflict and the read
                row = await (
                    await conn.execute(
                        "INSERT INTO erase_jobs (id, family, before, tz, state, device_id, created_at) "
                        "VALUES (%s, %s, %s, %s, 'queued', %s, %s) "
                        "ON CONFLICT (family, before) WHERE state IN ('queued', 'running') "
                        "DO NOTHING RETURNING id",
                        (uuid.uuid4(), family, before, tz, device_id, now),
                    )
                ).fetchone()
                if row is not None:
                    self._spawn(run(self._conninfo, row[0], self._clock, perception=self._perception))
                    return await self.job(row[0])
                live = await (
                    await conn.execute(
                        "SELECT id FROM erase_jobs WHERE family = %s AND before = %s AND "
                        "state IN ('queued', 'running')",
                        (family, before),
                    )
                ).fetchone()
                if live is not None:
                    return await self.job(live[0])
        raise PisaError("internal", "That deletion is changing right now.", "Try again in a moment")

    async def turn_off_and_delete(
        self, off: Callable[[], Awaitable[Any]], *, device_id: uuid.UUID | None = None
    ) -> dict[str, Any]:
        """The second button of the off sheet (design 2, 4.1; D7): `off` is the state change (the live loop's
        own, in one transaction: perception stops reading, nothing it holds is touched), then the signed erase
        of the family `perception`, everything up to now (tomorrow in their zone), as a job like any erase.
        The route signs both (`perception_off`, and `erase` with the target `perception:<day>`). If `off`
        raises, nothing is erased and no job is recorded. Called again, it is the same job while one runs."""
        await off()
        today = self._clock().astimezone(ZoneInfo(self._owner.tz)).date()
        return await self.start("perception", today + timedelta(days=1), device_id=device_id)

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(work)
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def resume(self) -> None:
        """At start (and every 15 minutes in the maintenance): a queued or interrupted job runs again, from
        where it stopped."""
        self._spawn(run_pending(self._conninfo, self._clock, perception=self._perception))

    async def settled(self) -> None:
        """Waits for the jobs this process runs (tests; the shutdown cancels them instead)."""
        while self._running:
            await asyncio.gather(*self._running, return_exceptions=True)

    async def close(self) -> None:
        """Item 4: at shutdown the jobs are cancelled and left for the resume; never waited on."""
        for task in self._running:
            task.cancel()
        if self._running:
            await asyncio.gather(*self._running, return_exceptions=True)

    async def job(self, erase_id: uuid.UUID) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            row = await (
                await conn.cursor(row_factory=dict_row).execute(
                    "SELECT " + _COLUMNS + " FROM erase_jobs WHERE id = %s",  # noqa: S608 (a constant)
                    (erase_id,),
                )
            ).fetchone()
        if row is None:
            raise PisaError("not_found", "There is no such deletion.", "Use the erase_id the delete returned")
        return _view(row)

    async def jobs(self) -> list[dict[str, Any]]:
        """Their latest jobs, newest first (a phone that lost the 202 finds its job)."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.cursor(row_factory=dict_row).execute(
                    "SELECT " + _COLUMNS + " FROM erase_jobs ORDER BY created_at DESC, id LIMIT %s",  # noqa: S608
                    (LISTED,),
                )
            ).fetchall()
        return [_view(r) for r in rows]
