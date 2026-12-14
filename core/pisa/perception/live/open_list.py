"""The open list (D-188): "what's still open from my mail?", the read behind the chat tool `open_matters`.

The matters that are open, and those that closed in the last `CLOSED_DAYS` days: for each, its kind, the other
party's name, its state, what it waits for and by when, and the mails it rests on (`email:<id>`, the ref the
app opens in its existing mail view). A pull: it answers only when the user asks, it is no card and no push,
so the cards' gate does not apply; it needs the opt-in on (`PerceptionLive.open_matters`). It writes
nothing and nothing acts on it.

Only the user's own matters are listed: those a clean opening stands under (`cards._clean_opening`, the bar of
the day page's lines: the matter is confirmed, or its opening step has a clean support of the user's own or of
an anchored author), never a matter only an unanchored sender states. The party's name is outside text, read
from the matter's role, cut to `NAME_MAX` characters on one line; the tool that serves it marks it so. Nothing
here logs.
"""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception.live import cards
from pisa.perception.store.questions import Labels

CLOSED_DAYS = 7  # a closed matter stays listed this long
NAME_MAX = 80  # the other party's name, as the mail wrote it, cut here
SOURCES_MAX = 5  # the mails named for a matter, the newest first
PARTY_ROLES = ("seller", "venue", "counterpart", "carrier", "waiting_on")  # who the other party is, in order
_BREAKS = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")

_MATTERS = """
    SELECT n.id, n.type, h.state, h.status, h.who_owes,
           (SELECT max(s.t_event) FROM perception.matter_state s WHERE s.matter_id = n.id AND s.applied),
           (SELECT s.event_id FROM perception.matter_state s WHERE s.matter_id = n.id ORDER BY s.seq LIMIT 1)
    FROM perception.node n JOIN perception.matter_head h ON h.matter_id = n.id
    WHERE n.class = 'matter' AND n.canonical_id = n.id AND n.status <> 'retired' AND h.status <> 'archived'
"""
_NAME = """
    SELECT r.label, f.value_shown
    FROM perception.edge r JOIN perception.node b ON b.id = r.to_id
    JOIN perception.facet f ON f.node_id = b.canonical_id AND f.name = 'name' AND upper_inf(f.sys)
    WHERE r.from_id = %s AND r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys)
      AND b.status <> 'retired' AND f.value_shown IS NOT NULL
"""
_WAITS = """
    SELECT x.event_type, x.from_role, upper(x.time_window), x.on_miss
    FROM perception.expectation x
    WHERE x.matter_id = %s AND x.state IN ('open', 'missed')
    ORDER BY (x.on_miss = 'ignore'), upper(x.time_window) NULLS LAST, x.id
"""
_SOURCES = """
    SELECT DISTINCT i.source_ref, o.t_captured
    FROM perception.edge e
    JOIN perception.support s ON (s.target_kind = 'edge' AND s.target_id = e.edge_id)
                              OR (s.target_kind = 'node' AND s.target_id = e.from_id)
    JOIN perception.observation o ON o.id = s.observation_id AND o.sense = 'mail'
    JOIN perception.intake i ON i.sense = 'mail' AND i.observation_id = o.id
    WHERE e.to_id = %s AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
    ORDER BY o.t_captured DESC, i.source_ref
"""


def _name(conn: psycopg.Connection, matter: UUID) -> str | None:
    found = {str(label): str(shown) for label, shown in conn.execute(_NAME, (matter,)).fetchall()}
    for role in PARTY_ROLES:
        if role in found and (shown := _BREAKS.sub(" ", found[role]).strip()):
            return shown[:NAME_MAX]
    return None


def _waits(
    conn: psycopg.Connection, matter: UUID, playbook: str, lang: str, labels: Labels, zone: str
) -> dict[str, Any] | None:
    """What the matter waits for: the next step its open line awaits, who owes it (`you` or `other`) and the
    day it is due, when its window has an end."""
    row = conn.execute(_WAITS, (matter,)).fetchone()
    if row is None:
        return None
    event, role, due, _ = row
    first = str(event).split("|")[0]
    try:
        shown = labels.event(playbook, first, lang)
    except KeyError:
        return None
    return {
        "event": first,
        "label": shown,
        "by": "you" if role == "owner" else "other",
        "due_on": None if due is None else due.astimezone(ZoneInfo(zone)).date().isoformat(),
    }


def read(
    conn: psycopg.Connection, now: datetime, lang: str, *, labels: Labels, types: GraphTypes, zone: str
) -> dict[str, Any]:
    """`{"items": [...], "day": ...}`: the open matters first (the soonest due first), then those closed in
    the last `CLOSED_DAYS` days (the latest first). Writes nothing."""
    lang = "it" if lang.lower().startswith("it") else "en"
    since = now - timedelta(days=CLOSED_DAYS)
    items: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for matter, type_, state, status, _owes, last, opened_by in conn.execute(_MATTERS).fetchall():
        decl = types.matter_of(type_)
        if decl is None or opened_by is None:
            continue
        closed = status == "closed"
        if closed and (last is None or last < since):
            continue
        if cards._clean_opening(conn, matter, opened_by, types) is None:  # pyright: ignore[reportPrivateUsage]
            continue
        kind = decl.matter.kind
        try:
            shown = labels.state(kind, state, lang)
        except KeyError:  # `@new`: their own report that opened the matter and moved nothing yet
            shown = None
        waits = None if closed else _waits(conn, matter, kind, lang, labels, zone)
        refs = [f"email:{r[0]}" for r in conn.execute(_SOURCES, (matter,)).fetchall()][:SOURCES_MAX]
        item = {
            "matter_id": str(matter),
            "kind": kind,
            "party": _name(conn, matter),
            "state": state,
            "state_label": shown,
            "open": not closed,
            "waits_for": waits,
            "closed_on": last.astimezone(ZoneInfo(zone)).date().isoformat() if closed and last else None,
            "closed_at": last if closed else None,
            "sources": refs,
        }
        due = date.max if waits is None or waits["due_on"] is None else date.fromisoformat(waits["due_on"])
        latest = (last or datetime.min.replace(tzinfo=UTC)).date()
        items.append(((1, -latest.toordinal(), kind) if closed else (0, due.toordinal(), kind), item))
    items.sort(key=lambda pair: pair[0])
    return {"items": [item for _, item in items], "day": now.astimezone(ZoneInfo(zone)).date().isoformat()}


EMPTY = "Nothing is open from their mail."
HEADER = (
    "Open from their mail, and closed in the last {days} days (each line ends with the mails it rests on):"
)
NOTHING_WAITED = "nothing is awaited"
LINE = "- {kind} with {party}: {state}; {waits}; mails: {mails}"
WAITS = "waits for {event} from {by}{due}"
BY = {"you": "them", "other": "the other side"}
DUE = " by {day}"
CLOSED = "closed on {day}"
UNKNOWN = "someone not named"
REPORTED = "reported by them, not confirmed yet"


def lines(found: dict[str, Any]) -> str:
    """The list as the tool says it: one line for each matter, plain words from code and the party's name as
    the mail wrote it (outside text: the tool is marked so)."""
    items = found.get("items") or []
    if not items:
        return EMPTY
    out = [HEADER.format(days=CLOSED_DAYS)]
    for it in items:
        waits = it["waits_for"]
        if not it["open"]:
            tail = CLOSED.format(day=it["closed_on"])
        elif waits is None:
            tail = NOTHING_WAITED
        else:
            due = DUE.format(day=waits["due_on"]) if waits["due_on"] else ""
            tail = WAITS.format(event=waits["label"], by=BY[waits["by"]], due=due)
        out.append(
            LINE.format(
                kind=it["kind"],
                party=it["party"] or UNKNOWN,
                state=it["state_label"],
                waits=tail,
                mails=", ".join(it["sources"]) or "-",
            )
        )
    return "\n".join(out)


__all__ = ["CLOSED_DAYS", "NAME_MAX", "lines", "read"]
