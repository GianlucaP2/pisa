"""The owner's chat moves storylines (LIFE-GRAPH section 7: chat episodes; V017-DESIGN 2.12).

"Ho già spedito" and "l'ho pagato" are events from the owner, as a courier's mail is one from the courier.
There is no extraction call: the conversation model calls the tool with an event's own fields, and this builds
the `Extraction` of a turn (`domain/chat_turn`) and runs the same gate as mail (`gate.check`). When the gate
keeps the event, the owner's turn is a `source_item` (source chat, one chunk: his words), the event is an
`item_event` (its `grade` says whether his words named the storyline), it joins the storyline as a
`storyline_event`, and the storyline is replayed and logged (`storylines.settle`, decided by the owner) the
same way mail moves it. Nothing else changes the engine: the same rules close nothing without a hard link.

Code decides, never the model (`progress`), and no word of any language is read:
- the gate keeps the event only if the quote is the owner's own words of this turn, the kind is one an owner
  may author, and the status is the one the kind's act asserts: a question, a plan or a no steps nothing;
- the storyline is one that the event would move; when more than one would move and the words name none of
  them, nothing is written (the user is asked);
- the words name a storyline by its exact key, the other side's stored name, or by being the only open one
  (`domain/chat_turn.names`); a closing they don't name stays a proposal (the engine holds it);
- an undo (`kind` "undo", with the owner's words quoted) undoes the last chat event of that storyline;
- words about something no open storyline takes yet (the user says "I already answered the shop" before that
  mail is read) are never lost: they are kept as pending evidence (`_keep`), and join their storyline when it
  opens (`place_pending`), judged at their own place in time.
Nothing here reads the clock to close anything. Run it inside the caller's transaction.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection

from pisa.domain import chat_turn, gate, linking
from pisa.domain.cards import state_word
from pisa.domain.playbooks import ACCEPTS, CATALOG, Ev, Replay, replay
from pisa.services import source_items, storyline_changes, storyline_views, storylines
from pisa.services.storylines import OwnerContext, Read

OPEN_MAX = 30  # open storylines looked at for one event


@dataclass(frozen=True)
class Progress:
    """What the tool says. `done`: an event was written (or taken back)."""

    done: bool
    text: str
    event_id: str | None = None


def _no(text: str) -> Progress:
    return Progress(False, text)


async def _open(conn: AsyncConnection) -> list[Read]:
    rows = await (
        await conn.execute(
            "SELECT id::text FROM storyline WHERE state IN ('open', 'waiting') "
            "ORDER BY updated_at DESC, id LIMIT %s",
            (OPEN_MAX,),
        )
    ).fetchall()
    out: list[Read] = []
    for (sid,) in rows:
        got = await storylines.read(conn, sid)
        if got is not None and got.events:
            out.append(got)
    return out


async def _keys(conn: AsyncConnection, entity_id: str | None) -> list[str]:
    if entity_id is None:
        return []
    rows = await (
        await conn.execute(
            "SELECT verbatim_source, value FROM entity_key WHERE entity_id = %s", (uuid.UUID(entity_id),)
        )
    ).fetchall()
    return [str(x) for row in rows for x in row if x]


async def _names_of_other_side(conn: AsyncConnection, storyline_id: str) -> list[str]:
    rows = await (
        await conn.execute(
            "SELECT DISTINCT m.from_name, m.from_address FROM storyline_event se "
            "JOIN source_item i ON i.id = se.item_id "
            "JOIN email_messages m ON i.source = 'mail' AND m.id = i.source_ref WHERE se.storyline_id = %s "
            "AND se.undone_at IS NULL AND NOT m.owner_authored",
            (uuid.UUID(storyline_id),),
        )
    ).fetchall()
    out: list[str] = []
    for name, address in rows:
        if name:
            out.append(str(name))
        if address and (brand := linking.brand_of(address)):
            out.append(brand)
    return out


def _moves(got: Read, kind: str, now: datetime, earlier: Sequence[Ev] | None = None) -> bool:
    """The owner's event would change this storyline: its state, what is held for his yes, a payment made, a
    request settled. `earlier`: the storyline's events it is judged after (all of them by default)."""
    if kind not in ACCEPTS[got.playbook]:
        return False
    new = Ev("chat-new", kind, now, actor="owner", debtor="none", hard=True, source_trust="owner")
    events = got.events if earlier is None else list(earlier)
    after = replay(got.playbook, [*events, new])
    before: Replay = got.replay if earlier is None else replay(got.playbook, events)
    return (
        after.state != before.state
        or after.flags != before.flags
        or after.request_open != before.request_open
        or after.step_open != before.step_open
        or len(after.held) != len(before.held)
    )


async def resolve(conn: AsyncConnection, ref: str, open_: list[Read]) -> Read | None:
    """The open storyline a card's ref or a key names: `s` and the start of its id, or one of its keys as
    the mail wrote it (case aside). None when none or more than one does."""
    text = ref.strip().strip("[]«»\"'` ")
    if not text:
        return None
    lowered = text.lower()
    if lowered.startswith("s") and len(lowered) > 3:
        hits = [g for g in open_ if g.storyline_id.replace("-", "").startswith(lowered[1:])]
        if hits:
            return hits[0] if len(hits) == 1 else None
    found: list[Read] = []
    for g in open_:
        if lowered in [k.lower() for k in await _keys(conn, g.entity_id)]:
            found.append(g)
    return found[0] if len(found) == 1 else None


_REFUSED = {
    "quote_not_verbatim": "the quote is not the user's own words this turn.",
    "unknown_kind": "that is not something the user's words can say about a storyline.",
    "kind_not_in_playbook": "that is not something the user's words can say about a storyline.",
    "wrong_author": "that is not something the user's words can say about a storyline.",
}


async def progress(
    conn: AsyncConnection,
    *,
    event: chat_turn.ChatEvent,
    words: str,
    turn: str,
    now: datetime,
    owner: OwnerContext,
) -> Progress:
    """Record what the owner said happened (or take it back), or say why not. `words`: the owner's words this
    turn; `turn`: the chat turn's reference; `event.refers_to`: a card's ref or a key."""
    if gate.quoted_in(event.quote, words) is None:
        return _no("Not recorded: the quote is not the user's own words this turn.")
    open_ = await _open(conn)
    chosen = await resolve(conn, event.refers_to, open_)
    if chosen is None:
        if event.kind != chat_turn.UNDO and not any(event.kind in ACCEPTS[g.playbook] for g in open_):
            return await _keep(conn, event=event, words=words, turn=turn, now=now, owner=owner)
        return _no("Not recorded: no one open storyline has that ref or key. Use a ref from the cards.")
    if event.kind == chat_turn.UNDO:
        return await _undo(conn, chosen, now, owner)
    slots = {f"o{n}": gate.Slot(g.storyline_id, g.playbook, ()) for n, g in enumerate(open_, 1)}
    slot = next(k for k, v in slots.items() if v.storyline == chosen.storyline_id)
    seen = gate.Seen(True, now, owner.tz)
    chunk = chat_turn.Words(words)
    got = chat_turn.extraction(
        event, chunk, playbook=chosen.playbook, slot=slot, lang="it" if owner.italian else "en"
    )
    found = gate.check(seen, [chunk], slots, got)
    if not found.events:
        why = found.dropped[0][1] if found.dropped else "no_event"
        return _no(f"Not recorded: {_REFUSED.get(why, f'the words do not back that event ({why}).')}")
    ev = found.events[0]
    if not ev.asserted:
        return _no("Not recorded: the user's words don't say it happened (a question, a plan or a no).")
    if ev.storyline != chosen.storyline_id:
        return _no(f"Not recorded: it changes nothing in [{storyline_views.ref_of(chosen.storyline_id)}].")
    kind = ev.kind
    at = ev.occurred_at or now
    movers = [g for g in open_ if _moves(g, kind, now)]
    if chosen not in movers:
        return _no(f"Not recorded: it changes nothing in [{storyline_views.ref_of(chosen.storyline_id)}].")
    hard = len(open_) == 1 or chat_turn.names(
        words,
        keys=await _keys(conn, chosen.entity_id),
        who=await _names_of_other_side(conn, chosen.storyline_id),
    )
    if len(movers) > 1 and not hard:
        refs = ", ".join(f"[{storyline_views.ref_of(g.storyline_id)}]" for g in movers)
        return _no(f"Not recorded: more than one storyline could be this ({refs}). Ask the user which one.")
    sid = chosen.storyline_id
    snaps = {sid: await storyline_changes.snapshot(conn, sid)}
    item_id = await source_items.store_chat_turn(conn, turn=turn, words=words, now=now)
    await source_items.set_labels(conn, item_id, [(0, got.labels[0].label, "new")])
    grade = "hard" if hard else "structural"
    row = await (
        await conn.execute(
            "INSERT INTO item_event (item_id, kind, playbook, status, conditional, actor, debtor, "
            "chunk_ids, quote, when_expr, occurred_at, confidence, grade) "
            "VALUES (%s, %s, %s, %s, %s, 'owner', %s, %s, %s, %s, %s, 'high', %s) RETURNING id::text",
            (
                uuid.UUID(item_id),
                kind,
                ev.playbook,
                ev.status,
                ev.conditional,
                ev.debtor,
                [0],
                ev.quote,
                ev.when_expr,
                at,
                grade,
            ),
        )
    ).fetchone()
    assert row is not None
    chat_event = row[0]
    row = await (
        await conn.execute(
            "INSERT INTO storyline_event (storyline_id, kind, item_id, event_id, occurred_at, confidence) "
            "VALUES (%s, %s, %s, %s, %s, 1.0) RETURNING id::text",
            (uuid.UUID(sid), kind, uuid.UUID(item_id), uuid.UUID(chat_event), at),
        )
    ).fetchone()
    assert row is not None
    event_id = row[0]
    touch = storylines.Touch("owner", grade, events={event_id: chat_event})
    settled = await storylines.settle(
        conn,
        storylines.Cause(item_id, "owner", {chat_event: grade}),
        {sid: touch},
        snaps,
        now,
        owner,
    )
    done = settled.get(sid)
    assert done is not None
    rep = done[0]
    ref_text = f"[{storyline_views.ref_of(chosen.storyline_id)}]"
    if any(h.event_id == event_id for h in rep.held):
        return Progress(
            True,
            f"Recorded on {ref_text}: {kind}. It would close the storyline, but the user's words don't name "
            "it, so it stays a proposal: ask them to confirm which one they mean.",
            event_id,
        )
    return Progress(
        True,
        f"Recorded on {ref_text}: {kind}. Now: {state_word(rep.state or 'open', False)}. "
        'To take it back, call storyline_progress with kind "undo" when the user says so.',
        event_id,
    )


async def _keep(
    conn: AsyncConnection,
    *,
    event: chat_turn.ChatEvent,
    words: str,
    turn: str,
    now: datetime,
    owner: OwnerContext,
) -> Progress:
    """No open storyline takes this kind yet (its mail is not read yet): the user's words, checked by the same
    gate, are kept as pending evidence with no storyline. `place_pending` joins them to it when it opens."""
    playbook = next((n for n, pb in CATALOG.playbooks.items() if event.kind in pb.kinds), None)
    if playbook is None:
        return _no(f"Not recorded: {_REFUSED['unknown_kind']}")
    chunk = chat_turn.Words(words)
    got = chat_turn.extraction(
        event, chunk, playbook=playbook, slot="new", lang="it" if owner.italian else "en"
    )
    found = gate.check(gate.Seen(True, now, owner.tz), [chunk], {}, got)
    if not found.events:
        why = found.dropped[0][1] if found.dropped else "no_event"
        return _no(f"Not recorded: {_REFUSED.get(why, f'the words do not back that event ({why}).')}")
    ev = found.events[0]
    if not ev.asserted:
        return _no("Not recorded: the user's words don't say it happened (a question, a plan or a no).")
    item_id = await source_items.store_chat_turn(conn, turn=turn, words=words, now=now)
    await source_items.set_labels(conn, item_id, [(0, got.labels[0].label, "new")])
    row = await (
        await conn.execute(
            "INSERT INTO item_event (item_id, kind, playbook, status, conditional, actor, debtor, "
            "chunk_ids, quote, when_expr, occurred_at, confidence, tier, reason) "
            "VALUES (%s, %s, %s, %s, %s, 'owner', %s, %s, %s, %s, %s, 'high', %s, 'unplaced') "
            "RETURNING id::text",
            (
                uuid.UUID(item_id),
                ev.kind,
                ev.playbook,
                ev.status,
                ev.conditional,
                ev.debtor,
                [0],
                ev.quote,
                ev.when_expr,
                ev.occurred_at or now,
                storylines.quiet_lane(),
            ),
        )
    ).fetchone()
    assert row is not None
    return Progress(
        True,
        f"Kept: {ev.kind}. No storyline Pisa follows is about it yet; it joins its storyline when that "
        "arrives.",
        row[0],
    )


async def place_pending(
    conn: AsyncConnection, snaps: dict[str, storyline_changes.Snap | None]
) -> dict[str, storylines.Touch]:
    """The user's words kept before their storyline existed (`_keep`) join it, once it is open: the one open
    storyline that takes the kind, began before the words were said, and that they move at their own place in
    time. The words name it (its key, the other side's name, or it is the only one open): a hard link, as in
    `progress`; else structural. With more than one such storyline and no name, they keep waiting. How the
    storylines were touched (`snaps`: their state before, filled in here)."""
    rows = await (
        await conn.execute(
            "SELECT e.id::text, e.item_id::text, e.kind, coalesce(e.occurred_at, i.occurred_at), "
            "coalesce((SELECT c.text FROM source_chunk c WHERE c.item_id = i.id ORDER BY c.idx LIMIT 1), '') "
            "FROM item_event e JOIN source_item i ON i.id = e.item_id "
            "WHERE i.source = 'chat' AND e.storyline_id IS NULL AND e.reason = 'unplaced' "
            "ORDER BY i.occurred_at, e.id"
        )
    ).fetchall()
    touched: dict[str, storylines.Touch] = {}
    if not rows:
        return touched
    open_ = await _open(conn)
    for event_id, item_id, kind, at, words in rows:
        movers = [
            g
            for g in open_
            if g.events
            and min(e.at for e in g.events) <= at
            and _moves(g, kind, at, [e for e in g.events if e.at < at])
        ]
        named = [
            g
            for g in movers
            if len(open_) == 1
            or chat_turn.names(
                words,
                keys=await _keys(conn, g.entity_id),
                who=await _names_of_other_side(conn, g.storyline_id),
            )
        ]
        chosen = named[0] if len(named) == 1 else movers[0] if len(movers) == 1 else None
        if chosen is None:
            continue
        grade = "hard" if chosen in named else "structural"
        sid = chosen.storyline_id
        if sid not in snaps:
            snaps[sid] = await storyline_changes.snapshot(conn, sid)
        await conn.execute(
            "UPDATE item_event SET storyline_id = %s, grade = %s WHERE id = %s",
            (uuid.UUID(sid), grade, uuid.UUID(event_id)),
        )
        row = await (
            await conn.execute(
                "INSERT INTO storyline_event (storyline_id, kind, item_id, event_id, occurred_at, "
                "confidence) VALUES (%s, %s, %s, %s, %s, 1.0) RETURNING id::text",
                (uuid.UUID(sid), kind, uuid.UUID(item_id), uuid.UUID(event_id), at),
            )
        ).fetchone()
        assert row is not None
        touched.setdefault(sid, storylines.Touch("owner", grade, acts=True)).events[row[0]] = event_id
    return touched


async def _undo(conn: AsyncConnection, chosen: Read, now: datetime, owner: OwnerContext) -> Progress:
    row = await (
        await conn.execute(
            "SELECT se.id::text FROM storyline_event se JOIN source_item i ON i.id = se.item_id "
            "WHERE se.storyline_id = %s AND i.source = 'chat' AND se.undone_at IS NULL "
            "ORDER BY se.created_at DESC, se.id DESC LIMIT 1",
            (uuid.UUID(chosen.storyline_id),),
        )
    ).fetchone()
    if row is None:
        return _no("Not undone: the user has said nothing about that storyline in chat.")
    await storylines.undo_event(conn, row[0], now, owner, "owner")
    return Progress(True, f"Taken back on [{storyline_views.ref_of(chosen.storyline_id)}].", row[0])
