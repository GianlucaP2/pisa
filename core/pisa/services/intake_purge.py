"""What Pisa read from a source is kept short, and goes when the source is disconnected.

Nightly (`purge`, run by the worker after the 03:30 prune), one rule for every source:
- an item's text is set to NULL when its `purge_at` has passed (30 days after it was recorded at the latest):
  its chunks' `text`, its `structured` facts, and its events' `quote`, `when_expr` and `basis`. The rows
  stay, with their ids, times and authors: what is left holds no content, so the audit can still count;
- a storyline's structured data lives as long as the storyline: its `label` (the subject it opened with) and
  its events' `keys` and `counterparty` go 30 days after it closed (done or cancelled). An event of no
  storyline loses `keys` and `counterparty` with its item's text;
- the mail adapter's own text (a message's `body`, `snippet`, `subject`, sender name and
  `intake_gist`) goes 30 days after it was
  fetched, and so does a task's reason's and an assertion's `quote`, except the owner's own (`source =
  'owner'`: a correction is his instruction, not text read from a source);
- a thing's keys (`entity_key`) stay while a task linked to it is open and go 30 days after the last such
  task closed (a thing with no task: 30 days after it was made);
- tasks are never touched.

On a disconnect (`purge_derived(conn, source)`, inside the disconnect's transaction): everything derived from
that source goes, whatever its age; tasks stay, and lose only the link to the thing that went. What the owner
said about it (`source = 'owner'`) stays.
"""

from datetime import datetime
from typing import LiteralString

from psycopg import AsyncConnection

from pisa.domain import retention as rules
from pisa.logging import get_logger

_log = get_logger("pisa.intake_purge")

# A task is open while it is not closed and its state (when the machine set one) is not an end.
_OPEN: LiteralString = "t.status = 'open' AND coalesce(t.state, 'open') IN ('open', 'waiting', 'snoozed')"


async def _blank(conn: AsyncConnection, sql: LiteralString, params: tuple[object, ...]) -> int:
    """An UPDATE that nulls text, in batches: `sql` selects `ctid`s with a %s limit last."""
    total = 0
    while True:
        cur = await conn.execute(sql, (*params, rules.BATCH))
        total += cur.rowcount
        if cur.rowcount < rules.BATCH:
            return total


async def purge_text(conn: AsyncConnection, moment: datetime) -> dict[str, int]:
    """Null the text of the items past their `purge_at`, and the mail adapter's own text older than
    `ITEM_TEXT_KEPT`. Returns the rows changed per table."""
    cut = moment - rules.ITEM_TEXT_KEPT
    matter_cut = moment - rules.MATTER_DATA_KEPT_AFTER_CLOSE
    counts = {
        "source_chunk": await _blank(
            conn,
            "UPDATE source_chunk SET text = NULL WHERE ctid IN (SELECT c.ctid FROM source_chunk c "
            "JOIN source_item i ON i.id = c.item_id WHERE i.purge_at < %s AND c.text IS NOT NULL LIMIT %s)",
            (moment,),
        ),
        "source_item": await _blank(
            conn,
            "UPDATE source_item SET structured = NULL WHERE ctid IN (SELECT ctid FROM source_item "
            "WHERE purge_at < %s AND structured IS NOT NULL LIMIT %s)",
            (moment,),
        ),
        "item_event": await _blank(
            conn,
            "UPDATE item_event SET quote = NULL, when_expr = NULL, basis = NULL WHERE ctid IN (SELECT e.ctid "
            "FROM item_event e JOIN source_item i ON i.id = e.item_id WHERE i.purge_at < %s "
            "AND (e.quote IS NOT NULL OR e.when_expr IS NOT NULL OR e.basis IS NOT NULL) LIMIT %s)",
            (moment,),
        ),
        # the keys and the counterparty are structured matter data: an event of a storyline keeps them while
        # the storyline lives and loses them `MATTER_DATA_KEPT_AFTER_CLOSE` after it closed (done or
        # cancelled, at its `updated_at`: the time the replay last wrote its state); an event of no storyline
        # has no matter whose life could keep them, so they go with the mail's text
        "item_event_matter": await _blank(
            conn,
            "UPDATE item_event SET keys = NULL, counterparty = NULL WHERE ctid IN (SELECT e.ctid "
            "FROM item_event e JOIN source_item i ON i.id = e.item_id "
            "LEFT JOIN storyline s ON s.id = coalesce(e.storyline_id, (SELECT se.storyline_id "
            "FROM storyline_event se WHERE se.event_id = e.id LIMIT 1)) "
            "WHERE (e.keys IS NOT NULL OR e.counterparty IS NOT NULL) AND CASE WHEN s.id IS NULL "
            "THEN i.purge_at < %s ELSE s.state IN ('done', 'cancelled') AND s.updated_at < %s END LIMIT %s)",
            (moment, matter_cut),
        ),
        # a storyline's label is the subject its opening item came with, kept for the storyline's life; the
        # readers say the playbook's own word once it is cleared (`domain.cards.storyline_label`)
        "storyline": await _blank(
            conn,
            "UPDATE storyline SET label = NULL WHERE ctid IN (SELECT s.ctid FROM storyline s "
            "WHERE s.label IS NOT NULL AND s.state IN ('done', 'cancelled') AND s.updated_at < %s LIMIT %s)",
            (matter_cut,),
        ),
        "email_messages": await _blank(
            conn,
            # the snippet is the body's first words: mail text too (never NULL: blank)
            # … and the old intake's gist, its retelling (E1)
            "UPDATE email_messages SET body = NULL, snippet = '', subject = '', from_name = NULL, "
            "intake_gist = NULL WHERE ctid IN (SELECT ctid FROM email_messages WHERE fetched_at < %s "
            "AND (body IS NOT NULL OR snippet <> '' OR subject <> '' OR from_name IS NOT NULL "
            "OR intake_gist IS NOT NULL) LIMIT %s)",
            (cut,),
        ),
        "task_evidence": await _blank(
            conn,
            "UPDATE task_evidence SET quote = NULL WHERE ctid IN (SELECT ctid FROM task_evidence "
            "WHERE created_at < %s AND quote IS NOT NULL LIMIT %s)",
            (cut,),
        ),
        # the owner's own rows (a correction) carry no source text and are his until he erases them
        "assertion": await _blank(
            conn,
            "UPDATE assertion SET quote = NULL WHERE ctid IN (SELECT ctid FROM assertion "
            "WHERE recorded_at < %s AND quote IS NOT NULL AND source <> 'owner' LIMIT %s)",
            (cut,),
        ),
    }
    counts["item_event"] += counts.pop("item_event_matter")  # one table, two rules: one count
    return counts


async def purge_keys(conn: AsyncConnection, moment: datetime) -> int:
    """Delete the keys of the things nothing open needs: no open task is linked, and the last linked task
    closed (or, with none, the thing was made) more than `MAIL_KEYS_KEPT_AFTER_CLOSE` ago."""
    cut = moment - rules.MAIL_KEYS_KEPT_AFTER_CLOSE
    cur = await conn.execute(
        "DELETE FROM entity_key WHERE entity_id IN (SELECT e.id FROM entity e "  # noqa: S608
        f"WHERE NOT EXISTS (SELECT 1 FROM tasks t WHERE t.entity_id = e.id AND {_OPEN}) "
        "AND coalesce((SELECT max(coalesce(t.done_at, t.deleted_at, t.updated_at)) FROM tasks t "
        "WHERE t.entity_id = e.id), e.created_at) < %s)",
        (cut,),
    )
    return cur.rowcount


async def purge(conn: AsyncConnection, moment: datetime) -> dict[str, int]:
    """The nightly purge: the text, then the keys."""
    counts = await purge_text(conn, moment)
    counts["entity_key"] = await purge_keys(conn, moment)
    _log.info("intake_purged", **counts)
    return counts


# What a source's own adapter keeps beside the items, as (table, WHERE): the mail adapter learns the owner's
# aliases from his sent mail and keeps its threads. A source with no entry has no extras.
EXTRAS: dict[str, tuple[tuple[LiteralString, LiteralString], ...]] = {
    "mail": (("email_threads", "true"), ("owner_identity", "true")),
}


async def purge_derived(conn: AsyncConnection, source: str) -> dict[str, int]:
    """Delete everything read from `source`, whatever its age (the source's own rows, such as the mail
    messages, go with the caller's own delete). Tasks stay. The owner's rows (`source = 'owner'`) stay."""
    counts: dict[str, int] = {}
    # a task's reasons are read from items: those of this source's events go; the task stays
    counts["task_evidence"] = (
        await conn.execute(
            "DELETE FROM task_evidence te WHERE te.event_id IN (SELECT e.id FROM item_event e "
            "JOIN source_item i ON i.id = e.item_id WHERE i.source = %(s)s) "
            "OR te.message_id IN (SELECT i.id::text FROM source_item i WHERE i.source = %(s)s)",
            {"s": source},
        )
    ).rowcount
    # the storylines learned from it go (their events and their log with them), then its items (their chunks
    # and events with them), then what the graph learned from it
    steps: tuple[tuple[LiteralString, LiteralString], ...] = (
        ("storyline", "source = %s"),
        ("source_item", "source = %s"),
        ("assertion", "source = %s"),
        ("life_edge", "source = %s"),
        ("entity", "source = %s"),  # its keys go with it; a task's link to it is cleared
        ("orgs", "source = %s"),
    )
    for table, where in steps:
        sql: LiteralString = f"DELETE FROM {table} WHERE {where}"  # noqa: S608
        counts[table] = (await conn.execute(sql, (source,))).rowcount
    for table, where in EXTRAS.get(source, ()):
        sql = f"DELETE FROM {table} WHERE {where}"  # noqa: S608
        counts[table] = (await conn.execute(sql)).rowcount
    return counts
