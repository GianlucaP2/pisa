"""What the app shows of perception: a question's card and the day page's "maybe late" lines (design 5.2 to
5.5).

**Strict (D14).** Every word a card or a line carries is pisa's own: a template of `catalog/questions.toml`,
a label of `catalog/labels.toml`, a day, a weekday, a time or an amount rendered by code from a stored,
normalised value, a count. Never a subject, a quote, a display name, an address or a domain, a shop, product
or person name, a key (an order or tracking number), a URL, a model's `reason` or `label`. Where a mail is
the source, the card names it by a label ("A mail of 9 Dec from a verified sender") and a `ref` the app
opens in its existing mail view, where outside text is shown under that view's own rules. The app shows
every string as plain text.

**Pure reads.** `render`, `listing` and `maybe_late` write nothing and release nothing: a question is
released only by the worker's passes (`store.questions.release`), so opening the app twice changes nothing.

**What is never shown** (design 5.5): an `identity` or an `overdue` question (the config's `kinds`, D15); a
contradiction that is not about a date or an amount code can show; a step only an unanchored sender states
(the question manager never makes it a question, and `maybe_late` never lists a wait whose opening step only
such a sender states), except the step that would end a wait: `store.questions` releases a `confirm_step`
question for it (`wait_claim`, A1's W8-3 ruling), and its card carries the `only_sender` note.

Each function takes the caller's open connection, the catalog's `Config`, `Labels` and `GraphTypes`, and the
user's zone. Nothing here logs.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception.store import party, questions, replay
from pisa.perception.store.questions import Config, Labels

LATE_DAYS = 3  # a line is listed for this long after the alarm was raised
LATE_MAX = 3  # at most this many lines
LANGS = questions.LANGS


def _lang(lang: str) -> str:
    return "it" if lang.lower().startswith("it") else "en"


def _instant(at: datetime | None) -> str | None:
    return None if at is None else at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _local(at: datetime, zone: str) -> date:
    return at.astimezone(ZoneInfo(zone)).date()


def _words(template: str, **fields: str) -> str:
    """A template filled by code (a catalog string, never outside text)."""
    return template.format_map(fields)


def _upper(text: str) -> str:
    return text[:1].upper() + text[1:]


# -- the matter
# ------------------------------------------------------------------------------------------------


def _matter(
    conn: psycopg.Connection, matter: UUID, types: GraphTypes, zone: str
) -> tuple[str, str, date] | None:
    """(the playbook's kind, its labels' kind, the matter's first day in `zone`): None when the matter is
    not a
    matter of a catalog playbook or has no day."""
    row = conn.execute("SELECT type, created_at FROM perception.node WHERE id = %s", (matter,)).fetchone()
    decl = types.matter_of(row[0]) if row is not None else None
    if row is None or decl is None:
        return None
    first = conn.execute(
        "SELECT min(t_event) FROM perception.matter_state WHERE matter_id = %s", (matter,)
    ).fetchone()
    at = first[0] if first is not None and first[0] is not None else row[1]
    return decl.matter.kind, decl.matter.kind, _local(at, zone)


def _label(labels: Labels, kind: str, day: date, lang: str) -> str | None:
    found = labels.matters.get(kind)
    return None if found is None else _words(found[lang], date=questions.day_shown(day, lang))


# -- the sources
# -----------------------------------------------------------------------------------------------


def _ref(conn: psycopg.Connection, observation: bytes) -> str | None:
    """`email:<id>`: the product's id of the mail an observation came from, for the app's existing mail
    view; None
    when the loop's queue holds no row for it (erased, or not a mail of the product's)."""
    if conn.execute("SELECT to_regclass('perception.intake') IS NOT NULL").fetchone() == (False,):
        return None
    row = conn.execute(
        "SELECT source_ref FROM perception.intake WHERE sense = 'mail' AND observation_id = %s",
        (observation,),
    ).fetchone()
    return None if row is None else f"email:{row[0]}"


def source(
    conn: psycopg.Connection, matter: UUID | None, observation: bytes, labels: Labels, types: GraphTypes,
    zone: str, lang: str,
) -> dict[str, Any] | None:  # fmt: skip
    """One source by label: a mail the user wrote, a verified or an unverified sender's mail (a look-alike's
    is
    never verified), or the user's answer; None for anything else (only mail and answers are live)."""
    row = conn.execute(
        "SELECT sense, trust, t_captured FROM perception.observation WHERE id = %s", (observation,)
    ).fetchone()
    if row is None:
        return None
    sense, trust, captured = row
    if sense == "answer":
        kind = "answer"
    elif sense != "mail":
        return None
    elif trust == "owner_proven":
        kind = "own_mail"
    elif (
        trust != "lookalike"
        and matter is not None
        and party.author_anchored(conn, matter, observation, types)
    ):
        kind = "verified_mail"
    else:
        kind = "unverified_mail"
    day = _local(captured, zone)
    return {
        "label": _words(labels.text(f"source.{kind}", lang), date=questions.day_shown(day, lang)),
        "kind": kind,
        "on": day.isoformat(),
        "ref": _ref(conn, observation) if sense == "mail" else None,
    }


def _sources(
    conn: psycopg.Connection, matter: UUID | None, observations: Sequence[bytes | None], labels: Labels,
    types: GraphTypes, zone: str, lang: str,
) -> list[dict[str, Any]]:  # fmt: skip
    seen: set[bytes] = set()
    out = []
    for o in observations:
        if o is None or bytes(o) in seen:
            continue
        seen.add(bytes(o))
        if (s := source(conn, matter, bytes(o), labels, types, zone, lang)) is not None:
            out.append(s)
    return out


# -- a card
# ----------------------------------------------------------------------------------------------------


def _about_ids(about: Sequence[Mapping[str, Any]], kind: str) -> list[UUID]:
    return [UUID(a["id"]) for a in about if a["kind"] == kind]


def _claims(conn: psycopg.Connection, matter: UUID | None, about: Sequence[Mapping[str, Any]], kind: str,
            types: GraphTypes) -> tuple[list[bytes], bool]:  # fmt: skip
    """(the observations the question rests on, whether only the sender says it): the claim each held edge
    rests on, the two sides of a contradiction, the look-alike's mail."""
    if kind == questions.APPLIED:  # the claim the promoted step rests on, as a held step's
        claims = [
            bytes(claim)
            for e in _about_ids(about, "edge")
            if (claim := questions.claim_source(conn, matter, e, types)[1]) is not None
        ]
        return claims, False
    if kind == "confirm_step":
        found: list[bytes] = []
        for e in _about_ids(about, "edge"):
            stating = questions.key_join(conn, matter, e) if matter is not None else None
            if stating and matter is not None:
                _, claim = questions._source_of(conn, matter, stating, types)
            else:
                _, claim = questions.claim_source(conn, matter, e, types)
            if claim is not None:
                found.append(bytes(claim))
        only = matter is not None and questions.only_sender(conn, matter, _about_ids(about, "edge"), types)
        return found, only
    if kind in ("contradiction", "lookalike"):
        sid = next(iter(_about_ids(about, "surprise")), None)
        row = (
            conn.execute(
                "SELECT observation_a, observation_b FROM perception.surprise WHERE id = %s", (sid,)
            ).fetchone()
            if sid is not None
            else None
        )
        # a contradiction names both sides' mails; a look-alike's card only the look-alike's own (the mail
        # of the party it imitates is no part of the question), which is never a verified source
        sides = (row or ())[: 1 if kind == "lookalike" else 2]
        return [bytes(o) for o in sides if o is not None], False
    return [], False


def render(
    conn: psycopg.Connection, question: UUID, lang: str, *, config: Config, labels: Labels, types: GraphTypes,
    zone: str,
) -> dict[str, Any] | None:  # fmt: skip
    """The card of one question (design 5.3), in `lang`; None when it has none to show (a kind the config
    does not
    release, a matter with no label, a contradiction code cannot show)."""
    lang = _lang(lang)
    row = conn.execute(
        "SELECT kind, about, options, released_at, expires_at FROM perception.question WHERE id = %s",
        (question,),
    ).fetchone()
    if row is None:
        raise KeyError("question_unknown")
    kind, about, options, released_at, expires_at = row
    about = list(about)
    if kind not in config.kinds or kind not in config.templates:
        return None
    matter_id = next(iter(_about_ids(about, "matter")), None)
    if matter_id is None and kind != "lookalike":
        return None
    info = _matter(conn, matter_id, types, zone) if matter_id is not None else None
    if kind != "lookalike" and info is None:
        return None
    playbook, mkind, since = info if info is not None else (None, None, None)
    mlabel = _label(labels, mkind, since, lang) if mkind is not None and since is not None else None
    if kind != "lookalike" and mlabel is None:
        return None
    template = config.templates[kind][lang]
    choices: list[dict[str, str]] | None = None
    codes: tuple[str, ...] = questions.REPLIES
    replies = {r: config.replies[r][lang] for r in questions.REPLIES}
    if kind == questions.APPLIED:  # what pisa did on its own: one reply, undo
        to = next(o["to"] for o in options if isinstance(o, Mapping) and o.get("code") == "undo")
        text = _words(template, matter=_upper(mlabel or ""), state=labels.state(playbook or "", to, lang))
        codes = (questions.APPLIED_REPLY,)
        replies = {questions.APPLIED_REPLY: config.replies[questions.APPLIED_REPLY][lang]}
    elif kind == "confirm_step":
        to = next(o["to"] for o in options if isinstance(o, Mapping) and o.get("code") == "confirm")
        text = _words(template, matter=_upper(mlabel or ""), state=labels.state(playbook or "", to, lang))
    elif kind == "confirm_matter":
        this = labels.matters[mkind or ""]["it_this"]
        text = (
            _words(template, matter=mlabel or "", this_matter=this, date=questions.day_shown(since, lang))
            if since
            else ""
        )
    elif kind == "contradiction":
        sid = next(iter(_about_ids(about, "surprise")), None)
        found = questions.sides(conn, sid, config, zone, lang) if sid is not None else None
        if found is None:
            return None
        slot, a, b = found
        text = _words(template, matter=_upper(mlabel or ""), slot=config.slot_names[slot][lang])
        choices = [{"code": "a", "label": a}, {"code": "b", "label": b}]
        replies["no"] = config.replies["neither"][lang]
    else:  # lookalike: no word of the mail, not even an address
        text = template
    claims, only = _claims(conn, matter_id, about, kind, types)
    return {
        "id": str(question),
        "kind": kind,
        "text": text,
        "note": config.notes["only_sender"][lang] if only else None,
        "replies": [{"code": r, "label": replies[r]} for r in codes],
        "choices": choices,
        "matter": None if mkind is None or since is None else {"kind": mkind, "since": since.isoformat()},
        "sources": _sources(conn, matter_id, claims, labels, types, zone, lang),
        "released_at": _instant(released_at),
        "expires_at": _instant(expires_at),
    }


def budget(conn: psycopg.Connection, now: datetime, config: Config, zone: str) -> dict[str, int]:
    """The day's budget as the app shows it: how many questions were released in the user's day so far (an
    `applied` card is outside the budget: it never counts)."""
    tz = ZoneInfo(zone)
    start = datetime.combine(now.astimezone(tz).date(), datetime.min.time(), tz)
    return {"per_day": config.budget, "released_today": questions.released_on(conn, start)}


def listing(
    conn: psycopg.Connection, now: datetime, lang: str, *, config: Config, labels: Labels, types: GraphTypes,
    zone: str,
) -> dict[str, Any]:  # fmt: skip
    """`GET /v1/questions`: the released, unexpired questions, oldest first, as cards (those with a card), the
    day's budget and the user's day. Writes nothing."""
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM perception.question WHERE state = 'released' "
            "AND (expires_at IS NULL OR expires_at > %s) ORDER BY released_at, id",
            (now,),
        ).fetchall()
    ]
    cards = [
        c for q in ids if (c := render(conn, q, lang, config=config, labels=labels, types=types, zone=zone))
    ]
    return {
        "questions": cards,
        "budget": budget(conn, now, config, zone),
        "day": _local(now, zone).isoformat(),
    }


# -- maybe late
# ------------------------------------------------------------------------------------------------

_LATE = """
    SELECT s.id, s.matter_id, s.slot, s.due_at, x.opened_by
    FROM perception.surprise s
    JOIN perception.expectation x ON x.id = s.expectation_id
    JOIN perception.matter_head h ON h.matter_id = s.matter_id AND h.status = 'open'
    WHERE s.kind = 'overdue' AND s.state = 'open' AND s.detected_at >= %s AND s.detected_at <= %s
    ORDER BY s.due_at DESC, s.id
"""


def _clean_opening(
    conn: psycopg.Connection, matter: UUID, opened_by: UUID, types: GraphTypes
) -> list[bytes] | None:
    """The observations of the matter's opening step when a line may rest on it, else None (design 5.2): the
    matter's standing is confirmed, or the opening step has a clean support of the user's own or of an
    anchored
    author (`replay.outside_only` false, or the step is the matter's own party's), and no sender in doubt. An
    unanchored mail alone never puts a line on the day page."""
    head = conn.execute(
        "SELECT standing FROM perception.matter_head WHERE matter_id = %s", (matter,)
    ).fetchone()
    event = next((e for e in replay.load(conn, matter, types=types) if e.event_id == opened_by), None)
    if event is None:
        return None
    if event.doubt:
        return None
    if not ((head is not None and head[0] == "confirmed") or not replay.outside_only(event) or event.party):
        return None
    return sorted({bytes(s.observation_id) for s in event.supports})


def maybe_late(
    conn: psycopg.Connection, now: datetime, lang: str, *, labels: Labels, types: GraphTypes, zone: str
) -> dict[str, Any]:
    """`GET /v1/perception/maybe_late`: the open overdue surprises detected in the last 3 days, at most 3, the
    latest due first, each of a matter a clean opening stands under (`_clean_opening`). A quiet line: no
    push, no
    badge, never spoken. Writes nothing; an alarm is only this line until the bar is met (design 5.2)."""
    lang = _lang(lang)
    out: list[dict[str, Any]] = []
    for sid, matter, slot, due_at, opened_by in conn.execute(
        _LATE, (now - timedelta(days=LATE_DAYS), now)
    ).fetchall():
        info = _matter(conn, matter, types, zone)
        if info is None or len(out) >= LATE_MAX:
            continue
        opening = _clean_opening(conn, matter, opened_by, types)
        if opening is None:
            continue
        playbook, mkind, since = info
        mlabel = _label(labels, mkind, since, lang)
        event = slot.split("|")[0]
        try:
            shown = labels.event(playbook, event, lang)
        except KeyError:
            continue
        due = _local(due_at, zone)
        out.append(
            {
                "id": str(sid),
                "text": _words(
                    labels.text("maybe_late.line", lang),
                    matter=_upper(mlabel or ""),
                    event=shown,
                    due=questions.day_shown(due, lang),
                ),
                "matter": {"kind": mkind, "since": since.isoformat()},
                "event": event,
                "due_on": due.isoformat(),
                "sources": _sources(conn, matter, opening, labels, types, zone, lang),
            }
        )
    return {"items": out, "day": _local(now, zone).isoformat()}


__all__ = ["LATE_DAYS", "LATE_MAX", "budget", "listing", "maybe_late", "render", "source"]
