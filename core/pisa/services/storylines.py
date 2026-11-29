"""Storylines: the linker, the engine and the tasks that project from them (LIFE-GRAPH sections 2 and 4).

One item at a time (a mail, a chat turn: `source_item`), in this order:
1. `store`: its events (what the events call said, checked in code) go to `item_event`;
2. `link`: its keys go to `entity`/`entity_key` (kept only as the message wrote them), its sender to an org;
   an exact key found on an entity is a **hard** edge, the same thread a **structural** edge;
   anything softer is a `life_edge` in state `proposed` and never acts;
3. `attach`: each event joins the storyline its links point to, or opens one (only an event that may start
   a playbook does), as a `storyline_event` with the item as its evidence;
4. `recompute`: the storyline's events are replayed through the playbook (`domain/playbooks.py`), in the
   order they happened, never the order they arrived. The state, the next action and the effects are written
   as assertions (with two time axes, nothing erased); a transition the rules held back (no exact key, an
   injected message) is written as a proposed transition;
5. the tasks: a pending owner action that the playbook says is a task becomes a `tasks` row (entity, intent,
   state); what is no longer pending closes or waits, with a `task_evidence` row. Everything else is a
   proposal. `undo` reverses an event or a task change; the owner's undo stays undone;
6. `settle`: what the item changed in each storyline it touched is written to `storyline_change`, one row for
   each change (codes and ids, never text): the log the morning's diff reads. The truth stays the replay.

Retention: the quotes, keys and counterparty are on `item_event`, and the label on the storyline, where the
30-day purge reaches them; a thing's keys (`entity_key`) stay as long as a task needs them. Nothing here
reads the clock to close anything.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pisa.catalog.acts import asserts
from pisa.catalog.tiers import decide
from pisa.domain import debtor_lint, gate, linking, task_machine
from pisa.domain.gate import Key, Understood
from pisa.domain.owner import Owner
from pisa.domain.playbooks import (
    ACCEPTS,
    CATALOG,
    KEYLESS,
    START_EVENTS,
    Ev,
    Fit,
    ForeignState,
    Plan,
    Replay,
    fit,
    opens,
    outcome,
    own_state,
    plan,
    proposed,
    replay,
    task_title,
)
from pisa.domain.tasks import end_of_day
from pisa.domain.tiering import stakes_of, tier_inputs, why_forse
from pisa.logging import get_logger
from pisa.services import corrections, source_items, storyline_changes

_log = get_logger("pisa.storylines")
OPEN_DAYS = 45  # a storyline with no event this long is not a candidate for a new message
_ENTITY_KIND = {
    "order_id": "order",
    "tracking": "parcel",
    "booking_ref": "booking",
    "invoice_no": "invoice",
    "other": "other",
}
_PLAYBOOK_ENTITY = {
    "marketplace_sale": "order",
    "purchase_delivery": "order",
    "refund_support": "case",
    "booking_appointment": "appointment",
    "matter": "case",
}
LABEL_MAX = 120
SOURCE_REF_KINDS = ("order_id", "booking_ref", "invoice_no")
# the reasons of the rows that park an event on the model's own doubt: an opening one opens provisionally
PROVISIONAL: frozenset[str] = frozenset(r.reason for r in CATALOG.tiers.rows if r.provisional)
NO_OPENER = "no_opener"  # opened for an event whose own playbook's opening was not seen
NOTHING_CHANGED = "nothing_changed"  # a message of the thread that carries no event: read, it moved nothing


@dataclass(frozen=True)
class Item:
    """An item as the linker reads it. `id` is the `source_item` id (the graph's node); `ref` is the source's
    own id (a Gmail message id): the one a task's `source_ref` and the mail rows keep."""

    id: str
    source: str
    ref: str
    thread_id: str
    from_name: str | None
    from_address: str | None
    subject: str
    sent_at: datetime
    owner_authored: bool

    @property
    def brand(self) -> str:
        return linking.brand_of(self.from_address)

    @property
    def sender(self) -> str:
        return (self.from_name or self.from_address or "").strip()


@dataclass
class Outcome:
    """What one message did, for the logs and the tests: counts and ids, never text."""

    events: int = 0
    storylines: list[str] = field(default_factory=list)
    tasks_created: int = 0
    tasks_changed: int = 0
    proposals: int = 0
    risks: int = 0
    task_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OwnerContext:
    """What the engine needs to know about the owner to write his tasks."""

    names: tuple[str, ...] = ()  # display-name variants and address local parts, for the debtor lint
    tz: str = "UTC"
    italian: bool = False


@dataclass
class Touch:
    """How one item reached a storyline: the way it joined (`key` an exact key, `thread` the same thread,
    `owner` the owner's own words), the grade of that link, the item's events that joined it (event id by
    storyline event id), and whether the item opened it. What `settle` writes to the log."""

    via: str
    grade: str
    opened: bool = False
    events: dict[str, str] = field(default_factory=dict)  # storyline_event id -> item_event id
    acts: bool = False  # an event of the item was replayed here (not only shown as a proposal)


@dataclass(frozen=True)
class Effect:
    """An effect the item gave a storyline (codes: the log keeps no text)."""

    storyline_id: str
    kind: str
    key: str


async def owner_context(conn: AsyncConnection, owner: Owner) -> OwnerContext:
    """What the engine needs to know about the owner: the names his addresses and his display names give (the
    debtor lint), his zone and whether his language is Italian."""
    settings = await owner.settings(conn)
    lang = str(settings["language"])
    names: set[str] = set()
    rows = await (
        await conn.execute(
            "SELECT a.account, i.alias, i.display_name FROM connector_accounts a "
            "LEFT JOIN owner_identity i ON i.account = lower(a.account) WHERE a.connector = 'google'"
        )
    ).fetchall()
    for account, alias, display in rows:
        for address in (account, alias):
            if address and "@" in address:
                local = address.split("@", 1)[0]
                names |= {local, " ".join(local.replace(".", " ").replace("_", " ").split())}
        if display:
            names.add(display)
    return OwnerContext(
        names=tuple(sorted(n for n in names if len(n) >= 2)), tz=owner.tz, italian=lang.startswith("it")
    )


# ---- small writers -----------------------------------------------------------------------------------------


async def _edge(
    conn: AsyncConnection,
    grade: str,
    src: tuple[str, str],
    dst: tuple[str, str],
    relation: str,
    *,
    state: str = "accepted",
    reason: str | None = None,
    confidence: float | None = None,
    decided_by: str = "code",
) -> None:
    await conn.execute(
        "INSERT INTO life_edge (grade, state, src_kind, src_id, dst_kind, dst_id, relation, reason, "
        "confidence, decided_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (grade, state, src[0], src[1], dst[0], dst[1], relation, reason, confidence, decided_by),
    )


async def _assert(
    conn: AsyncConnection,
    subject: tuple[str, str],
    predicate: str,
    value: dict[str, Any],
    *,
    valid_from: datetime,
    provenance: str,
    source_ref: str | None,
    quote: str | None = None,
    confidence: float = 0.9,
) -> None:
    await conn.execute(
        "INSERT INTO assertion (subject_kind, subject_id, predicate, value, valid_from, provenance, "
        "confidence, source, source_ref, quote) VALUES (%s, %s, %s, %s, %s, %s, %s, 'mail', %s, %s)",
        (
            subject[0],
            subject[1],
            predicate,
            Jsonb(value),
            valid_from,
            provenance,
            confidence,
            source_ref,
            quote,
        ),
    )


# ---- 1. store ----------------------------------------------------------------------------------------------


async def store(conn: AsyncConnection, item: Item, found: Understood) -> list[tuple[str, gate.Event]]:
    """The item's events as `item_event` rows: (row id, event). Once per item: an item that has events is not
    stored again. Each cites the item's first chunk (the one the extraction read)."""
    row = await (
        await conn.execute("SELECT 1 FROM item_event WHERE item_id = %s LIMIT 1", (uuid.UUID(item.id),))
    ).fetchone()
    if row is not None:
        return []
    stored: list[tuple[str, gate.Event]] = []
    for ev in found.events:
        got = await (
            await conn.execute(
                "INSERT INTO item_event (item_id, kind, playbook, status, conditional, actor, debtor, "
                "counterparty, refers_to, chunk_ids, quote, keys, when_expr, occurred_at, confidence, "
                "alt_kind, basis, flags, origin, storyline_id, fulfilled_by) VALUES (%s, %s, %s, %s, %s, %s, "
                "%s, %s, (SELECT se.event_id FROM storyline_event se WHERE se.storyline_id = %s "
                "AND se.undone_at IS NULL ORDER BY se.occurred_at DESC, se.id DESC LIMIT 1), "
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id::text",
                (
                    uuid.UUID(item.id),
                    ev.kind,
                    ev.playbook,
                    ev.status,
                    ev.conditional,
                    ev.actor,
                    ev.debtor,
                    ev.counterparty,
                    uuid.UUID(ev.storyline) if ev.storyline else None,
                    list(ev.chunk_idx) or None,
                    ev.quote,
                    Jsonb([{"kind": k.kind, "value": k.verbatim} for k in ev.keys]) if ev.keys else None,
                    ev.when_expr,
                    ev.occurred_at,
                    ev.confidence,
                    ev.alt_kind,
                    ev.basis,
                    list(ev.flags),
                    ev.origin,
                    uuid.UUID(ev.storyline) if ev.storyline else None,
                    ev.fulfilled_by,
                ),
            )
        ).fetchone()
        assert got is not None
        stored.append((got[0], ev))
    return stored


# ---- 2. link -----------------------------------------------------------------------------------------------


async def _org(conn: AsyncConnection, item: Item) -> str | None:
    """The sender's org (a merchant, a carrier, a clinic), made once per brand: sender plus org is a
    structural edge. A person on a shared mail provider has no brand and no org."""
    brand = item.brand
    if not brand or item.owner_authored:
        return None
    domain = (item.from_address or "").rsplit("@", 1)[-1].lower()
    row = await (
        await conn.execute("SELECT id::text FROM orgs WHERE %s = ANY(domains) LIMIT 1", (domain,))
    ).fetchone()
    if row is None:
        row = await (
            await conn.execute(
                "INSERT INTO orgs (name, domains) VALUES (%s, %s) RETURNING id::text", (brand, [domain])
            )
        ).fetchone()
    assert row is not None
    await _edge(conn, "structural", ("item", item.id), ("org", row[0]), "sent_by")
    return row[0]


def _key_ok(kind: str, issuer: str, other: str) -> bool:
    """A held key is this key's: a tracking number names its parcel whoever wrote it; any other number only
    for a compatible issuer (the merchant's own other address)."""
    return kind == "tracking" or linking.compatible(issuer, other) or (not issuer and not other)


async def _entities_of(
    conn: AsyncConnection, keys: Sequence[Key], issuer: str, thread_id: str
) -> dict[str, list[Key]]:
    """The entities that already hold one of these keys: the same kind, the same value, a compatible issuer.
    A key the owner wrote himself (no issuer yet) is claimed by the reply in its own thread."""
    found: dict[str, list[Key]] = {}
    for key in keys:
        rows = await (
            await conn.execute(
                "SELECT k.entity_id::text, k.issuer, i.thread_ref FROM entity_key k "
                "LEFT JOIN source_item i ON i.id::text = k.message_id WHERE k.key_kind = %s AND k.value = %s",
                (key.kind, key.value),
            )
        ).fetchall()
        issuers: dict[str, set[str]] = {}
        for entity_id, held, _ in rows:
            issuers.setdefault(entity_id, set()).add(held)
        for entity_id, held, held_thread in rows:
            # a key the owner wrote has no issuer: the reply in its own thread claims it, and so does the
            # first issuer's mail anywhere (a shop's reply that quotes nothing), until an issuer holds it;
            # and what he writes names the thing whoever issued its key
            unclaimed = not held and not any(issuers[entity_id])
            if (
                _key_ok(key.kind, issuer, held)
                or (not held and held_thread == thread_id)
                or unclaimed
                or not issuer
            ):
                found.setdefault(entity_id, []).append(key)
    return found


async def _has_storyline(conn: AsyncConnection, entity_id: str) -> bool:
    row = await (
        await conn.execute("SELECT 1 FROM storyline WHERE entity_id = %s LIMIT 1", (entity_id,))
    ).fetchone()
    return row is not None


async def _merge(conn: AsyncConnection, keep: str, drop: str) -> None:
    """An entity no storyline holds yet (a courier's mail read first) joins the one it turned out to be."""
    await conn.execute(
        "DELETE FROM entity_key d USING entity_key k WHERE d.entity_id = %s AND k.entity_id = %s "
        "AND k.key_kind = d.key_kind AND k.issuer = d.issuer AND k.value = d.value",
        (drop, keep),
    )
    await conn.execute("UPDATE entity_key SET entity_id = %s WHERE entity_id = %s", (keep, drop))
    await conn.execute("UPDATE item_event SET entity_id = %s WHERE entity_id = %s", (keep, drop))
    await conn.execute("UPDATE tasks SET entity_id = %s WHERE entity_id = %s", (keep, drop))
    await conn.execute(
        "UPDATE life_edge SET dst_id = %s WHERE dst_kind = 'entity' AND dst_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM life_edge o WHERE o.src_kind = life_edge.src_kind "
        "AND o.src_id = life_edge.src_id AND o.dst_kind = 'entity' AND o.dst_id = %s "
        "AND o.relation = life_edge.relation)",
        (keep, drop, keep),
    )
    await conn.execute("DELETE FROM life_edge WHERE dst_kind = 'entity' AND dst_id = %s", (drop,))
    await conn.execute("DELETE FROM entity WHERE id = %s", (drop,))


async def link(
    conn: AsyncConnection,
    item: Item,
    found: Understood,
    stored: Sequence[tuple[str, gate.Event]],
) -> str | None:
    """The entity this message is about, by its keys: the hard edge. Keys are kept as the message wrote them.
    None when it carries no key, or its keys name two things that each have a storyline (then no hard edge:
    a soft one proposes, and nothing acts on it)."""
    await _org(conn, item)
    if not found.keys:
        return None
    issuer = "" if item.owner_authored else item.brand  # what the owner wrote has no issuer: it is his
    held = await _entities_of(conn, found.keys, issuer, item.thread_id)
    entity_id: str | None = None
    if len(held) == 1:
        entity_id = next(iter(held))
    elif len(held) > 1:
        with_story = [e for e in held if await _has_storyline(conn, e)]
        if len(with_story) > 1:
            first, *rest = sorted(with_story)
            for other in rest:
                await _edge(
                    conn,
                    "soft",
                    ("entity", first),
                    ("entity", other),
                    "same_thing",
                    state="proposed",
                    reason="one message names both",
                    confidence=0.3,
                    decided_by="code",
                )
            return None
        entity_id = with_story[0] if with_story else sorted(held)[0]
        for other in held:
            if other != entity_id and not await _has_storyline(conn, other):
                await _merge(conn, entity_id, other)
    if entity_id is None:
        if not stored:
            return None  # no event, no thing: a newsletter's order number makes no entity
        kind = _ENTITY_KIND.get(found.keys[0].kind, "other")
        row = await (
            await conn.execute(
                "INSERT INTO entity (kind, issuer) VALUES (%s, %s) RETURNING id::text", (kind, issuer)
            )
        ).fetchone()
        assert row is not None
        entity_id = row[0]
    assert entity_id is not None
    for key in found.keys:
        await _write_key(conn, entity_id, key, issuer, item.id)
    await _edge(
        conn,
        "hard",
        ("item", item.id),
        ("entity", entity_id),
        "names",
        confidence=1.0,
        reason="the message names a key the entity holds",
    )
    if stored:
        await conn.execute(
            "UPDATE item_event SET entity_id = %s WHERE id = ANY(%s::uuid[])",
            (entity_id, [i for i, _ in stored]),
        )
    return entity_id


async def _write_key(conn: AsyncConnection, entity_id: str, key: Key, issuer: str, item_id: str) -> None:
    """A key the entity does not hold yet (no compatible issuer holds it)."""
    rows = await (
        await conn.execute(
            "SELECT issuer FROM entity_key WHERE entity_id = %s AND key_kind = %s AND value = %s",
            (entity_id, key.kind, key.value),
        )
    ).fetchall()
    if any(_key_ok(key.kind, issuer, held) for (held,) in rows):
        return
    await conn.execute(
        "INSERT INTO entity_key (entity_id, key_kind, issuer, value, verbatim_source, message_id) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (entity_id, key.kind, issuer, key.value, key.verbatim, item_id),
    )


# ---- 3. attach ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Cand:
    id: str
    playbook: str
    state: str
    entity_id: str | None
    via: str  # key | thread


async def _storylines_of(conn: AsyncConnection, entity_id: str | None, item: Item) -> list[_Cand]:
    """The storylines this message may join: the entity's (a hard link), and those of its thread (a structural
    one: the source threads a reply by what it answers, In-Reply-To and References, so a reply that changed
    the subject is still in it). Old, quiet ones don't count."""
    out: dict[str, _Cand] = {}
    horizon = item.sent_at - timedelta(days=OPEN_DAYS)
    if entity_id is not None:
        rows = await (
            await conn.execute(
                "SELECT s.id::text, s.kind, s.entity_id::text, s.state FROM storyline s "
                "WHERE s.entity_id = %s ORDER BY s.created_at",
                (entity_id,),
            )
        ).fetchall()
        for sid, kind, ent, st in rows:
            out[sid] = _Cand(sid, kind, st, ent, "key")
    rows = await (
        await conn.execute(
            "SELECT DISTINCT s.id::text, s.kind, s.entity_id::text, s.state, s.created_at FROM storyline s "
            "JOIN storyline_event se ON se.storyline_id = s.id AND se.undone_at IS NULL "
            "JOIN source_item i ON i.id = se.item_id "
            "WHERE i.source = %s AND i.thread_ref = %s AND i.id <> %s AND s.updated_at > %s "
            "ORDER BY s.created_at, s.id::text",
            (item.source, item.thread_id, uuid.UUID(item.id), horizon),
        )
    ).fetchall()
    for sid, kind, ent, st, _ in rows:
        if sid not in out:
            out[sid] = _Cand(sid, kind, st, ent, "thread")
    return list(out.values())


_START_ANY = frozenset().union(*START_EVENTS.values())


def _playbook_for(ev: gate.Event) -> str | None:
    """The playbook a starting event opens: the model's pick when the event may start it, else the one the
    catalog's start rules say (an order opens a sale when the owner owes the next move, a purchase when the
    shop does)."""
    return opens(ev.kind, ev.debtor, ev.playbook)


def _is_open_elsewhere(cand: _Cand, playbook: str) -> bool:
    """An open storyline of another playbook: a link the item already has."""
    return cand.playbook != playbook and outcome(cand.playbook, cand.state) == "open"


def _pick(ev: gate.Event, cands: Sequence[_Cand]) -> _Cand | None:
    usable = [c for c in cands if ev.kind in ACCEPTS[c.playbook]]
    if not usable:
        return None

    def rank(c: _Cand) -> tuple[int, int, int, int]:
        named = 0 if ev.storyline == c.id else 1  # the one the model named among the open list's slots
        hinted = 0 if ev.playbook == c.playbook else 1
        closed = 1 if c.state in ("done", "cancelled") else 0
        return (named, hinted, closed, 0 if c.via == "key" else 1)

    best = min(usable, key=rank)
    if ev.kind in START_EVENTS.get(best.playbook, ()) and best.state in ("done", "cancelled"):
        return None  # a new order, a new request after a closed one: a new storyline
    return best


async def _new_storyline(
    conn: AsyncConnection, item: Item, playbook: str, entity_id: str | None, standing: str = "confirmed"
) -> _Cand:
    if entity_id is None:
        row = await (
            await conn.execute(
                "INSERT INTO entity (kind, issuer) VALUES (%s, %s) RETURNING id::text",
                (_PLAYBOOK_ENTITY[playbook], item.brand),
            )
        ).fetchone()
        assert row is not None
        entity_id = row[0]
    label = " ".join((item.subject or "").split())[:LABEL_MAX] or None
    row = await (
        await conn.execute(
            "INSERT INTO storyline (kind, label, entity_id, thread_id, standing, source) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id::text",
            (playbook, label, entity_id, item.thread_id, standing, item.source),
        )
    ).fetchone()
    assert row is not None
    return _Cand(row[0], playbook, "open", entity_id, "key")


async def _join(
    conn: AsyncConnection,
    storyline_id: str,
    kind: str,
    item: Item,
    event_id: str,
    confidence: float,
    at: datetime | None = None,
    *,
    shown: bool = False,
    pending: str | None = None,
) -> str:
    """An event of the item joins the storyline, with the item as its evidence (`pending`: the reason it
    waits there with, not replayed). The storyline event's id."""
    row = await (
        await conn.execute(
            "INSERT INTO storyline_event (storyline_id, kind, item_id, event_id, occurred_at, confidence, "
            "shown, pending) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id::text",
            (
                uuid.UUID(storyline_id),
                kind,
                uuid.UUID(item.id),
                uuid.UUID(event_id),
                at or item.sent_at,
                confidence,
                shown,
                pending,
            ),
        )
    ).fetchone()
    assert row is not None
    return row[0]


@dataclass(frozen=True)
class Verdict:
    """The lane the table gave one event, the reason code, and the codes that say why it waits apart."""

    lane: str
    reason: str
    why: tuple[str, ...]


async def _named(conn: AsyncConnection, ev: gate.Event) -> _Cand | None:
    """The storyline the model named among the open list's slots, when the code found no link to it: a soft
    one (V017-DESIGN 2.13). It is a candidate only when it takes the kind."""
    if not ev.storyline:
        return None
    row = await (
        await conn.execute(
            "SELECT id::text, kind, entity_id::text, state FROM storyline WHERE id = %s",
            (uuid.UUID(ev.storyline),),
        )
    ).fetchone()
    if row is None or ev.kind not in ACCEPTS[row[1]]:
        return None
    return _Cand(row[0], row[1], row[3], row[2], "model")


def _grade(cand: _Cand) -> str:
    """The link's grade: an exact key is hard, the thread structural (and exact for a playbook whose identity
    is its thread), the model's own word soft."""
    if cand.via == "model":
        return "soft"
    return "hard" if cand.via == "key" or cand.playbook in KEYLESS else "structural"


async def _fit(conn: AsyncConnection, cand: _Cand, ev: gate.Event, at: datetime) -> Fit:
    """What this event does to the storyline at its own place in time (`at`, the message's date): whether it
    closes it, is expected there, or is unexpected (`playbooks.fit`; read as if the link were exact). The
    events dated after it don't count, whatever arrived first."""
    loaded = await load_events(conn, cand.id, cand.playbook, cand.entity_id)
    now = Ev("~", ev.kind, at, actor=ev.actor, debtor=ev.debtor, hard=True, when=ev.occurred_at,
             fulfilled_by=ev.fulfilled_by)  # fmt: skip
    return fit(cand.playbook, loaded.events, now)


async def _judge(
    conn: AsyncConnection,
    item: Item,
    ev: gate.Event,
    *,
    cand: _Cand | None,
    playbook: str | None,
    grade: str,
    instruction: bool,
    at: datetime,
) -> Verdict:
    """The lane of one event: the table's first matching row, then the fixed rows as a ceiling."""
    sender = "none" if item.owner_authored else await sender_rule_of(conn, item.from_address)
    place = await _fit(conn, cand, ev, at) if cand is not None else Fit(False, False, False)
    inputs = tier_inputs(
        ev,
        grade=grade,
        stakes=stakes_of(CATALOG, playbook, ev.kind),
        sender_rule=sender,
        closes=place.closes,
        instruction=instruction,
        joins=cand is not None and grade != "soft",
        expected=place.expected,
        unexpected=place.unexpected,
    )
    lane, reason, _ = decide(CATALOG.tiers, inputs)
    return Verdict(lane, reason, why_forse(inputs, ev.flags))


def top_lane() -> str:
    """The highest lane that replays: where the user's own yes puts an event."""
    lanes = CATALOG.tiers.lanes
    return max((n for n, ln in lanes.items() if ln.replays), key=lambda n: lanes[n].rank)


def _apart_lane() -> str:
    """The lane that waits apart for the user's answer (the highest such)."""
    lanes = CATALOG.tiers.lanes
    apart = [n for n, ln in lanes.items() if ln.surface == "apart" and not ln.replays]
    return max(apart or lanes, key=lambda n: lanes[n].rank)


def _no_opener(ev: gate.Event, start: str, answers: bool) -> bool:
    """The generic playbook would open for an event, in a message that answers an earlier one (`answers`: it
    carries quoted text), that the model placed in another playbook, one that takes the kind but never opens
    with it: a shop's question about a refund whose request was not read yet. The matter opens, provisional,
    closes nothing while its opening is missing, and that playbook's storyline takes it over when its opening
    arrives (`_absorb`)."""
    hint = ev.playbook
    return (
        answers
        and start == CATALOG.fallback
        and hint is not None
        and hint != start
        and hint in CATALOG.playbooks
        and ev.kind in ACCEPTS[hint]
        and ev.kind not in START_EVENTS[hint]
    )


async def _answers(conn: AsyncConnection, item_id: str) -> bool:
    """The item carries text quoted from an earlier message: it answers one."""
    row = await (
        await conn.execute(
            "SELECT 1 FROM source_chunk WHERE item_id = %s AND origin = 'quoted' LIMIT 1",
            (uuid.UUID(item_id),),
        )
    ).fetchone()
    return row is not None


async def _absorb(
    conn: AsyncConnection,
    new: _Cand,
    item: Item,
    snaps: dict[str, storyline_changes.Snap | None],
    touched: dict[str, Touch],
) -> None:
    """A storyline just opened takes over the generic ones of its thread or its entity that were opened for
    its own events before its opening arrived (the model placed their opening event in this playbook, and the
    playbook takes all their events): their evidence moves to it, to be replayed there in time order, with
    their tasks; the generic one ends (it closed nothing: `_no_opener`). The storyline the evidence was always
    about is the one that now holds it."""
    fallback = CATALOG.fallback
    if fallback is None or new.playbook == fallback:
        return
    rows = await (
        await conn.execute(
            "SELECT DISTINCT s.id::text, s.entity_id::text FROM storyline s "
            "JOIN storyline_event se ON se.storyline_id = s.id AND se.undone_at IS NULL "
            "JOIN source_item i ON i.id = se.item_id "
            "WHERE s.kind = %s AND s.id <> %s "
            "AND ((i.source = %s AND i.thread_ref = %s) OR s.entity_id = %s)",
            (fallback, uuid.UUID(new.id), item.source, item.thread_id, new.entity_id),
        )
    ).fetchall()
    for sid, ent in rows:
        members = await (
            await conn.execute(
                "SELECT se.kind, e.playbook FROM storyline_event se "
                "LEFT JOIN item_event e ON e.id = se.event_id "
                "WHERE se.storyline_id = %s AND se.undone_at IS NULL ORDER BY se.occurred_at, se.id",
                (uuid.UUID(sid),),
            )
        ).fetchall()
        head = next((pb for kind, pb in members if kind in START_EVENTS[fallback]), None)
        if head != new.playbook or any(kind not in ACCEPTS[new.playbook] for kind, _ in members):
            continue
        await conn.execute(
            "UPDATE storyline_event SET storyline_id = %s WHERE storyline_id = %s", (uuid.UUID(new.id), sid)
        )
        await conn.execute(
            "UPDATE item_event SET storyline_id = %s WHERE storyline_id = %s", (uuid.UUID(new.id), sid)
        )
        await conn.execute(
            "UPDATE life_edge SET dst_id = %s WHERE dst_kind = 'storyline' AND dst_id = %s "
            "AND NOT EXISTS (SELECT 1 FROM life_edge o WHERE o.src_kind = life_edge.src_kind "
            "AND o.src_id = life_edge.src_id AND o.dst_kind = 'storyline' AND o.dst_id = %s "
            "AND o.relation = life_edge.relation)",
            (new.id, sid, new.id),
        )
        await conn.execute("DELETE FROM life_edge WHERE dst_kind = 'storyline' AND dst_id = %s", (sid,))
        # what it said of itself was derived from its replay; the replay of the new one says it now
        await conn.execute(
            "DELETE FROM assertion WHERE subject_kind = 'storyline' AND subject_id = %s", (sid,)
        )
        await conn.execute("DELETE FROM storyline WHERE id = %s", (uuid.UUID(sid),))
        snaps.pop(sid, None)
        touched.pop(sid, None)
        if ent is not None and new.entity_id is not None and ent != new.entity_id:
            if not await _has_storyline(conn, ent):
                await _merge(conn, new.entity_id, ent)
        _log.info("storyline_absorbed", storyline=new.id, absorbed=sid)


def quiet_lane() -> str:
    """The lane an event no storyline could take waits in when the table says it needs the user: the
    lowest lane that shows nothing and is judged again."""
    lanes = CATALOG.tiers.lanes
    quiet = [n for n, ln in lanes.items() if ln.surface == "none" and ln.rejudge]
    return min(quiet or lanes, key=lambda n: lanes[n].rank)


async def sender_rule_of(conn: AsyncConnection, address: str | None) -> str:
    """The user's rule for this sender: none, trusted or muted."""
    if not address:
        return "none"
    row = await (
        await conn.execute("SELECT rule FROM sender_rule WHERE address = %s", (address.strip().lower(),))
    ).fetchone()
    return str(row[0]) if row else "none"


async def _record(
    conn: AsyncConnection, event_id: str, lane: str, reason: str, grade: str | None, storyline: str | None
) -> None:
    await conn.execute(
        "UPDATE item_event SET tier = %s, reason = %s, grade = coalesce(%s, grade), "
        "storyline_id = coalesce(%s, storyline_id) WHERE id = %s",
        (lane, reason, grade, uuid.UUID(storyline) if storyline else None, uuid.UUID(event_id)),
    )


async def _open_forse(conn: AsyncConnection, event_id: str, why: tuple[str, ...]) -> None:
    await conn.execute(
        "INSERT INTO forse_item (event_id, why) VALUES (%s, %s) ON CONFLICT (event_id) DO NOTHING",
        (uuid.UUID(event_id), list(why)),
    )


async def _land(
    conn: AsyncConnection,
    item: Item,
    ev: gate.Event,
    event_id: str,
    cand: _Cand,
    entity_id: str | None,
    *,
    shown: bool,
    snaps: dict[str, storyline_changes.Snap | None],
    touched: dict[str, Touch],
    pending: str | None = None,
) -> str | None:
    """An event joins its storyline, with the item as its evidence (`shown`: as a proposal on the card, not
    replayed; `pending`: waiting on it with that reason, not replayed). The entity the item now names."""
    if ev.kind not in ACCEPTS[cand.playbook]:  # a storyline holds only the kinds its playbook takes in
        raise ForeignState(f"{ev.kind!r} is no event of the {cand.playbook!r} playbook")
    grade = _grade(cand)
    if cand.via == "thread":
        await _edge(
            conn,
            "structural",
            ("item", item.id),
            ("storyline", cand.id),
            "same_thread",
            reason="same thread",
            confidence=0.7,
        )
        if entity_id is not None and cand.entity_id and cand.entity_id != entity_id:
            await _edge(  # its own keys name another thing: a proposal, never a merge
                conn,
                "soft",
                ("entity", entity_id),
                ("entity", cand.entity_id),
                "same_thing",
                state="proposed",
                reason="a thread-linked message brought keys the storyline does not hold",
                confidence=0.3,
            )
    if cand.playbook in KEYLESS and cand.entity_id:  # its identity is the thread: that counts as exact
        await _edge(
            conn, "structural", ("item", item.id), ("entity", cand.entity_id), "same_thread", confidence=0.7
        )
    if cand.id not in snaps:
        snaps[cand.id] = await storyline_changes.snapshot(conn, cand.id)
    se_id = await _join(
        conn,
        cand.id,
        ev.kind,
        item,
        event_id,
        1.0 if cand.via == "key" else 0.7,
        shown=shown,
        pending=pending,
    )
    await _edge(conn, "hard", ("item", item.id), ("storyline", cand.id), "evidence_of", confidence=1.0)
    seen = touched.setdefault(cand.id, Touch(cand.via, grade, opened=snaps.get(cand.id, 0) is None))
    seen.events[se_id] = event_id
    seen.acts = seen.acts or (not shown and pending is None)
    return entity_id


async def _where(
    conn: AsyncConnection,
    item: Item,
    ev: gate.Event,
    entity_id: str | None,
    touched: dict[str, Touch],
    *,
    beside: bool = False,
) -> tuple[_Cand | None, str | None, bool]:
    """The storyline an event may join (`cand`), or the playbook it may open (`start`), and whether it is
    left alone (`skip`: the generic playbook never opens beside another one). `beside`: another event of the
    item opens a playbook other than the generic one, whatever its lane."""
    cands = await _storylines_of(conn, entity_id, item)
    cand = _pick(ev, cands)
    start: str | None = None
    if cand is None and ev.kind in _START_ANY and not (ev.kind == "request_to_owner" and ev.actor == "owner"):
        pb = _playbook_for(ev)
        if pb is not None:
            if pb == CATALOG.fallback and (
                touched or beside or any(_is_open_elsewhere(c, pb) for c in cands)
            ):
                # the generic playbook never opens beside another one: a shop's "ship it in 3 days" on a
                # sale, "we'll send a replacement" in a purchase thread (§37 S003), a booking's "please
                # confirm" while the booking waits apart. The event stays an event of the item; the
                # storyline that holds the item, or will, is not changed by it.
                return None, None, True
            start = pb
    if cand is None and start is None:
        cand = await _named(conn, ev)
    return cand, start, False


async def _apply(
    conn: AsyncConnection,
    item: Item,
    ev: gate.Event,
    event_id: str,
    cand: _Cand | None,
    start: str | None,
    entity_id: str | None,
    snaps: dict[str, storyline_changes.Snap | None],
    touched: dict[str, Touch],
    *,
    instruction: bool,
    at: datetime | None = None,
) -> str | None:
    """Judge one event and do what its lane says. The entity the item now names."""
    grade = _grade(cand) if cand is not None else "hard"
    verdict = await _judge(
        conn,
        item,
        ev,
        cand=cand,
        playbook=cand.playbook if cand else start or ev.playbook,
        grade=grade,
        instruction=instruction,
        at=at or item.sent_at,
    )
    lane = CATALOG.tiers.lanes[verdict.lane]
    placeable = cand is not None or start is not None
    if not placeable and (not lane.replays or entity_id is None):
        # nothing to attach it to: kept unseen, and judged again when the thread moves (a replaying event
        # with a key keeps its lane instead, for its storyline to adopt it by that key)
        await _record(conn, event_id, quiet_lane(), "unplaced", None, None)
        return entity_id
    if cand is None and start is not None:
        # an opening event with valid evidence always opens its storyline: when the table parks it on the
        # model's own doubt, or its own playbook's opening was not seen, it opens as provisional (proposals
        # only, no close, no money) and its question waits apart, in the Forse lane
        doubt = not lane.replays and verdict.reason in PROVISIONAL
        orphan = _no_opener(ev, start, await _answers(conn, item.id)) and (lane.replays or doubt)
        if (doubt or orphan) and gate.moves_state(ev.origin):  # history opens nothing, even provisionally
            cand = await _new_storyline(conn, item, start, entity_id, standing="provisional")
            snaps[cand.id] = None
            entity_id = cand.entity_id
            await _record(
                conn,
                event_id,
                verdict.lane if doubt else _apart_lane(),
                verdict.reason if doubt else NO_OPENER,
                "hard",
                cand.id,
            )
            await conn.execute(
                "UPDATE item_event SET entity_id = %s WHERE id = %s", (entity_id, uuid.UUID(event_id))
            )
            why = (*verdict.why, NO_OPENER) if orphan else verdict.why
            await _open_forse(conn, event_id, tuple(dict.fromkeys(why)))
            return await _land(
                conn, item, ev, event_id, cand, entity_id, shown=False, snaps=snaps, touched=touched
            )
    await _record(
        conn, event_id, verdict.lane, verdict.reason, grade if placeable else None, cand.id if cand else None
    )
    if lane.replays:
        if cand is None:
            if start is None:
                return entity_id
            cand = await _new_storyline(conn, item, start, entity_id)
            snaps[cand.id] = None
            entity_id = cand.entity_id
            await conn.execute(
                "UPDATE item_event SET entity_id = %s, storyline_id = %s WHERE id = %s",
                (entity_id, uuid.UUID(cand.id), uuid.UUID(event_id)),
            )
            await _absorb(conn, cand, item, snaps, touched)
        return await _land(
            conn, item, ev, event_id, cand, entity_id, shown=False, snaps=snaps, touched=touched
        )
    if cand is not None and cand.via != "model" and lane.surface == "apart":
        # doubt about an event that joins a storyline is evidence on it: it waits there (pending), and its
        # question waits in the Forse lane, the view of what is pending; the replay judges it again whenever
        # the storyline moves
        await _open_forse(conn, event_id, verdict.why)
        return await _land(
            conn, item, ev, event_id, cand, entity_id, shown=False, snaps=snaps, touched=touched,
            pending=verdict.reason,
        )  # fmt: skip
    if lane.surface == "storyline" and cand is not None:
        return await _land(
            conn, item, ev, event_id, cand, entity_id, shown=True, snaps=snaps, touched=touched
        )
    if lane.surface == "apart":
        await _open_forse(conn, event_id, verdict.why)
    return entity_id


async def load_item(conn: AsyncConnection, item_id: str) -> Item | None:
    """A stored item as the linker reads it."""
    row = await (
        await conn.execute(
            "SELECT i.id::text, i.source, i.source_ref, coalesce(i.thread_ref, ''), m.from_name, "
            "m.from_address, coalesce(m.subject, ''), i.occurred_at, "
            "coalesce(m.owner_authored, i.trust = 'owner', false) FROM source_item i "
            "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref WHERE i.id = %s",
            (uuid.UUID(item_id),),
        )
    ).fetchone()
    return Item(*row) if row else None


_EVENT_COLUMNS = (
    "e.id::text, e.item_id::text, e.kind, e.playbook, e.status, e.conditional, e.actor, e.debtor, "
    "e.counterparty, e.confidence, e.alt_kind, e.basis, e.when_expr, e.occurred_at, e.flags, e.origin, "
    "e.storyline_id::text, coalesce(e.quote, ''), e.entity_id::text, e.chunk_ids, e.fulfilled_by"
)


def event_of(row: Sequence[Any]) -> gate.Event:
    """An `item_event` row (the columns of `_EVENT_COLUMNS`, from the third) as the gate's event."""
    kind, playbook, status, conditional, actor, debtor, counterparty, confidence, alt = row[2:11]
    decl = CATALOG.kinds.get(kind)
    return gate.Event(
        kind=kind,
        playbook=playbook,
        actor=actor,
        debtor=debtor,
        keys=(),
        occurred_at=row[13],
        quote=row[17],
        status=status,
        conditional=conditional,
        confidence=confidence,
        alt_kind=alt,
        basis=row[11],
        when_expr=row[12],
        chunk_idx=tuple(row[19] or ()),
        storyline=row[16],
        counterparty=counterparty,
        asserted=decl is None or status is None or asserts(decl.act, status),
        flags=tuple(row[14] or ()),
        origin=row[15],
        fulfilled_by=row[20],
    )


async def reopen_snoozed(conn: AsyncConnection, source: str, thread: str) -> None:
    """A snoozed item comes back when its thread moves (a new item arrived in it)."""
    await conn.execute(
        "UPDATE forse_item SET state = 'open' WHERE state = 'snoozed' AND resurface = 'thread_moves' "
        "AND event_id IN (SELECT e.id FROM item_event e JOIN source_item i ON i.id = e.item_id "
        "WHERE i.source = %s AND i.thread_ref = %s)",
        (source, thread),
    )


async def rejudge(
    conn: AsyncConnection,
    item: Item,
    entity_id: str | None,
    snaps: dict[str, storyline_changes.Snap | None],
    *,
    alike: bool,
) -> dict[str, Touch]:
    """The events kept unseen are judged again when their thread moves: a new item arrived in it, or with
    their key. The table runs again with the inputs as they now are (the new link's grade, the sender's
    rule); an event that leaves `hold` does what its new lane says. Time alone never rejudges anything."""
    touched: dict[str, Touch] = {}
    again = [n for n, ln in CATALOG.tiers.lanes.items() if ln.rejudge]
    if alike or not again:
        return touched
    rows = await (
        await conn.execute(
            f"SELECT {_EVENT_COLUMNS}, e.tier, e.reason FROM item_event e "  # noqa: S608
            "JOIN source_item i ON i.id = e.item_id "
            "WHERE e.tier = ANY(%s) AND e.item_id <> %s AND ((i.source = %s AND i.thread_ref = %s) "
            "OR (e.entity_id IS NOT NULL AND e.entity_id = %s)) ORDER BY i.occurred_at, e.created_at, e.id",
            (again, uuid.UUID(item.id), item.source, item.thread_id, entity_id),
        )
    ).fetchall()
    for row in rows:
        held_item = await load_item(conn, row[1])
        if held_item is None:
            continue
        ev = event_of(row)
        cand, start, skip = await _where(conn, held_item, ev, row[18], touched)
        if skip:
            continue
        grade = _grade(cand) if cand is not None else "hard"
        now_lane = await _judge(
            conn, held_item, ev, cand=cand, playbook=cand.playbook if cand else start or ev.playbook,
            grade=grade, instruction=False, at=held_item.sent_at,
        )  # fmt: skip
        if now_lane.lane == row[21] or (cand is None and start is None):
            continue  # nothing about it moved
        await _apply(conn, held_item, ev, row[0], cand, start, row[18], snaps, touched, instruction=False,
                     at=held_item.sent_at)  # fmt: skip
    return touched


async def attach(
    conn: AsyncConnection,
    item: Item,
    stored: Sequence[tuple[str, gate.Event]],
    entity_id: str | None,
    *,
    risky: bool,
    snaps: dict[str, storyline_changes.Snap | None],
    instruction: bool = False,
) -> dict[str, Touch]:
    """Each event gets a lane from the tier table, and then: `act` joins the storyline its links point to (or
    opens one) and is replayed; `show` joins it as a proposal on its card; `forse` waits apart for the user's
    answer; `hold` is kept unseen and judged again when the thread moves. How the item touched each storyline.
    `risky`: the sender imitates another (nothing of it joins or opens a storyline). `snaps`: each touched
    storyline's state before this item (None for one it opened), for the log."""
    touched: dict[str, Touch] = {}
    if risky:
        return touched
    # the events that open things first (an order), so the message's request (pay) finds that storyline
    ordered = sorted(stored, key=lambda i: (i[1].kind == "request_to_owner", i[1].kind != "order_placed"))
    beside = any(
        ev.kind in _START_ANY and _playbook_for(ev) not in (None, CATALOG.fallback) for _, ev in stored
    )
    for event_id, ev in ordered:
        cand, start, skip = await _where(conn, item, ev, entity_id, touched, beside=beside)
        if skip:
            continue
        entity_id = await _apply(
            conn, item, ev, event_id, cand, start, entity_id, snaps, touched, instruction=instruction
        )
    return touched


async def adopt(
    conn: AsyncConnection, entity_id: str, snaps: dict[str, storyline_changes.Snap | None]
) -> dict[str, Touch]:
    """Events read before their storyline existed (a courier's mail before the order's) join it now, by the
    entity they share. How they touched the storylines they joined (each by the item that made the event)."""
    touched: dict[str, Touch] = {}
    rows = await (
        await conn.execute(
            "SELECT e.id::text, e.kind, e.item_id::text, i.occurred_at FROM item_event e "
            "JOIN source_item i ON i.id = e.item_id WHERE e.entity_id = %s "
            "AND (e.tier IS NULL OR e.tier = 'act') AND NOT EXISTS "
            "(SELECT 1 FROM storyline_event se WHERE se.event_id = e.id) ORDER BY i.occurred_at",
            (uuid.UUID(entity_id),),
        )
    ).fetchall()
    stories = await (
        await conn.execute(
            "SELECT id::text, kind FROM storyline WHERE entity_id = %s ORDER BY created_at",
            (uuid.UUID(entity_id),),
        )
    ).fetchall()
    for event_id, kind, item_id, occurred_at in rows:
        for sid, pb in stories:
            if kind in ACCEPTS[pb] and kind not in START_EVENTS[pb]:
                if sid not in snaps:
                    snaps[sid] = await storyline_changes.snapshot(conn, sid)
                row = await (
                    await conn.execute(
                        "INSERT INTO storyline_event (storyline_id, kind, item_id, event_id, occurred_at, "
                        "confidence) VALUES (%s, %s, %s, %s, %s, 1.0) RETURNING id::text",
                        (uuid.UUID(sid), kind, uuid.UUID(item_id), uuid.UUID(event_id), occurred_at),
                    )
                ).fetchone()
                assert row is not None
                touched.setdefault(sid, Touch("key", "hard")).events[row[0]] = event_id
                break
    return touched


async def read_in_thread(conn: AsyncConnection, item: Item, has_events: bool, touched: Sequence[str]) -> None:
    """A message of a storyline's thread that carries no event ("Great, I will wait for it.") is on the
    storyline all the same, as read: evidence that waits there and moves nothing (`pending` "nothing_changed",
    no event). Only where its thread has one storyline. Both ways round: this message, when its thread has
    its storyline already; and the thread's earlier such messages (read already: one not read yet may carry
    events), when a storyline it touched holds their thread."""
    rows: list[tuple[str, str, datetime]] = []
    if not has_events and item.source == "mail":
        one = {c.id for c in await _storylines_of(conn, None, item) if c.via == "thread"}
        if len(one) == 1:
            rows.append((next(iter(one)), item.id, item.sent_at))
    for sid in touched:
        rows += [
            (sid, iid, at)
            for iid, at in await (
                await conn.execute(
                    "SELECT o.id::text, o.occurred_at FROM source_item o WHERE o.source = 'mail' "
                    "AND o.read_at IS NOT NULL "  # read: an item not read yet may carry events
                    "AND o.thread_ref IN (SELECT i.thread_ref FROM storyline_event se JOIN source_item i "
                    "ON i.id = se.item_id WHERE se.storyline_id = %s AND se.undone_at IS NULL "
                    "AND i.source = 'mail') "
                    "AND NOT EXISTS (SELECT 1 FROM item_event e WHERE e.item_id = o.id) "
                    "AND NOT EXISTS (SELECT 1 FROM storyline_event x WHERE x.item_id = o.id) "
                    "AND (SELECT count(DISTINCT y.storyline_id) FROM storyline_event y JOIN source_item t "
                    "ON t.id = y.item_id WHERE t.source = 'mail' AND t.thread_ref = o.thread_ref "
                    "AND y.undone_at IS NULL) = 1",
                    (uuid.UUID(sid),),
                )
            ).fetchall()
        ]
    for sid, iid, at in dict.fromkeys(rows):
        await conn.execute(
            "INSERT INTO storyline_event (storyline_id, kind, item_id, occurred_at, confidence, pending) "
            "SELECT %s, %s, %s, %s, 0.7, %s WHERE NOT EXISTS "
            "(SELECT 1 FROM storyline_event x WHERE x.item_id = %s AND x.storyline_id = %s)",
            (
                uuid.UUID(sid),
                NOTHING_CHANGED,
                uuid.UUID(iid),
                at,
                NOTHING_CHANGED,
                uuid.UUID(iid),
                uuid.UUID(sid),
            ),
        )


# ---- soft links and risks ---------------------------------------------------------------------------------


async def look_alike(conn: AsyncConnection, item: Item) -> list[str]:
    """The open storylines whose sender this message's sender imitates (a brand one letter away, not the same
    issuer). The look-alike's mail never joins a storyline; each of these gets a risk effect."""
    brand = item.brand
    if not brand or item.owner_authored:
        return []
    rows = await (
        await conn.execute(
            "SELECT DISTINCT s.id::text, m.from_address FROM storyline s "
            "JOIN storyline_event se ON se.storyline_id = s.id AND se.undone_at IS NULL "
            "JOIN source_item i ON i.id = se.item_id "
            "JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
            "WHERE s.state IN ('open', 'waiting')"
        )
    ).fetchall()
    return sorted({sid for sid, addr in rows if linking.lookalike(brand, linking.brand_of(addr))})


async def propose_soft(conn: AsyncConnection, item: Item, found: Understood) -> None:
    """A message with events that joined no storyline may be about an open one of the same sender's brand:
    that is a soft edge, state `proposed`. It never acts: nothing joins, closes or changes because of it."""
    brand = item.brand
    if not brand or item.owner_authored or not found.events:
        return
    rows = await (
        await conn.execute(
            "SELECT DISTINCT s.id::text, s.kind, m.from_address FROM storyline s "
            "JOIN storyline_event se ON se.storyline_id = s.id AND se.undone_at IS NULL "
            "JOIN source_item i ON i.id = se.item_id "
            "JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
            "WHERE s.state IN ('open', 'waiting') LIMIT 50"
        )
    ).fetchall()
    for sid, kind, addr in rows:
        if linking.compatible(brand, linking.brand_of(addr)) and any(
            e.kind in ACCEPTS[kind] for e in found.events
        ):
            await _edge(
                conn,
                "soft",
                ("item", item.id),
                ("storyline", sid),
                "same_story",
                state="proposed",
                reason="same sender, no key or thread in common",
                confidence=0.3,
            )


async def note_risk(
    conn: AsyncConnection,
    item: Item,
    key: str,
    quote: str | None,
    storylines: Sequence[str] = (),
) -> None:
    """A risk effect, with the message as its evidence: on the message, and on the storylines it concerns."""
    when = item.sent_at
    await _assert(
        conn,
        ("item", item.id),
        "risk",
        {"kind": "risk", "key": key},
        valid_from=when,
        provenance="inferred",
        source_ref=item.id,
        quote=quote,
    )
    for sid in storylines:
        await _assert(
            conn,
            ("storyline", sid),
            "effect",
            {"kind": "risk", "key": key},
            valid_from=when,
            provenance="inferred",
            source_ref=item.id,
            quote=quote,
        )


async def note_effects(
    conn: AsyncConnection, item: Item, found: Understood, storylines: Sequence[str]
) -> list[Effect]:
    """The model's effects (each with its quote), kept on the storylines the item joined. Its reactions are
    proposals: they never become a task here."""
    made: list[Effect] = []
    for sid in storylines:
        for eff in found.effects:
            if (eff.kind, eff.key) == ("risk", "injection_attempt"):
                continue  # `note_risk` has it
            if eff.relocated:  # a near copy is no fact (E1 RL-1): only its reaction is kept, as a proposal
                if eff.reaction is not None:
                    kind, key = eff.reaction
                    await _assert(
                        conn,
                        ("storyline", sid),
                        "action",
                        {"kind": kind, "key": key, "status": "proposal", "evidence": item.id, "by": "model"},
                        valid_from=item.sent_at,
                        provenance="inferred",
                        source_ref=item.id,
                        quote=eff.evidence,
                        confidence=0.5,
                    )
                continue
            await _assert(
                conn,
                ("storyline", sid),
                "effect",
                {"kind": eff.kind, "key": eff.key},
                valid_from=item.sent_at,
                provenance="extracted",
                source_ref=item.id,
                quote=eff.evidence,
            )
            made.append(Effect(sid, eff.kind, eff.key))
            if eff.reaction is not None:
                kind, key = eff.reaction
                await _assert(
                    conn,
                    ("storyline", sid),
                    "action",
                    {"kind": kind, "key": key, "status": "proposal", "evidence": item.id, "by": "model"},
                    valid_from=item.sent_at,
                    provenance="inferred",
                    source_ref=item.id,
                    quote=eff.evidence,
                    confidence=0.5,
                )
    return made


# ---- 4. recompute: replay, plan, write ---------------------------------------------------------------------


@dataclass
class Loaded:
    events: list[Ev]
    shown: list[Ev]  # the events of the `show` lane: proposals on the card, never part of the replay
    rows: dict[str, dict[str, Any]]  # event id (storyline_event) -> row
    pending: list[Ev] = field(default_factory=list)  # evidence that waits on the storyline: never replayed


async def load_events(
    conn: AsyncConnection,
    storyline_id: str,
    playbook: str,
    entity_id: str | None,
    *,
    undone: bool = False,
) -> Loaded:
    """The storyline's events as the replay reads them (those not undone; with `undone`, the undone ones
    too, for the log's backfill)."""
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT se.id::text AS id, se.kind, se.item_id::text AS item_id, se.event_id::text AS event_id, "
        "se.occurred_at AS at, se.created_at AS created, se.undone_at, se.undone_by, se.shown, se.pending, "
        "e.actor, e.debtor, "
        "e.occurred_at AS happened, "
        "e.quote, e.grade, e.playbook, e.status, e.conditional, e.confidence, e.alt_kind, e.basis, "
        "e.when_expr, e.flags, e.origin, e.chunk_ids, e.tier, e.reason, e.fulfilled_by, "
        "EXISTS (SELECT 1 FROM source_chunk c WHERE c.item_id = se.item_id AND c.origin = 'quoted') "
        "AS answers, "
        "(SELECT f.state FROM forse_item f WHERE f.event_id = e.id) AS forse_state, "
        "i.source, i.trust, i.source_ref AS ref, i.occurred_at AS item_at, i.thread_ref, "
        "coalesce(m.owner_authored, i.trust = 'owner', false) AS owner_authored, "
        "m.from_name, m.from_address, m.subject "
        "FROM storyline_event se LEFT JOIN item_event e ON e.id = se.event_id "
        "LEFT JOIN source_item i ON i.id = se.item_id "
        "LEFT JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref "
        "WHERE se.storyline_id = %s AND (se.undone_at IS NULL OR %s) ORDER BY se.occurred_at, se.id",
        (storyline_id, undone),
    )
    rows = await cur.fetchall()
    items = [r["item_id"] for r in rows if r["item_id"]]
    hard: set[str] = set()
    new_key: set[str] = set()
    if entity_id is not None and items:
        grades = ("hard", "structural") if playbook in KEYLESS else ("hard",)
        hard = {
            r[0]
            for r in await (
                await conn.execute(
                    "SELECT src_id FROM life_edge WHERE dst_kind = 'entity' AND dst_id = %s "
                    "AND src_kind = 'item' "
                    "AND state = 'accepted' AND grade = ANY(%s) AND src_id = ANY(%s)",
                    (entity_id, list(grades), items),
                )
            ).fetchall()
        }
        new_key = {
            r[0]
            for r in await (
                await conn.execute(
                    "SELECT DISTINCT k.message_id FROM entity_key k WHERE k.entity_id = %s "
                    "AND k.message_id = ANY(%s) "
                    "AND EXISTS (SELECT 1 FROM entity_key o WHERE o.entity_id = k.entity_id "
                    "AND o.key_kind = k.key_kind AND o.message_id <> k.message_id)",
                    (entity_id, items),
                )
            ).fetchall()
        }
    injected = {
        r[0]
        for r in await (
            await conn.execute(
                "SELECT subject_id FROM assertion WHERE subject_kind = 'item' AND predicate = 'risk' "
                "AND value->>'key' = 'injection_attempt' AND subject_id = ANY(%s)",
                (items,),
            )
        ).fetchall()
    }
    events: list[Ev] = []
    shown: list[Ev] = []
    pending: list[Ev] = []
    by_id: dict[str, dict[str, Any]] = {}
    for r in rows:
        iid = r["item_id"]
        # an exact key makes an item's link hard; so does the owner's own naming of the storyline in chat
        # (the event's grade, judged when it was written: `storyline_chat.progress`)
        hard_here = iid in hard or r["grade"] == "hard"
        (pending if r["pending"] else shown if r["shown"] else events).append(
            Ev(
                id=r["id"],
                kind=r["kind"],
                at=r["at"] or datetime.now(UTC),
                actor=r["actor"] or ("owner" if r["owner_authored"] else "other"),
                debtor=r["debtor"] or "none",
                hard=hard_here,
                when=r["happened"],
                new_key=iid in new_key,
                injected=iid in injected,
                source_trust="owner" if r["trust"] == "owner" and r["source"] != "mail" else "known_sender",
                fulfilled_by=r["fulfilled_by"],
            )
        )
        by_id[r["id"]] = r
    return Loaded(events, shown, by_id, pending)


def _member_event(r: dict[str, Any]) -> gate.Event:
    """A storyline event's row (`load_events`) as the gate's event: what the tier table reads of it."""
    decl = CATALOG.kinds.get(r["kind"])
    status = r["status"]
    return gate.Event(
        kind=r["kind"],
        playbook=r["playbook"],
        actor=r["actor"] or ("owner" if r["owner_authored"] else "other"),
        debtor=r["debtor"] or "none",
        keys=(),
        occurred_at=r["happened"],
        quote=r["quote"] or "",
        status=status,
        conditional=bool(r["conditional"]),
        confidence=r["confidence"],
        alt_kind=r["alt_kind"],
        basis=r["basis"],
        when_expr=r["when_expr"],
        chunk_idx=tuple(r["chunk_ids"] or ()),
        asserted=decl is None or status is None or asserts(decl.act, status),
        flags=tuple(r["flags"] or ()),
        origin=r["origin"] or "new",
    )


def _author(r: dict[str, Any]) -> str:
    """Who wrote a storyline event's item: the user, or the sender's address."""
    if r["actor"] == "owner" or r["owner_authored"] or r["source"] != "mail":
        return "owner"
    return (r["from_address"] or "").strip().lower()


@dataclass(frozen=True)
class _Lane:
    lane: str
    reason: str
    why: tuple[str, ...] = ()
    replays: bool = False
    pending: str | None = None  # the reason it waits with on the storyline
    shown: bool = False
    asks: bool = False  # its question waits in the Forse lane


async def judge_members(
    conn: AsyncConnection, storyline_id: str, playbook: str, entity_id: str | None
) -> str:
    """Judge every event on the storyline again, in the order they happened (never the order they arrived),
    each at its own place: what replays, what is shown, what waits (pending, with its reason, its question in
    the Forse lane). Then the storyline's standing. The same events give the same lanes, whatever their
    arrival order. Written to the rows; returns the standing.

    - The opening event (the first one, in time, of a kind that starts the playbook) decides the standing: it
      is provisional when the table parks it on the model's doubt (a `provisional` row) or its own playbook's
      opening was not seen (`no_opener`); a provisional storyline replays its opening only.
    - It is confirmed by structural corroboration: another item's event on it (linked by its key or its
      thread; by another author where the playbook says so), unless the opening is a `no_opener` one; or by
      the user's yes. Confirmed, everything is judged again.
    - The user's yes stays a yes; their no keeps the event waiting."""
    loaded = await load_events(conn, storyline_id, playbook, entity_id)
    rows = loaded.rows
    members = sorted(
        (m for m in (*loaded.events, *loaded.shown, *loaded.pending) if rows[m.id]["event_id"] is not None),
        key=lambda e: (e.at, e.id),
    )
    if not members:
        return "confirmed"
    lanes = CATALOG.tiers.lanes
    pb = CATALOG.playbooks.get(playbook)
    starts = START_EVENTS.get(playbook, frozenset())
    # the opening is the item's own new text: an event cited on history never opens, nor replays as the head
    own = [m for m in members if gate.moves_state(rows[m.id]["origin"] or "new")] or members
    head = next((m for m in own if m.kind in starts), own[0])
    hr = rows[head.id]
    new_head = gate.moves_state(hr["origin"] or "new")
    senders: dict[str, str] = {}

    async def sender(r: dict[str, Any]) -> str:
        if r["owner_authored"] or r["source"] != "mail" or not r["from_address"]:
            return "none"
        if r["from_address"] not in senders:
            senders[r["from_address"]] = await sender_rule_of(conn, r["from_address"])
        return senders[r["from_address"]]

    head_ev = _member_event(hr)
    head_in = tier_inputs(
        head_ev,
        grade="hard",
        stakes=stakes_of(CATALOG, playbook, head.kind),
        sender_rule=await sender(hr),
        closes=False,
        instruction=head.injected,
        joins=False,
    )
    head_lane, head_reason, _ = decide(CATALOG.tiers, head_in)
    yes = hr["reason"] == "owner_yes"
    orphan = _no_opener(head_ev, playbook, hr["answers"])
    doubt = not lanes[head_lane].replays and head_reason in PROVISIONAL
    others = (
        r
        for m in members
        if m.id != head.id
        and (r := rows[m.id])["item_id"] != hr["item_id"]
        and not r["shown"]
        and r["forse_state"] != "rejected"
    )
    one_more = (pb is not None and pb.corroboration == "other_author", _author(hr))
    corroborated = any(not one_more[0] or _author(r) != one_more[1] for r in others)
    provisional = not yes and (orphan or doubt) and not corroborated and new_head
    accepted: list[Ev] = []
    for m in members:
        r = rows[m.id]
        if r["reason"] == "owner_yes":
            got = _Lane(top_lane(), "owner_yes", replays=True)
        elif r["forse_state"] == "rejected":
            got = _Lane(
                r["tier"] or _apart_lane(), r["reason"] or "owner_no", pending=r["reason"] or "owner_no"
            )
        elif m.id == head.id and new_head:  # a head on history is judged as any member: it never replays
            if provisional:  # its state is the storyline's; its question stays in the Forse lane
                got = _Lane(r["tier"] or _apart_lane(), r["reason"] or head_reason, replays=True, asks=True)
            elif lanes[head_lane].replays:
                got = _Lane(head_lane, head_reason, replays=True)
            else:
                got = _Lane(top_lane(), "corroborated", replays=True)
        elif provisional:  # nothing but its opening moves a provisional storyline
            got = _Lane(r["tier"] or _apart_lane(), r["reason"] or "provisional", pending="provisional")
        else:
            ev = _member_event(r)
            grade = "hard" if m.hard else "soft" if r["grade"] == "soft" else "structural"
            place = fit(playbook, accepted, m)
            inputs = tier_inputs(
                ev,
                grade=grade,
                stakes=stakes_of(CATALOG, playbook, m.kind),
                sender_rule=await sender(r),
                closes=place.closes,
                instruction=m.injected,
                joins=grade != "soft",
                expected=place.expected,
                unexpected=place.unexpected,
            )
            lane, reason, _ = decide(CATALOG.tiers, inputs)
            decl = lanes[lane]
            got = _Lane(
                lane,
                reason,
                why_forse(inputs, ev.flags),
                replays=decl.replays,
                pending=None if decl.replays or decl.surface == "storyline" else reason,
                shown=not decl.replays and decl.surface == "storyline",
                asks=not decl.replays and decl.surface == "apart",
            )
            if got.replays and place.closes and orphan and not yes:
                # its opening was never read: whatever it says, it closes nothing until that arrives (it is
                # then the opening's storyline's) or the user says yes
                got = _Lane(_apart_lane(), NO_OPENER, (NO_OPENER,), pending=NO_OPENER, asks=True)
        if got.replays:
            accepted.append(m)
        await _write_lane(conn, m.id, r, got)
    await conn.execute(
        "UPDATE storyline SET standing = %s WHERE id = %s AND standing IS DISTINCT FROM %s",
        ("provisional" if provisional else "confirmed", uuid.UUID(storyline_id),
         "provisional" if provisional else "confirmed"),
    )  # fmt: skip
    return "provisional" if provisional else "confirmed"


async def _write_lane(conn: AsyncConnection, se_id: str, r: dict[str, Any], got: _Lane) -> None:
    """One storyline event's lane, where it changed: the evidence's place on the storyline, the event's tier
    and reason, and its question in the Forse lane (asked while it waits apart, gone once it replays)."""
    if (r["pending"], r["shown"]) != (got.pending, got.shown):
        await conn.execute(
            "UPDATE storyline_event SET pending = %s, shown = %s WHERE id = %s",
            (got.pending, got.shown, uuid.UUID(se_id)),
        )
    if (r["tier"], r["reason"]) != (got.lane, got.reason):
        await conn.execute(
            "UPDATE item_event SET tier = %s, reason = %s WHERE id = %s",
            (got.lane, got.reason, uuid.UUID(r["event_id"])),
        )
    if got.asks:
        await _open_forse(conn, r["event_id"], got.why)
    elif r["forse_state"] in ("open", "snoozed") and got.reason != "owner_yes":  # a yes: the lane records it
        # Pisa is sure of it now (it replays, or it is a proposal on the card): the question is gone
        await conn.execute(
            "DELETE FROM forse_item WHERE event_id = %s AND state IN ('open', 'snoozed')",
            (uuid.UUID(r["event_id"]),),
        )


@dataclass
class Read:
    """A storyline as its events replay it: read only, nothing written (the cards and the chat read this)."""

    storyline_id: str
    playbook: str
    entity_id: str | None
    events: list[Ev]
    rows: dict[str, dict[str, Any]]
    replay: Replay
    plan: Plan
    standing: str = "confirmed"  # provisional: proposals only, no close (`judge_members`)
    pending: list[Ev] = field(default_factory=list)  # the evidence that waits on it, not replayed


async def read(conn: AsyncConnection, storyline_id: str) -> Read | None:
    """The storyline's replay and plan now, from its events that are not undone. None: no such storyline."""
    head = await (
        await conn.execute(
            "SELECT kind, entity_id::text, standing FROM storyline WHERE id = %s", (uuid.UUID(storyline_id),)
        )
    ).fetchone()
    if head is None:
        return None
    playbook, entity_id, standing = head
    loaded = await load_events(conn, storyline_id, playbook, entity_id)
    rep = replay(playbook, loaded.events)
    rep.held.extend(proposed(playbook, loaded.events, loaded.shown))
    pl = plan(rep, loaded.events, provisional=standing == "provisional")
    return Read(
        storyline_id, playbook, entity_id, loaded.events, loaded.rows, rep, pl, standing, loaded.pending
    )


def _terminal_state(state: str | None, playbook: str) -> str:
    return outcome(playbook, state)


async def _sync(
    conn: AsyncConnection,
    storyline_id: str,
    predicate: str,
    wanted: dict[str, dict[str, Any]],
    *,
    provenance: str,
    valid_from: datetime,
    source_ref: str | None,
    now: datetime,
) -> None:
    """Make the current rows of one predicate what the playbook says now: a row that no longer holds ends
    (`valid_to`), one that is new starts; nothing is erased. `wanted`: identity -> value."""
    rows = await (
        await conn.execute(
            "SELECT id::text, value FROM assertion WHERE subject_kind = 'storyline' AND subject_id = %s "
            "AND predicate = %s AND provenance = %s AND valid_to IS NULL",
            (storyline_id, predicate, provenance),
        )
    ).fetchall()
    have: dict[str, str] = {}
    for aid, value in rows:
        ident = _ident(predicate, value)
        if ident not in wanted or ident in have:
            await conn.execute(
                "UPDATE assertion SET valid_to = GREATEST(valid_from, %s) WHERE id = %s",
                (now, uuid.UUID(aid)),
            )
        else:
            have[ident] = aid
            if wanted[ident] != value:  # the same thing, said differently now (its evidence moved)
                await conn.execute(
                    "UPDATE assertion SET valid_to = GREATEST(valid_from, %s) WHERE id = %s",
                    (now, uuid.UUID(aid)),
                )
                del have[ident]
    for ident, value in wanted.items():
        if ident not in have:
            await _assert(
                conn,
                ("storyline", storyline_id),
                predicate,
                value,
                valid_from=valid_from,
                provenance=provenance,
                source_ref=source_ref,
            )


def _ident(predicate: str, value: dict[str, Any]) -> str:
    if predicate == "state":
        return "state"
    if predicate == "proposed_transition":
        return f"{value.get('event')}|{value.get('to')}"
    return f"{value.get('kind')}|{value.get('key')}"


@dataclass(frozen=True)
class TaskMove:
    """A task the engine made, finished or called off: what the log records (codes and the task's intent)."""

    kind: str  # task_created | task_done | task_cancelled
    intent: str
    reason: str


@dataclass
class Tally:
    """What a recompute did to tasks: ids and counts, and the moves the log records."""

    created: list[str] = field(default_factory=list)
    changed: int = 0
    proposals: int = 0
    moves: list[TaskMove] = field(default_factory=list)


async def recompute(
    conn: AsyncConnection,
    storyline_id: str,
    now: datetime,
    owner: OwnerContext,
    *,
    tasks: bool = True,
) -> tuple[Replay, Plan, Tally] | None:
    """Replay the storyline's events through its playbook and write what follows: state, next action, effects,
    proposals, and (unless `tasks` is False, the re-triage) its tasks."""
    head = await (
        await conn.execute(
            "SELECT kind, entity_id::text FROM storyline WHERE id = %s", (uuid.UUID(storyline_id),)
        )
    ).fetchone()
    if head is None:
        return None
    playbook, entity_id = head
    provisional = await judge_members(conn, storyline_id, playbook, entity_id) == "provisional"
    loaded = await load_events(conn, storyline_id, playbook, entity_id)
    rep = replay(playbook, loaded.events)
    rep.held.extend(proposed(playbook, loaded.events, loaded.shown))
    pl = plan(rep, loaded.events, provisional=provisional)
    last = loaded.events[-1] if loaded.events else None
    valid_from = last.at if last else now
    source = loaded.rows[last.id]["item_id"] if last else None
    await _sync(
        conn,
        storyline_id,
        "state",
        {"state": {"state": rep.state, "next": pl.next_action, "waiting_on": pl.waiting_on}},
        provenance="playbook",
        valid_from=valid_from,
        source_ref=source,
        now=now,
    )
    actions: dict[str, dict[str, Any]] = {}
    for a in pl.actions:
        ev = loaded.rows.get(a.evidence or "")
        actions[f"{a.kind}|{a.key}"] = {
            "kind": a.kind,
            "key": a.key,
            "status": a.status,
            "evidence": ev["item_id"] if ev else None,
            "after": a.after.isoformat() if a.after else None,
            "before": a.before.isoformat() if a.before else None,
            "by": "playbook",
        }
        if a.notes:  # the asks this step meets: shown with it, never a task of their own
            actions[f"{a.kind}|{a.key}"]["notes"] = [
                {"item": n["item_id"], "quote": n["quote"]} for i in a.notes if (n := loaded.rows.get(i))
            ]
    await _sync(
        conn,
        storyline_id,
        "action",
        actions,
        provenance="playbook",
        valid_from=valid_from,
        source_ref=source,
        now=now,
    )
    effects = {f"{k}|{v}": {"kind": k, "key": v} for k, v in pl.effects}
    await _sync(
        conn,
        storyline_id,
        "effect",
        effects,
        provenance="playbook",
        valid_from=valid_from,
        source_ref=source,
        now=now,
    )
    if rep.steps:
        # what a message said it changes holds until the storyline moves on from it: an effect the model read
        # in an earlier message ends at the latest transition (a ship deadline once shipped, the appointment
        # once cancelled); the state's own effects are the playbook's above, and a risk stays (§38)
        moved = next((e.at for e in loaded.events if e.id == rep.steps[-1].event_id), None)
        if moved is not None:
            await conn.execute(
                "UPDATE assertion SET valid_to = GREATEST(valid_from, %s) WHERE subject_kind = 'storyline' "
                "AND subject_id = %s AND predicate = 'effect' AND provenance = 'extracted' "
                "AND valid_to IS NULL AND value->>'kind' <> 'risk' AND valid_from < %s",
                (now, storyline_id, moved),
            )
    held = {}
    for h in rep.held:
        row = loaded.rows[h.event_id]
        held[f"{h.event}|{h.to}"] = {
            "event": h.event,
            "to": h.to,
            "why": h.why,
            "item": row["item_id"],
            "storyline_event": h.event_id,
            "quote": row["quote"],
        }
    await _sync(
        conn,
        storyline_id,
        "proposed_transition",
        held,
        provenance="playbook",
        valid_from=valid_from,
        source_ref=source,
        now=now,
    )
    next_actor = (
        "owner"
        if any(a.status == "task" for a in pl.actions)
        else ("other" if pl.waiting_on != "none" else "none")
    )
    own_state(playbook, rep.state)  # never written: a state the playbook does not declare
    coarse = _terminal_state(rep.state, playbook)
    if coarse == "open" and next_actor != "owner" and pl.waiting_on != "none":
        coarse = "waiting"
    await conn.execute(
        "UPDATE storyline SET state = %s, next_actor = %s, updated_at = %s WHERE id = %s",
        (coarse, next_actor, max(now, valid_from), uuid.UUID(storyline_id)),
    )
    tally = Tally()
    if tasks and entity_id is not None and not provisional:  # a provisional storyline proposes only
        await _project(conn, storyline_id, entity_id, playbook, rep, pl, loaded, now, owner, tally)
    tally.proposals += len(rep.held)
    return rep, pl, tally


# ---- 5. the tasks ------------------------------------------------------------------------------------------


async def _counterpart(conn: AsyncConnection, storyline_id: str) -> str:
    row = await (
        await conn.execute(
            "SELECT coalesce(m.from_name, m.from_address, '') FROM storyline_event se "
            "JOIN source_item i ON i.id = se.item_id "
            "JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref WHERE se.storyline_id = %s "
            "AND se.undone_at IS NULL AND NOT m.owner_authored ORDER BY se.occurred_at DESC LIMIT 1",
            (uuid.UUID(storyline_id),),
        )
    ).fetchone()
    return (row[0] if row else "").strip()


async def opener(conn: AsyncConnection, storyline_id: str) -> str:
    """The other side who opened the storyline (the shop, the clinic, the person who asked): what the cards
    and the diff call it. The courier's later mail does not rename it."""
    row = await (
        await conn.execute(
            "SELECT coalesce(m.from_name, m.from_address, '') FROM storyline_event se "
            "JOIN source_item i ON i.id = se.item_id "
            "JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref WHERE se.storyline_id = %s "
            "AND se.undone_at IS NULL AND NOT m.owner_authored ORDER BY se.occurred_at, se.id LIMIT 1",
            (uuid.UUID(storyline_id),),
        )
    ).fetchone()
    return (row[0] if row else "").strip()


async def _primary_key(conn: AsyncConnection, entity_id: str) -> str | None:
    row = await (
        await conn.execute(
            "SELECT verbatim_source FROM entity_key WHERE entity_id = %s AND key_kind = ANY(%s) "
            "ORDER BY created_at LIMIT 1",
            (uuid.UUID(entity_id), list(SOURCE_REF_KINDS)),
        )
    ).fetchone()
    return row[0] if row else None


def _due(after: datetime | None, before: datetime | None, tz: str) -> tuple[datetime | None, str]:
    day = after or before
    return (end_of_day(day.astimezone(UTC).date(), tz), "date") if day else (None, "none")


def _since(playbook: str, events: Sequence[Ev]) -> dict[str, str]:
    """For each action the playbook wants now, the event it has been wanted since without a break (the
    storyline's own history replayed event by event). It names the need: an order's "ship" is the same need
    at "sold" and at "label"; a second request after an answer is a new one."""
    since: dict[str, str] = {}
    ordered = sorted(events, key=lambda e: (e.at, e.id))
    for i in range(1, len(ordered) + 1):
        prefix = ordered[:i]
        now_wanted = {
            a.key: a.evidence for a in plan(replay(playbook, prefix), prefix).actions if a.status == "task"
        }
        since = {k: since.get(k) or v for k, v in now_wanted.items() if v}
    return since


async def _project(
    conn: AsyncConnection,
    storyline_id: str,
    entity_id: str,
    playbook: str,
    rep: Replay,
    pl: Plan,
    loaded: Loaded,
    now: datetime,
    owner: OwnerContext,
    tally: Tally,
) -> None:
    """The storyline's pending owner actions as tasks, and the tasks that are no longer pending closed or
    waiting. One task per (entity, intent). The owner's own changes to a task are never undone by the
    engine."""
    existing = await (
        await conn.execute(
            "SELECT t.id::text, t.intent, t.status, t.state, t.source_ref, "
            "EXISTS (SELECT 1 FROM life_edge e WHERE e.src_kind = 'task' AND e.src_id = t.id::text "
            "AND e.dst_kind = 'storyline' AND e.dst_id = %s AND e.relation = 'projection_of') "
            "FROM tasks t WHERE t.entity_id = %s AND t.source_kind = 'email' AND t.intent IS NOT NULL "
            "ORDER BY t.created_at",
            (storyline_id, uuid.UUID(entity_id)),
        )
    ).fetchall()
    latest: dict[str, tuple[str, str, str | None, str | None]] = {}
    mine: set[str] = set()
    for tid, intent, status, state, ref, own in existing:
        latest[intent] = (tid, status, state, ref)
        if own:
            mine.add(tid)
    wanted = {a.key: a for a in pl.actions if a.status == "task"}
    last_id = loaded.events[-1].id if loaded.events else None
    origin = _since(playbook, loaded.events)
    for intent, action in wanted.items():
        ev = loaded.rows.get(origin.get(intent) or action.evidence or "")
        ref = ev["ref"] if ev and ev["source"] == "mail" else None  # a task's source_ref is its mail's id
        cur = latest.get(intent)
        later = action.after is not None and action.after > now
        if cur is not None and cur[1] == "open":
            state = "waiting" if later else "open"
            if cur[2] != state:
                await _set_state(conn, cur[0], state, now, action.after if later else None, ev, "asked_again")
                tally.changed += 1
            continue
        if cur is not None and cur[3] == ref:
            continue  # the same need, already met or closed: the owner's own close stays
        if ev is None or ref is None:
            continue
        made = await _make_task(conn, storyline_id, entity_id, intent, action, ev, ref, later, now, owner)
        if made is not None:
            tally.created.append(made)
            tally.moves.append(TaskMove("task_created", intent, "new_action"))
    for intent, (tid, status, state, _ref) in latest.items():
        if intent in wanted or status != "open" or tid not in mine:
            continue
        if not loaded.events:
            continue
        reason = "void" if _terminal_state(rep.state, playbook) == "cancelled" else "fulfilled"
        last = loaded.rows[last_id] if last_id else None
        hard = bool(loaded.events[-1].hard)
        by_owner = bool(last and (last["actor"] == "owner" or last["owner_authored"]))
        to = task_machine.next_state(state or "open", reason, hard=hard, by_owner=by_owner)
        if to is None:
            await _propose_change(conn, storyline_id, tid, reason, last, now)
            tally.proposals += 1
            continue
        await _set_state(conn, tid, to, now, None, last, to)
        tally.changed += 1
        if to in ("done", "cancelled"):
            tally.moves.append(TaskMove("task_done" if to == "done" else "task_cancelled", intent, reason))


async def _make_task(
    conn: AsyncConnection,
    storyline_id: str,
    entity_id: str,
    intent: str,
    action: Any,
    ev: dict[str, Any],
    ref: str,
    later: bool,
    now: datetime,
    owner: OwnerContext,
) -> str | None:
    """One task for one pending owner action; its id, or None when it stays a proposal (the debtor lint
    refused its words, or the thread already has a task from before the storylines)."""
    from pisa.services.tasks import insert_task  # the one writer of tasks

    who = await _counterpart(conn, storyline_id)
    title = task_title(intent, who=who, ref=await _primary_key(conn, entity_id), italian=owner.italian)
    findings = debtor_lint.lint(title, debtor="owner", owner_names=owner.names)
    if findings:
        await _proposal(
            conn, storyline_id, action, ev["item_id"], f"lint:{findings[0].code}", ev.get("quote"), now
        )
        return None
    if await _legacy_task_in_thread(conn, ref):
        await _proposal(
            conn, storyline_id, action, ev["item_id"], "legacy_task_in_thread", ev.get("quote"), now
        )
        return None
    due_at, due_kind = _due(action.after, action.before, owner.tz)
    if intent == "attend" and ev.get("happened") is not None:
        due_at, due_kind = ev["happened"], "datetime"
    sender = (ev.get("from_name") or ev.get("from_address") or "unknown sender").strip()
    subject = " ".join((ev.get("subject") or "(no subject)").split())
    label = f"Email from {sender}: {subject[:60]}"
    task = await insert_task(
        conn,
        title=title,
        now=now,
        source_kind="email",
        due_at=due_at,
        due_kind=due_kind,  # type: ignore[arg-type]
        priority=2,
        source_ref=ref,
        source_label=label,
        confidence=0.9,
    )
    if task is None:
        return None
    state = "waiting" if later else "open"
    await conn.execute(
        "UPDATE tasks SET entity_id = %s, intent = %s, state = %s, waiting_until = %s WHERE id = %s",
        (uuid.UUID(entity_id), intent, state, action.after if later else None, uuid.UUID(task.id)),
    )
    await conn.execute(
        "INSERT INTO task_evidence (task_id, message_id, event_id, transition, quote, confidence) "
        "VALUES (%s, %s, %s, 'created', %s, 0.9)",
        (
            uuid.UUID(task.id),
            ev["item_id"],
            uuid.UUID(ev["event_id"]) if ev.get("event_id") else None,
            ev.get("quote"),
        ),
    )
    await _edge(conn, "hard", ("task", task.id), ("storyline", storyline_id), "projection_of", confidence=1.0)
    return task.id


async def _legacy_task_in_thread(conn: AsyncConnection, message_id: str) -> bool:
    """An open task made before the storylines (no state) from this message's thread: the storyline does not
    add a second one beside it; the re-triage proposes what becomes of it."""
    row = await (
        await conn.execute(
            "SELECT 1 FROM tasks t JOIN email_messages m ON m.id = t.source_ref JOIN email_messages me "
            "ON me.thread_id = m.thread_id WHERE me.id = %s AND t.source_kind = 'email' "
            "AND t.status = 'open' AND t.state IS NULL LIMIT 1",
            (message_id,),
        )
    ).fetchone()
    return row is not None


async def _set_state(
    conn: AsyncConnection,
    task_id: str,
    state: str,
    now: datetime,
    waiting_until: datetime | None,
    ev: dict[str, Any] | None,
    transition: str,
) -> None:
    await conn.execute(
        "UPDATE tasks SET state = %s, status = %s, waiting_until = %s, updated_at = %s WHERE id = %s",
        (state, task_machine.status_of(state), waiting_until, now, uuid.UUID(task_id)),
    )
    if ev is not None and ev.get("item_id"):
        await conn.execute(
            "INSERT INTO task_evidence (task_id, message_id, event_id, transition, quote, confidence) "
            "VALUES (%s, %s, %s, %s, %s, 0.9)",
            (
                uuid.UUID(task_id),
                ev["item_id"],
                uuid.UUID(ev["event_id"]) if ev.get("event_id") else None,
                transition,
                ev.get("quote"),
            ),
        )


async def _proposal(
    conn: AsyncConnection,
    storyline_id: str,
    action: Any,
    item_id: str,
    why: str,
    quote: str | None,
    now: datetime,
) -> None:
    """An action that should have been a task and was refused (the debtor lint): kept as a proposal."""
    await _assert(
        conn,
        ("storyline", storyline_id),
        "action",
        {"kind": action.kind, "key": action.key, "status": "proposal", "evidence": item_id, "by": why},
        valid_from=now,
        provenance="inferred",
        source_ref=item_id,
        quote=quote,
        confidence=0.5,
    )


async def _propose_change(
    conn: AsyncConnection,
    storyline_id: str,
    task_id: str,
    reason: str,
    ev: dict[str, Any] | None,
    now: datetime,
) -> None:
    """The storyline says a task is over, but not with an exact key or his own word: a proposal for him."""
    exists = await (
        await conn.execute(
            "SELECT 1 FROM assertion WHERE subject_kind = 'task' AND subject_id = %s AND predicate = "
            "'proposed_change' AND valid_to IS NULL AND value->>'reason' = %s",
            (task_id, reason),
        )
    ).fetchone()
    if exists is not None:
        return
    await _assert(
        conn,
        ("task", task_id),
        "proposed_change",
        {"reason": reason, "storyline": storyline_id, "item": ev.get("item_id") if ev else None},
        valid_from=now,
        provenance="inferred",
        source_ref=ev.get("item_id") if ev else None,
        quote=ev.get("quote") if ev else None,
        confidence=0.6,
    )


# ---- undo --------------------------------------------------------------------------------------------------


async def undo_event(
    conn: AsyncConnection, storyline_event_id: str, now: datetime, owner: OwnerContext, by: str = "owner"
) -> bool:
    """Take an event back out of its storyline: the replay runs without it, so the state, the actions and the
    tasks go back to what the rest of the evidence says. The event stays on record (`undone_at`, `undone_by`),
    so do the changes it made (`storyline_change.undone_at`), and the log gets one `undone` row with the net
    effect. The owner's undo is also a correction he made (`corrections`). False when there is no such event
    or it is already undone."""
    row = await (
        await conn.execute(
            "UPDATE storyline_event SET undone_at = %s, undone_by = %s WHERE id = %s AND undone_at IS NULL "
            "RETURNING storyline_id::text, event_id::text, item_id::text, kind",
            (now, by, uuid.UUID(storyline_event_id)),
        )
    ).fetchone()
    if row is None:
        return False
    sid, event_id, item_id, kind = row
    taken = await storyline_changes.mark_undone(conn, storyline_event_id, now, by)
    before = await storyline_changes.snapshot(conn, sid)
    # the task changes this event caused are undone with it: the task reopens
    undone = await (
        await conn.execute(
            "UPDATE task_evidence SET undone_at = %s WHERE event_id = %s "
            "AND undone_at IS NULL AND transition IN ('done', 'cancelled') RETURNING task_id",
            (now, uuid.UUID(event_id) if event_id else None),
        )
    ).fetchall()
    for (task_id,) in undone:
        await conn.execute(
            "UPDATE tasks SET state = 'open', status = 'open', updated_at = %s WHERE id = %s "
            "AND status IN ('done', 'dismissed')",
            (now, task_id),
        )
    await recompute(conn, sid, now, owner)
    after = await storyline_changes.snapshot(conn, sid)
    moved = [a for _, k, a in taken if k in storyline_changes.STATE_KINDS and a is not None]
    log_id = await storyline_changes.write(
        conn,
        storyline_id=sid,
        kind="undone",
        reason="owner_undid" if by == "owner" else "code_undid",
        decided_by="owner" if by == "owner" else "code",
        item_id=item_id,
        event_id=event_id,
        storyline_event_id=storyline_event_id,
        before=moved[-1] if moved else (before.json() if before else None),
        after=after.json() if after else None,
    )
    if by == "owner":
        playbook = await (
            await conn.execute("SELECT kind FROM storyline WHERE id = %s", (uuid.UUID(sid),))
        ).fetchone()
        await corrections.write(
            conn,
            subject_kind="item_event" if event_id else "storyline",
            subject_id=event_id or sid,
            reason="owner_undid",
            at=now,
            was={"kind": storyline_changes.code(kind), "playbook": playbook[0] if playbook else "other"},
            item_id=item_id,
            change_id=log_id,
        )
    return True


async def undo_task_change(
    conn: AsyncConnection, evidence_id: str, now: datetime, owner: OwnerContext
) -> bool:
    """The owner takes back what the engine did to a task (closed it, cancelled it): the event that caused it
    is undone by him, so the engine does not close it again from the same evidence."""
    row = await (
        await conn.execute(
            "SELECT event_id::text, task_id::text FROM task_evidence WHERE id = %s AND undone_at IS NULL",
            (uuid.UUID(evidence_id),),
        )
    ).fetchone()
    if row is None or row[0] is None:
        return False
    event_id, task_id = row
    se = await (
        await conn.execute(
            "SELECT id::text FROM storyline_event WHERE event_id = %s AND undone_at IS NULL",
            (uuid.UUID(event_id),),
        )
    ).fetchone()
    await conn.execute("UPDATE task_evidence SET undone_at = %s WHERE id = %s", (now, uuid.UUID(evidence_id)))
    await conn.execute(
        "UPDATE tasks SET state = 'open', status = 'open', updated_at = %s WHERE id = %s",
        (now, uuid.UUID(task_id)),
    )
    if se is not None:
        await undo_event(conn, se[0], now, owner, "owner")
    return True


async def accept_proposal(
    conn: AsyncConnection, assertion_id: str, now: datetime, owner: OwnerContext
) -> bool:
    """The owner says yes to a proposed change of a task (the re-triage's, or a close the engine held back):
    only then does the task change. Returns whether something changed."""
    row = await (
        await conn.execute(
            "SELECT subject_id, value FROM assertion WHERE id = %s AND subject_kind = 'task' "
            "AND predicate = 'proposed_change' AND valid_to IS NULL",
            (uuid.UUID(assertion_id),),
        )
    ).fetchone()
    if row is None:
        return False
    task_id, value = row
    reason = value.get("reason")
    to = task_machine.next_state("open", reason, hard=False, by_owner=True) if reason else None
    if to is None:
        return False
    await _set_state(conn, task_id, to, now, None, None, to)
    await conn.execute(
        "UPDATE assertion SET valid_to = GREATEST(valid_from, %s), provenance = provenance WHERE id = %s",
        (now, uuid.UUID(assertion_id)),
    )
    await _assert(
        conn,
        ("task", task_id),
        "owner_decision",
        {"accepted": assertion_id, "reason": reason},
        valid_from=now,
        provenance="owner",
        source_ref=None,
        confidence=1.0,
    )
    return True


async def reject_proposal(conn: AsyncConnection, assertion_id: str, now: datetime) -> bool:
    """The owner says no: the proposal ends, and a record says it was his word."""
    row = await (
        await conn.execute(
            "UPDATE assertion SET valid_to = GREATEST(valid_from, %s) WHERE id = %s AND predicate = "
            "'proposed_change' AND valid_to IS NULL RETURNING subject_id",
            (now, uuid.UUID(assertion_id)),
        )
    ).fetchone()
    if row is None:
        return False
    await _assert(
        conn,
        ("task", row[0]),
        "owner_decision",
        {"rejected": assertion_id},
        valid_from=now,
        provenance="owner",
        source_ref=None,
        confidence=1.0,
    )
    return True


async def implied_task(conn: AsyncConnection, event_id: str, italian: bool) -> dict[str, Any] | None:
    """The task a yes to this event would make: the pending owner action its storyline would have with the
    event replayed as the user's own (hard), and did not have before. None when it implies no task."""
    row = await (
        await conn.execute(
            f"SELECT {_EVENT_COLUMNS} FROM item_event e WHERE e.id = %s",  # noqa: S608
            (uuid.UUID(event_id),),
        )
    ).fetchone()  # fmt: skip
    if row is None:
        return None
    item = await load_item(conn, row[1])
    if item is None:
        return None
    ev = event_of(row)
    now = Ev("~", ev.kind, item.sent_at, actor=ev.actor, debtor=ev.debtor, hard=True, when=ev.occurred_at,
             fulfilled_by=ev.fulfilled_by)  # fmt: skip
    member = await (
        await conn.execute(
            "SELECT se.id::text, s.id::text, s.kind, s.entity_id::text, s.standing FROM storyline_event se "
            "JOIN storyline s ON s.id = se.storyline_id WHERE se.event_id = %s AND se.undone_at IS NULL "
            "ORDER BY se.created_at LIMIT 1",
            (uuid.UUID(event_id),),
        )
    ).fetchone()
    waits = False  # its storyline is provisional now: a yes confirms it
    if member is not None:  # evidence on its storyline already: what the yes adds to it
        se_id, sid, playbook, entity_id, standing = member
        cand = _Cand(sid, playbook, "open", entity_id, "key")
        events = [e for e in (await load_events(conn, sid, playbook, entity_id)).events if e.id != se_id]
        waits = standing == "provisional"
    else:
        cand, start, _ = await _where(conn, item, ev, row[18], {})
        if cand is not None:
            playbook, entity_id = cand.playbook, cand.entity_id
            events = (await load_events(conn, cand.id, cand.playbook, cand.entity_id)).events
        elif start is not None:
            playbook, entity_id, events = start, None, []
        else:
            return None
    was = plan(replay(playbook, events), events, provisional=waits)
    wanted = {a.key for a in was.actions if a.status == "task"}
    after = plan(replay(playbook, [*events, now]), [*events, now])
    fresh = next((a for a in after.actions if a.status == "task" and a.key not in wanted), None)
    if fresh is None:
        return None
    ref = await _primary_key(conn, entity_id) if entity_id else None
    who = await _counterpart(conn, cand.id) if cand else ""
    who = who or (item.sender if not item.owner_authored else "")
    due_at, due_kind = _due(fresh.after, fresh.before, "UTC")
    return {
        "title": task_title(fresh.key, who=who, ref=ref, italian=italian),
        "due_at": due_at,
        "due_kind": "none" if due_at is None else "datetime" if due_kind != "date" else "date",
    }


async def accept_forse(
    conn: AsyncConnection, event_id: str, now: datetime, owner: OwnerContext
) -> tuple[str | None, list[str]]:
    """The user's yes to an item of the Forse lane: the event is now their act. It joins the storyline it
    belongs to (or opens the one its kind starts) with a hard link and is replayed, so the state moves and its
    task is made. The storyline event's id (None when there is nothing to attach it to) and the tasks made."""
    row = await (
        await conn.execute(f"SELECT {_EVENT_COLUMNS}, e.tier, e.reason FROM item_event e WHERE e.id = %s",  # noqa: S608
                           (uuid.UUID(event_id),))
    ).fetchone()  # fmt: skip
    if row is None:
        return None, []
    item = await load_item(conn, row[1])
    if item is None:
        return None, []
    ev = event_of(row)
    snaps: dict[str, storyline_changes.Snap | None] = {}
    touched: dict[str, Touch] = {}
    member = await (
        await conn.execute(
            "SELECT id::text, storyline_id::text FROM storyline_event WHERE event_id = %s "
            "AND undone_at IS NULL "
            "ORDER BY created_at LIMIT 1",
            (uuid.UUID(event_id),),
        )
    ).fetchone()
    if member is not None:
        # evidence already on its storyline (it waits there, or it opened a provisional one): the yes makes
        # it the user's act, hard; replayed, it confirms the storyline it opened
        se_id, sid = member
        snaps[sid] = await storyline_changes.snapshot(conn, sid)
        await _record(conn, event_id, top_lane(), "owner_yes", "hard", sid)
        await conn.execute(
            "UPDATE storyline_event SET pending = NULL, shown = false WHERE id = %s", (uuid.UUID(se_id),)
        )
        await _assert(
            conn,
            ("storyline", sid),
            "owner_decision",
            {"accepted_event": event_id},
            valid_from=now,
            provenance="owner",
            source_ref=item.id,
            confidence=1.0,
        )
        touched[sid] = Touch("owner", "hard", events={se_id: event_id}, acts=True)
        done = await settle(
            conn, Cause(item.id, "owner", {event_id: "hard"}), touched, snaps, now, owner, tasks=True
        )
        return se_id, [t for _, _, tally in done.values() for t in tally.created]
    cand, start, _ = await _where(conn, item, ev, row[18], {})
    entity_id = row[18]
    if cand is None and start is None:
        return None, []
    await _record(conn, event_id, top_lane(), "owner_yes", "hard", cand.id if cand else None)
    if cand is None:
        assert start is not None
        cand = await _new_storyline(conn, item, start, entity_id)
        snaps[cand.id] = None
        entity_id = cand.entity_id
        await conn.execute(
            "UPDATE item_event SET entity_id = %s, storyline_id = %s WHERE id = %s",
            (entity_id, uuid.UUID(cand.id), uuid.UUID(event_id)),
        )
    await _land(conn, item, ev, event_id, cand, entity_id, shown=False, snaps=snaps, touched=touched)
    await _assert(
        conn,
        ("storyline", cand.id),
        "owner_decision",
        {"accepted_event": event_id},
        valid_from=now,
        provenance="owner",
        source_ref=item.id,
        confidence=1.0,
    )
    done = await settle(
        conn, Cause(item.id, "owner", {event_id: "hard"}), touched, snaps, now, owner, tasks=True
    )
    made = [t for _, _, tally in done.values() for t in tally.created]
    return next(iter(touched[cand.id].events), None), made


async def accept_transition(
    conn: AsyncConnection, assertion_id: str, now: datetime, owner: OwnerContext
) -> bool:
    """The owner says yes to a transition the rules held back (a closing with no exact key): his word makes
    the item's link a hard one, and the replay runs again. False when there is no such proposal."""
    row = await (
        await conn.execute(
            "SELECT subject_id, value FROM assertion WHERE id = %s AND subject_kind = 'storyline' "
            "AND predicate = 'proposed_transition' AND valid_to IS NULL",
            (uuid.UUID(assertion_id),),
        )
    ).fetchone()
    if row is None:
        return False
    storyline_id, value = row
    head = await (
        await conn.execute("SELECT entity_id::text FROM storyline WHERE id = %s", (uuid.UUID(storyline_id),))
    ).fetchone()
    if head is None or head[0] is None or not (value.get("item") or value.get("storyline_event")):
        return False
    if value.get("storyline_event"):
        # his yes makes the proposal his act: it is replayed from now on, and the lane it came through says so
        await conn.execute(
            "UPDATE item_event SET tier = %s, reason = 'owner_yes' WHERE id = (SELECT event_id FROM "
            "storyline_event WHERE id = %s)",
            (top_lane(), uuid.UUID(value["storyline_event"])),
        )
        await conn.execute(
            "UPDATE storyline_event SET shown = false WHERE id = %s", (uuid.UUID(value["storyline_event"]),)
        )
    source = None
    if value.get("item"):
        found = await (
            await conn.execute("SELECT source FROM source_item WHERE id = %s", (uuid.UUID(value["item"]),))
        ).fetchone()
        source = found[0] if found else None
    if source == "chat" or not value.get("item"):
        # the owner's own chat words: his yes names the storyline the words were about
        await conn.execute(
            "UPDATE item_event SET grade = 'hard' WHERE id = (SELECT event_id FROM storyline_event "
            "WHERE id = %s)",
            (uuid.UUID(value["storyline_event"]),),
        )
    else:
        await _edge(
            conn,
            "hard",
            ("item", value["item"]),
            ("entity", head[0]),
            "owner_confirmed",
            decided_by="owner",
            reason="the owner confirmed it",
            confidence=1.0,
        )
    await _assert(
        conn,
        ("storyline", storyline_id),
        "owner_decision",
        {"accepted": assertion_id, "to": value.get("to")},
        valid_from=now,
        provenance="owner",
        source_ref=value.get("item"),
        confidence=1.0,
    )
    await recompute(conn, storyline_id, now, owner)
    return True


# ---- one item, end to end ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Cause:
    """What caused a settle: the item, and the grade of each of its events (by event id), for the log."""

    item_id: str
    decided_by: str  # code | owner
    grades: dict[str, str] = field(default_factory=dict)


async def settle(
    conn: AsyncConnection,
    cause: Cause,
    touches: dict[str, Touch],
    snaps: dict[str, storyline_changes.Snap | None],
    now: datetime,
    owner: OwnerContext,
    *,
    tasks: bool = True,
    effects: Sequence[Effect] = (),
) -> dict[str, tuple[Replay, Plan, Tally]]:
    """Replay each storyline the item touched, and log what the item changed in it: one `storyline_change` row
    for each change (the storyline opened, its state moved or ended, a task made, done or called off, a
    closing held back, an effect noted). The replay is the truth; the rows say which item moved what."""
    got: dict[str, tuple[Replay, Plan, Tally]] = {}
    for sid in sorted(touches):
        result = await recompute(conn, sid, now, owner, tasks=tasks)
        if result is None:
            continue
        got[sid] = result
        rep, _, tally = result
        touch = touches[sid]
        after = await storyline_changes.snapshot(conn, sid)
        before = snaps.get(sid)
        first_se, first_event = next(iter(touch.events.items()), (None, None))
        mark = _Mark(conn, cause, touch, sid)
        if after is not None and (touch.opened or before is None or before.state != after.state):
            ended = _terminal_state(after.state, await _playbook_of(conn, sid)) != "open"
            kind = "opened" if touch.opened or before is None else ("closed" if ended else "state")
            reason = {"key": "key_match", "thread": "same_thread", "owner": "owner_said"}.get(touch.via)
            await mark.log(
                kind,
                storyline_changes.code(reason or touch.via),
                before.json() if before else None,
                after.json(),
                first_se,
                first_event,
            )
        for move in tally.moves:
            task = {"task": storyline_changes.code(move.intent)}
            made = move.kind == "task_created"
            await mark.log(
                move.kind,
                storyline_changes.code(move.reason),
                None if made else task,
                task if made else None,
                first_se,
                first_event,
            )
        for held in rep.held:
            if held.event_id in touch.events:
                state = after.json() if after else None
                await mark.log(
                    "held", "held_no_exact_key", state, state, held.event_id, touch.events[held.event_id]
                )
    for eff in effects:
        if eff.storyline_id in touches:
            touch = touches[eff.storyline_id]
            first_se, first_event = next(iter(touch.events.items()), (None, None))
            await _Mark(conn, cause, touch, eff.storyline_id).log(
                "effect",
                storyline_changes.code(f"effect_{eff.key}"),
                None,
                {"kind": storyline_changes.code(eff.kind), "key": storyline_changes.code(eff.key)},
                first_se,
                first_event,
            )
    return got


@dataclass
class _Mark:
    """One settle's way of writing a change row: the cause and the touch are the same for every row."""

    conn: AsyncConnection
    cause: Cause
    touch: Touch
    storyline_id: str

    async def log(
        self,
        kind: str,
        reason: str,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        storyline_event_id: str | None,
        event_id: str | None,
    ) -> None:
        await storyline_changes.write(
            self.conn,
            storyline_id=self.storyline_id,
            kind=kind,
            reason=reason,
            decided_by=self.cause.decided_by,
            item_id=self.cause.item_id,
            event_id=event_id,
            storyline_event_id=storyline_event_id,
            before=before,
            after=after,
            evidence={
                "item": self.cause.item_id,
                "event": event_id,
                "chunks": [0],
                "grade": self.cause.grades.get(event_id or "", self.touch.grade),
            },
        )


async def _playbook_of(conn: AsyncConnection, storyline_id: str) -> str:
    row = await (
        await conn.execute("SELECT kind FROM storyline WHERE id = %s", (uuid.UUID(storyline_id),))
    ).fetchone()
    return str(row[0]) if row else "other"


async def ingest(
    conn: AsyncConnection,
    item: Item,
    found: Understood,
    now: datetime,
    owner: OwnerContext,
    *,
    tasks: bool = True,
) -> Outcome:
    """Everything one item does: its events stored, linked, attached to storylines, the storylines
    replayed and logged, their tasks projected (unless `tasks` is False: the re-triage only proposes). Run it
    inside the caller's transaction."""
    out = Outcome()
    stored = await store(conn, item, found)
    out.events = len(stored)
    snaps: dict[str, storyline_changes.Snap | None] = {}
    alike = await look_alike(conn, item)
    entity_id = None if alike else await link(conn, item, found, stored)
    touches = await attach(
        conn, item, stored, entity_id, risky=bool(alike), snaps=snaps, instruction=found.injected
    )
    await reopen_snoozed(conn, item.source, item.thread_id)
    for sid, touch in (await rejudge(conn, item, entity_id, snaps, alike=bool(alike))).items():
        if sid in touches:
            touches[sid].events.update(touch.events)
            touches[sid].acts = touches[sid].acts or touch.acts
        else:
            touches[sid] = touch
    if alike:
        await note_risk(conn, item, "suspicious_sender", None, alike)
        await conn.execute("UPDATE source_item SET trust = 'lookalike' WHERE id = %s", (uuid.UUID(item.id),))
        out.risks += 1
    if found.injected:
        quote = next((e.evidence for e in found.effects if e.key == "injection_attempt"), None)
        await note_risk(conn, item, "injection_attempt", quote, sorted(touches))
        out.risks += 1
    effects: list[Effect] = []
    if any(t.acts for t in touches.values()):
        effects = await note_effects(conn, item, found, sorted(s for s, t in touches.items() if t.acts))
    if not touches and stored and not alike:
        await propose_soft(conn, item, found)
    if entity_id is not None and not alike:
        for sid, touch in (await adopt(conn, entity_id, snaps)).items():
            if sid in touches:
                touches[sid].events.update(touch.events)
            else:
                touches[sid] = touch
    if touches:
        from pisa.services import storyline_chat  # the user's words kept before their storyline (no cycle)

        for sid, touch in (await storyline_chat.place_pending(conn, snaps)).items():
            if sid in touches:
                touches[sid].events.update(touch.events)
            else:
                touches[sid] = touch
    if not alike:
        await read_in_thread(conn, item, bool(stored), sorted(touches))
    grades = {event_id: t.grade for t in touches.values() for event_id in t.events.values()}
    done = await settle(
        conn, Cause(item.id, "code", grades), touches, snaps, now, owner, tasks=tasks, effects=effects
    )
    for _, _, tally in done.values():
        out.tasks_created += len(tally.created)
        out.tasks_changed += tally.changed
        out.proposals += tally.proposals
        out.task_ids += tally.created
    out.storylines = sorted(touches)
    await source_items.mark_read(conn, item.id, now)
    return out
