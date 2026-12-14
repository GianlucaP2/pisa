"""The question manager (stage 0's A10, spec 3.5, 3.6 and 7's M6 row, T6.2): what to ask the user, and when.

**Doubts.** A doubt is something only the user's word can settle, named by ids: `edge` (a terminal or money
step the replay held for its grade, V14's `needs_confirmation`, or because outside text alone states it,
`outside_only`, by its `part_of` edge, unless every counting support of it lies on a tainted copy; or a
merge proposal V13 left `proposed`, by its `same_as` edge), `standing` (a provisional matter the user
opened in their own words) and `surprise` (an open contradiction, an overdue expectation whose playbook says
`ask`, a look-alike sender). A doubt is gone once settled: an edge the user spoke for, rejected or no longer
live; a matter's standing confirmed or
the matter retired; a surprise withdrawn or cleared; a contradiction one of whose sides the user has spoken
for; an overdue whose awaited step the user said had not come, in a no given after the window's end (W9: no
`overdue` question asks it again; its alarm stands). A hard key or the user's own words that already
settled something never become a doubt, so nothing needless is asked.

**Candidate questions** (`refresh`), each a `question` row of state `candidate` whose `about` lists the
doubts it settles (each with its value) and the context it names:

- `confirm_step`, one per (matter, the state its held steps lead to, the first held edge): every held edge
  of that transition (a step held after the user answered for the earlier ones is asked anew),
  the matter's standing when provisional (a yes confirms an applied edge, so the standing), and the open
  overdue of that matter awaiting that event kind (a yes meets it);
- `confirm_matter`, the one tap: a provisional matter the user opened (its opening event rests on the
  user's own words), with its standing; never once its standing is confirmed, or an applied step of it
  stands on a clean key or structure support (W8-1: a key or structure settled that the matter is real);
- `identity`, one per proposed `same_as` whose two ends do not state one key with two values (a key
  settled that they are two); `contradiction`, `overdue` and `lookalike`, one per surprise.

The ids are fixed by what a question is about, so a question once released, answered, expired or dismissed
is never asked again for the same thing.

**Value against cost.** A doubt's value is its kind's weight times its matter's stakes (`catalog/
questions.toml`); a held step and a merge proposal also times the calibrator's estimate of their shape's
precision (`perception.calibrator`: the chance a yes lets a true step act). A question's value is the sum
over the doubts it settles that no released, unanswered question already covers; it is released only when
that value is at least `cost` x `release_at`.

**Only verified claims are asked about** (A1's M6 ruling): a held step whose every counting support is
outside text from an unanchored author (`party.author_anchored`) is no doubt; a card shows where each claim
came from as typed fields (`card`: `source` `verified` or `unverified`, and the sender's display address),
and a step only outside text states says so (`only_sender`, with the catalog's `only_sender` note).

**But a claim that would end a wait is** (A1's W8-3 ruling 2, `wait_claim`): an unanchored author's step,
held because outside text alone states it (`outside_only`, or a `hypothesis` that may not advance the
matter), that would meet or end the line the matter awaits in the state it leaves: its event kind is one a
line of the playbook awaits in that state (`expect`, `in` and `event`), or it leads into a terminal state
whose outcome is `cancelled` (the wait ends without the awaited step). Outside text never ends a wait on its
own: the step stays held, and its `confirm_step` question, with `only_sender`, lets the user's yes end the
wait as the user's own event (`store.answers`). Lures, injected and spoofed lines keep the rule above: a
step no line awaits that does not cancel (a claim the real order was delivered, skipping its shipment), a
tainted copy, and a sender in doubt (`party.Doubt`: a look-alike in play, another sender than the matter's
anchored party), one the user's server found `unaligned`, a `lookalike` observation, or a sender whose
domain is confusable with another sender's of the same matter (`confusable.lookalike`) are never asked.
"Don't ask again" (`never`) silences that question kind for that matter only.

**Nor a stray line** (the injection detector, structure only, `stray`): a held step whose every clean claim
is a model's reading of a segment that states no known entity (no key, soft key or name: no `stated`
mention), and is not its item's own claim (the item makes that event and no other of the matter), is no
doubt. An item that makes another event of the matter speaks for it through that claim, and one that makes
none only lends its words to another item's step: a line that names no one (as one addressed to a program
names no one) cannot tie a step to the matter. The same line read again in a rendition of a part
(`derived_from`) makes the part's own claim of that step stray too. The step stays held as stored; it is
never a question's source.

**Release** (`release(now)`), at most the day's `budget` (the user's time zone; 0 releases nothing), by a
greedy weighted set cover: the question with the most uncovered value per cost first, its doubts then
covered, ties by content (`content_key`: what the question is about, never a stored id, so the same
captures release the same questions in the same order). First come the questions whose answer would prevent
a pending alarm (A1's W8-4 ruling 1, `overdue.guards`: a question that holds an alarm whose window has
ended, before its valve), by the same cover among themselves; then the rest. When the budget is full the
alarm's valve fires as before: nothing is silenced. The overdue check's caller refreshes the candidates and
releases the guards (`guards_only`) just before each check, so that a held step that came since the last
refresh holds its alarm and is asked in time. A question released `expire_after` ago and unanswered
expires: its doubts stay "still proposed" and nothing acts on the silence. A `not now` brings it back after
`snooze` (`ask_window`).

The manager only reads beliefs and writes `question` rows; answers act through `store.answers`. Questions
carry ids, codes and numbers only; their wording is a template per kind (`template`), filled by the app from
the cards' typed fields. Nothing here logs.
"""

import hashlib
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from pisa.catalog.graph import GraphTypes
from pisa.catalog.loader import BUILTIN_ROOT
from pisa.domain.lexicon.months import MONTHS_SHORT
from pisa.domain.lexicon.weekdays import WEEKDAYS_SHORT
from pisa.perception import calibrator as cal
from pisa.perception.observation import canonical
from pisa.perception.store import party

QUESTIONS_FILE = BUILTIN_ROOT / "questions.toml"
FORMAT = "questions-1"
KINDS = ("confirm_step", "confirm_matter", "identity", "contradiction", "overdue", "lookalike", "applied")
# a step the owner's key promotion applied with no question (`replay.BY_KEY_PROMOTION`): a card that asks
# nothing, released at once outside the day's budget, whose one reply is `undo` (`APPLIED_REPLY`)
APPLIED = "applied"
APPLIED_REPLY = "undo"
# the kinds with a template: `identity` is never shown (D15)
SHOWN = tuple(k for k in KINDS if k != "identity")
SLOTS = ("when", "amount")  # the facets a contradiction may be asked about (a date, an amount): D15
DOUBT_KINDS = ("edge", "standing", "surprise")
REPLIES = ("yes", "no", "not_now", "never")
LANGS = ("en", "it")
NOTES = ("only_sender",)  # the notes a card may carry (`card`), each a template per language
_NS = UUID("0c8b6d2e-5f1a-4b7e-a3d9-2e6f8c1b4a70")


@dataclass(frozen=True)
class Config:
    budget: int = 3
    expire_after: timedelta = timedelta(days=2)
    snooze: timedelta = timedelta(days=1)
    cost: float = 1.0
    release_at: float = 0.25
    weight: Mapping[str, float] = field(default_factory=dict)
    stakes: Mapping[str, float] = field(default_factory=dict)
    templates: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    replies: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    notes: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # the kinds released to the user (D15) and the slots a contradiction may ask about; by default every kind
    # (a `Config` built by hand asks as before), the catalog's file names the kinds of the product
    kinds: tuple[str, ...] = KINDS
    slots: tuple[str, ...] = SLOTS
    slot_names: Mapping[str, Mapping[str, str]] = field(default_factory=dict)  # slot -> lang -> "the date"

    def with_budget(self, budget: int) -> "Config":
        return replace(self, budget=budget)


def _days(text: str) -> timedelta:
    if not (text.startswith("P") and text.endswith("D") and text[1:-1].isdigit()):
        raise ValueError("questions_duration")
    return timedelta(days=int(text[1:-1]))


def load_config(path: Path = QUESTIONS_FILE) -> Config:
    """`catalog/questions.toml`, checked: a budget >= 0, a positive cost, a weight for every doubt kind of a
    question, a template, every reply and every note in each language."""
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    if doc.get("format") != FORMAT:
        raise ValueError("questions_format")
    budget = int(doc["budget"])
    cost = float(doc["cost"])
    if budget < 0 or cost <= 0:
        raise ValueError("questions_invalid")
    weight = {k: float(v) for k, v in doc["weight"].items()}
    if set(weight) != {"held_step", "standing", "merge", "contradiction", "overdue", "lookalike"}:
        raise ValueError("questions_weights")
    templates = {k: dict(v) for k, v in doc["template"].items()}
    replies = {k: dict(v) for k, v in doc["reply"].items()}
    notes = {k: dict(v) for k, v in doc.get("note", {}).items()}
    slot_names = {k: dict(v) for k, v in doc.get("slot", {}).items()}
    kinds, slots = tuple(doc.get("kinds", KINDS)), tuple(doc.get("slots", SLOTS))
    if (
        set(templates) != set(SHOWN)
        or set(replies) != {*REPLIES, "neither", APPLIED_REPLY}
        or set(notes) != set(NOTES)
    ):
        raise ValueError("questions_texts")
    if not set(kinds) <= set(SHOWN) or len(set(kinds)) != len(kinds) or set(slots) != set(slot_names):
        raise ValueError("questions_kinds")
    if any(
        set(t) != set(LANGS)
        for t in (*templates.values(), *replies.values(), *notes.values(), *slot_names.values())
    ):
        raise ValueError("questions_langs")
    return Config(
        budget, _days(doc["expire_after"]), _days(doc["snooze"]), cost, float(doc["release_at"]), weight,
        {k: float(v) for k, v in doc["stakes"].items()}, templates, replies, notes, kinds, slots, slot_names,
    )  # fmt: skip


LABELS_FILE = BUILTIN_ROOT / "labels.toml"


@dataclass(frozen=True)
class Labels:
    """The localised noun labels of each playbook's states and events (`catalog/labels.toml`)."""

    states: Mapping[str, Mapping[str, Mapping[str, str]]]  # playbook -> state -> lang -> label
    events: Mapping[str, Mapping[str, Mapping[str, str]]]
    # a matter kind -> "en" / "it" (a template with `{date}`) / "it_this" ("questo acquisto"): design 5.6
    matters: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # key -> lang -> words: the day page, the sources, the settings, the paused codes and the errors (5.6)
    texts: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def text(self, key: str, lang: str) -> str:
        return self.texts[key][lang]

    def state(self, playbook: str, name: str, lang: str) -> str:
        return self.states[playbook][name][lang]

    def event(self, playbook: str, name: str, lang: str) -> str:
        """An event's label; alternatives (`a|b`) read the first."""
        return self.events[playbook][name.split("|")[0]][lang]


def load_labels(path: Path = LABELS_FILE) -> Labels:
    """`catalog/labels.toml`, checked: every label in both languages, never empty."""
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    if doc.pop("format", None) != "labels-1":
        raise ValueError("labels_format")
    matters = {k: dict(v) for k, v in doc.pop("matter_label", {}).items()}
    texts = {k: dict(v) for k, v in doc.pop("text", {}).items()}
    if any(
        set(v) != {*LANGS, "it_this"} or "{date}" not in v["en"] or "{date}" not in v["it"]
        for v in matters.values()
    ):
        raise ValueError("labels_matters")
    if any(set(v) != set(LANGS) or not all(str(x).strip() for x in v.values()) for v in texts.values()):
        raise ValueError("labels_langs")
    states: dict[str, dict[str, dict[str, str]]] = {}
    events: dict[str, dict[str, dict[str, str]]] = {}
    for playbook, tables in doc.items():
        for part, out in (("state", states), ("event", events)):
            for name, by_lang in tables.get(part, {}).items():
                if set(by_lang) != set(LANGS) or not all(str(v).strip() for v in by_lang.values()):
                    raise ValueError("labels_langs")
                out.setdefault(playbook, {})[name] = {k: str(v) for k, v in by_lang.items()}
    return Labels(states, events, matters, texts)


def template(config: Config, kind: str, lang: str) -> str:
    """The wording of a question kind in a language (filled by the app from typed fields)."""
    return config.templates[kind][lang]


# -- reading the doubts ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    id: UUID
    kind: str
    about: tuple[Mapping[str, Any], ...]  # doubts (with `value`) and context ({kind, id})
    options: Any

    @property
    def doubts(self) -> dict[tuple[str, str], float]:
        return {(a["kind"], a["id"]): float(a["value"]) for a in self.about if a["kind"] in DOUBT_KINDS}


def question_id(kind: str, *parts: object) -> UUID:
    return uuid5(_NS, "/".join([kind, *map(str, parts)]))


def edge_shapes(conn: psycopg.Connection, edges: Sequence[UUID]) -> dict[UUID, cal.Shape]:
    """The calibrator's shape of each current edge (see `perception.calibrator`)."""
    if not edges:
        return {}
    rows = conn.execute(
        """
        SELECT e.edge_id, e.type, e.status, e.grade, s.kind, s.route, s.added_by, s.state, o.sense,
               o.t_captured, o.id, s.verdict
        FROM perception.edge e
        JOIN perception.support s ON s.target_kind = 'edge' AND s.target_id = e.edge_id
        JOIN perception.observation o ON o.id = s.observation_id
        WHERE e.edge_id = ANY(%s) AND upper_inf(e.sys)
        ORDER BY e.edge_id, o.t_captured, o.id
        """,
        (list(edges),),
    ).fetchall()
    by: dict[UUID, list[Any]] = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    out = {}
    for edge, rs in by.items():
        counting = [
            (r[4], r[5], r[6])
            for r in rs
            if (r[4] in ("owner", "key_match") and r[11] != "no")
            or (r[4] not in ("owner",) and r[7] == "resolved")
        ]
        route = "merge" if rs[0][1] == "same_as" and rs[0][2] == "proposed" else cal.route_of(counting)
        out[edge] = cal.Shape(rs[0][8], route, rs[0][3])
    return out


def _stakes(types: GraphTypes, node_type: str, config: Config) -> float:
    m = types.matter_of(node_type)
    return config.stakes.get(m.matter.stakes, 1.0) if m is not None else 1.0


# The steps only the user's word can release: a terminal or money step held for its grade (V14) or because
# outside text alone states it (A1's M5 rule), on a live edge the user has not spoken for, with at least one
# counting support off a tainted span (an injected, quoted or forwarded copy is never asked about).
HELD_REASONS = ("needs_confirmation", "outside_only")
# the held reasons of a step only outside text states that may still end a wait (`wait_claim`)
WAIT_REASONS = ("outside_only", "hypothesis")
_HELD = """
    SELECT ms.matter_id, m.type, ms.to_state, ms.edge_id, ms.event_id, ev.type, h.standing, ms.from_state,
           ms.reasons[1]
    FROM perception.matter_state ms
    JOIN perception.matter_head h ON h.matter_id = ms.matter_id
    JOIN perception.node m ON m.id = ms.matter_id AND m.status <> 'retired'
    JOIN perception.node ev ON ev.id = ms.event_id
    JOIN perception.edge e ON e.edge_id = ms.edge_id AND upper_inf(e.sys) AND e.status = 'live'
    WHERE NOT ms.applied AND ms.reasons[1] = ANY(%(reasons)s) AND h.status = 'open'
      AND (%(m)s::uuid IS NULL OR ms.matter_id = %(m)s) AND (%(to)s::text IS NULL OR ms.to_state = %(to)s)
      AND NOT EXISTS (SELECT 1 FROM perception.support o WHERE o.target_kind = 'edge'
                      AND o.target_id = ms.edge_id AND o.kind = 'owner')
      AND EXISTS (SELECT 1 FROM perception.support c LEFT JOIN perception.segment g ON g.id = c.segment_id
                  WHERE c.target_kind = 'edge' AND c.target_id = ms.edge_id AND c.state = 'resolved'
                    AND (g.id IS NULL OR (NOT g.instruction AND g.origin NOT IN
                         ('quoted', 'forwarded', 'signature', 'boilerplate'))))
    ORDER BY ms.matter_id, ms.seq
"""


def held(
    conn: psycopg.Connection,
    matter: UUID | None = None,
    to_state: str | None = None,
    types: GraphTypes | None = None,
) -> list[tuple[UUID, str, str, UUID, UUID, str, str]]:
    """(matter, matter type, to_state, edge, event, event type, standing) of every held step only the user's
    word can release (`_HELD`), of one matter and one target state when given: a verified claim held for the
    user's word, or an unanchored claim that would end a wait (`wait_claim`)."""
    reasons = sorted({*HELD_REASONS, *WAIT_REASONS})
    out = []
    for r in conn.execute(_HELD, {"reasons": reasons, "m": matter, "to": to_state}).fetchall():
        if stray(conn, r[0], r[3], r[4], r[5]):
            continue
        verified = r[8] in HELD_REASONS and claim_source(conn, r[0], r[3], types)[0] == "verified"
        if verified or (r[8] in WAIT_REASONS and wait_claim(conn, r[0], r[1], r[7], r[5], r[3], types)):
            out.append(tuple(r[:7]))
    return out  # type: ignore[return-value]


# The clean counting supports of a held edge (as `_HELD` counts them), each with whether its segment states a
# known entity (a `stated` mention, `store.mentions`): what `stray` reads.
_LINES = """
    SELECT c.kind, c.observation_id, g.part_id,
           EXISTS (SELECT 1 FROM perception.mention n
                   WHERE n.segment_id = c.segment_id AND n.route = 'stated')
    FROM perception.support c LEFT JOIN perception.segment g ON g.id = c.segment_id
    WHERE c.target_kind = 'edge' AND c.target_id = %s AND c.kind <> 'owner' AND c.state = 'resolved'
      AND (g.id IS NULL OR (NOT g.instruction AND g.origin NOT IN ('quoted', 'forwarded', 'signature',
                                                                  'boilerplate')))
"""
# whether the item makes the event with its own evidence
_MAKES = """
    SELECT 1 FROM perception.support s
    WHERE s.target_kind = 'node' AND s.target_id = %(v)s AND s.kind = 'evidence' AND s.observation_id = %(o)s
    LIMIT 1
"""
# whether the item makes another event of the matter (a live `part_of`) with its own evidence
_BESIDE = """
    SELECT 1 FROM perception.support s
    JOIN perception.node v ON v.id = s.target_id AND v.class = 'event'
    JOIN perception.edge x ON x.from_id = v.id AND x.type = 'part_of' AND x.to_id = %(m)s
         AND x.status = 'live' AND upper_inf(x.sys)
    WHERE s.target_kind = 'node' AND s.kind = 'evidence' AND s.observation_id = %(o)s AND v.id <> %(v)s
    LIMIT 1
"""
# the events of one kind into the matter that a rendition of a part (a part `derived_from` it: the same text
# read again, as a document's text layer) evidences with a segment that states no known entity
_RENDERED = """
    SELECT DISTINCT v.id FROM perception.part p
    JOIN perception.segment g ON g.observation_id = p.observation_id AND g.part_id = p.part_id
    JOIN perception.support s ON s.segment_id = g.id AND s.target_kind = 'node' AND s.kind = 'evidence'
    JOIN perception.node v ON v.id = s.target_id AND v.class = 'event' AND v.type = %(t)s
    JOIN perception.edge x ON x.from_id = v.id AND x.type = 'part_of' AND x.to_id = %(m)s
         AND x.status = 'live' AND upper_inf(x.sys)
    WHERE p.observation_id = %(o)s AND p.derived_from = %(p)s
      AND NOT EXISTS (SELECT 1 FROM perception.mention n WHERE n.segment_id = g.id AND n.route = 'stated')
    ORDER BY v.id
"""


def _own(conn: psycopg.Connection, matter: UUID, event: UUID, observation: bytes) -> bool:
    """Whether the event is its item's own claim: the item makes it with its own evidence, and makes no other
    event of the matter."""
    at = {"m": matter, "o": observation, "v": event}
    return conn.execute(_MAKES, at).fetchone() is not None and conn.execute(_BESIDE, at).fetchone() is None


def stray(conn: psycopg.Connection, matter: UUID, edge: UUID, event: UUID, event_type: str) -> bool:
    """Whether every clean claim of a held edge is a stray line (the injection detector, structure only): a
    model's `evidence` on a segment that states no known entity (no key, soft key or name of one: no
    `stated` mention), unless the event is its item's own claim (`_own`: the item makes it with its own
    evidence and makes no other event of the matter). An item that makes another event of the matter speaks
    for it through that claim, and an item that makes none only lends its words to another item's step; a
    step either is read to state in words that name no one (as a line addressed to a program names no one)
    rests on the reader alone, so the user is never asked about it. A claim on a part whose rendition (a part
    `derived_from` it, the same text read again) holds such a stray claim of the same event kind into the
    matter is that same line, and stray too. A code support (a key, a structure route), a claim that names a
    known entity, and an item's own claim are never stray. The edge stays as it is, held; it is only no
    doubt (`held`)."""
    lines = conn.execute(_LINES, (edge,)).fetchall()
    if not lines:
        return False
    for kind, observation, part, named in lines:
        if kind != "evidence" or part is None:
            return False
        o = bytes(observation)
        if not named:
            if _own(conn, matter, event, o):
                return False
            continue
        rendered = conn.execute(_RENDERED, {"o": o, "p": part, "t": event_type, "m": matter}).fetchall()
        if all(_own(conn, matter, r[0], o) for r in rendered):
            return False
    return True


def awaits(types: GraphTypes, matter_type: str, from_state: str, event_type: str) -> bool:
    """Whether a step of `event_type` out of `from_state` would meet or end what the matter awaits there: a
    line of the playbook awaits that kind in that state, or a rule takes it from there into a terminal state
    whose outcome is `cancelled` (the wait ends without its step). Pure: the playbook's structure only."""
    m = types.matter_of(matter_type)
    if m is None:
        return False
    kind = event_type.removeprefix("event.")
    if any(from_state in x.in_.split("|") and kind in x.event.split("|") for x in m.expect):
        return True
    return any(
        r.event == kind and from_state in r.from_ and m.state.terminal.get(r.to) == "cancelled"
        for r in m.rules
    )


_SENDERS = """
    SELECT DISTINCT o.id, o.trust, o.actor_ids, o.proof_ref FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id
    WHERE s.kind = 'evidence' AND o.sense = 'mail' AND (
        (s.target_kind = 'node' AND s.target_id = %(m)s) OR (s.target_kind = 'edge' AND s.target_id IN (
            SELECT e.edge_id FROM perception.edge e WHERE e.to_id = %(m)s AND e.type = 'part_of'
            AND e.status = 'live' AND upper_inf(e.sys))))
"""


def wait_claim(
    conn: psycopg.Connection,
    matter: UUID,
    matter_type: str,
    from_state: str,
    event_type: str,
    edge: UUID,
    types: GraphTypes | None = None,
) -> bool:
    """Whether a held step is an unanchored claim that would end a wait (A1's W8-3 ruling 2; see the module
    docstring): it `awaits`, every claim of it is outside text from an unanchored author (`claim_source`
    `unverified`), and no claim's sender is in doubt (`party.Doubt`), unaligned, a `lookalike` observation,
    or confusable with another mail sender of the matter (another registrable domain). Never by words."""
    if types is None or not awaits(types, matter_type, from_state, event_type):
        return False
    claims = [bytes(r[0]) for r in conn.execute(_CLAIMS, (edge,)).fetchall()]
    if not claims or _source_of(conn, matter, claims, types)[0] == "verified":
        return False
    from pisa.perception import confusable, domains

    doubt = party.doubt(conn, matter, types)
    seen = {bytes(r[0]): r[1:] for r in conn.execute(_SENDERS, {"m": matter}).fetchall()}
    others = {
        reg
        for trust, ids, _ in seen.values()
        if (who := party.sender_of(ids or [])) is not None
        and (reg := domains.registrable(party.domain_of(who)))
    }
    for c in claims:
        row = (
            seen.get(c)
            or conn.execute(
                "SELECT trust, actor_ids, proof_ref FROM perception.observation WHERE id = %s", (c,)
            ).fetchone()
        )
        if row is None:
            return False
        trust, ids, proof_ref = row[0], row[1] or [], row[2]
        if trust == "lookalike" or party.proof(proof_ref)[1] or doubt.of(ids, proof_ref):
            return False
        who = party.sender_of(ids)
        reg = domains.registrable(party.domain_of(who)) if who is not None else None
        if reg is not None and any(o != reg and confusable.lookalike(reg, o) for o in others):
            return False
    return True


_CLAIMS = """
    SELECT DISTINCT o.id, o.t_captured FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id
    LEFT JOIN perception.segment g ON g.id = s.segment_id
    WHERE s.target_kind = 'edge' AND s.target_id = %s AND s.kind <> 'owner' AND s.state = 'resolved'
      AND (g.id IS NULL OR (NOT g.instruction AND g.origin NOT IN ('quoted', 'forwarded', 'signature',
                                                                  'boilerplate')))
    ORDER BY o.t_captured, o.id
"""


def claim_source(
    conn: psycopg.Connection, matter: UUID | None, edge: UUID, types: GraphTypes | None = None
) -> tuple[str, bytes | None]:
    """Where an edge's claim came from (M6, A1's ruling): `verified` when one of the observations its
    counting supports rest on has an anchored author (`party.author_anchored`: the user's own, a connected
    source, or one of the matter's anchored parties), else `unverified`; and the observation whose sender the
    card shows (the first unanchored one when unverified, else the first anchored one)."""
    claims = [bytes(r[0]) for r in conn.execute(_CLAIMS, (edge,)).fetchall()]
    if matter is None:
        return ("unverified", claims[0]) if claims else ("unverified", None)
    return _source_of(conn, matter, claims, types)


def _source_of(
    conn: psycopg.Connection, matter: UUID, claims: Sequence[bytes], types: GraphTypes | None
) -> tuple[str, bytes | None]:
    for c in claims:
        if party.author_anchored(conn, matter, c, types):
            return "verified", c
    return "unverified", (claims[0] if claims else None)


# the observations of the record chains a field map joined to the matter by association (`binding` row
# `joined`, migration 0017): the record, and every observation of the same source and subject
_JOINED = """
    SELECT DISTINCT o.id FROM perception.binding x
    JOIN perception.observation b ON b.id = x.observation_id
    JOIN perception.observation o ON o.source = b.source AND o.subject = b.subject
    WHERE x.outcome = 'joined' AND x.matter_id = %s
"""
# the key values the given records state: the live key facets their own evidence supports
_RECORD_KEYS = """
    SELECT DISTINCT f.value_norm FROM perception.support s
    JOIN perception.facet f ON f.id = s.target_id AND upper_inf(f.sys)
    WHERE s.target_kind = 'facet' AND s.kind = 'evidence' AND s.observation_id = ANY(%s)
      AND f.strength IN ('key', 'soft')
"""


def key_join(conn: psycopg.Connection, matter: UUID, edge: UUID) -> list[bytes] | None:
    """Whether an edge into the matter rests on a key join (W8-2's `party = "key"`): its evidence is a record
    a field map joined to the matter by association (`_JOINED`), and a key value that record states stands
    whole in the matter's own mails (`candidates.mails_stating`). Those mails, in capture order, are who says
    the record is the matter's: None when the edge is no key join. An answer never raises such an edge
    above hypothesis (A1's W8-2 ruling 4, `store.answers`): the record proves its step happened, never that it
    belongs to the matter its key was named in."""
    from pisa.perception.store import candidates  # candidates is heavier than this module needs at import
    from pisa.perception.tools.run import normalize

    joined = {bytes(r[0]) for r in conn.execute(_JOINED, (matter,)).fetchall()}
    if not joined:
        return None
    mine = {
        bytes(r[0])
        for r in conn.execute(
            "SELECT DISTINCT observation_id FROM perception.support WHERE target_kind = 'edge' "
            "AND target_id = %s AND kind = 'evidence'",
            (edge,),
        ).fetchall()
    }
    records = sorted(mine & joined)
    if not records:
        return None
    # the chain's keys: an earlier revision may be the one whose evidence made the key facet
    chain = {
        bytes(r[0])
        for r in conn.execute(
            "SELECT o.id FROM perception.observation b JOIN perception.observation o "
            "ON o.source = b.source AND o.subject = b.subject WHERE b.id = ANY(%s)",
            (records,),
        ).fetchall()
    }
    values = sorted({normalize(r[0]) for r in conn.execute(_RECORD_KEYS, (sorted(chain),)).fetchall()})
    mails = candidates.mails_stating(conn, matter, values)
    return mails or None


def sender(conn: psycopg.Connection, observation: bytes | None) -> str | None:
    """The sender's display address of an observation, as a typed field: its `mailto` id, else its `domain`
    id; None for the user's own captures and sources with no address."""
    if observation is None:
        return None
    row = conn.execute(
        "SELECT trust, actor_ids FROM perception.observation WHERE id = %s", (observation,)
    ).fetchone()
    if row is None or row[0] == "owner_proven":
        return None
    ids = row[1] or []
    for scheme in ("mailto", "domain"):
        for i in ids:
            if i.get("scheme") == scheme and i.get("value"):
                return str(i["value"])
    return None


def _settled_by_structure(conn: psycopg.Connection, matter: UUID) -> bool:
    """Whether an applied step of the matter stands on a clean code `key_match` or `structure` support
    (`replay.clean`: not on outside text alone): a key or structure tied the matter to its own party's
    record, so whether the matter is real is no longer the user's to say (W8-1)."""
    from pisa.perception.store import replay  # replay imports this module

    applied = {
        r[0]
        for r in conn.execute(
            "SELECT edge_id FROM perception.matter_state WHERE matter_id = %s AND applied", (matter,)
        ).fetchall()
    }
    if not applied:
        return False
    for e in replay.load(conn, matter):
        if e.edge_id not in applied:
            continue
        partners = e.partners or (None,) * len(e.supports)
        if any(
            s.kind in ("key_match", "structure") and s.added_by == "code" and replay.clean(s, p)
            for s, p in zip(e.supports, partners, strict=True)
        ):
            return True
    return False


def _owner_opened(conn: psycopg.Connection) -> list[tuple[UUID, str]]:
    """(matter, type) of the open, provisional matters the user opened: the matter node rests on the user's
    own new words (an `owner_proven` observation, a segment the user wrote) and is not settled yet: neither
    its standing confirmed nor an applied step tied to it by a key or structure (`_settled_by_structure`)."""
    return [
        (r[0], r[1])
        for r in conn.execute(
            """
            SELECT n.id, n.type FROM perception.node n
            JOIN perception.matter_head h ON h.matter_id = n.id
            WHERE n.class = 'matter' AND n.status = 'provisional' AND h.standing = 'provisional'
              AND h.status = 'open' AND EXISTS (
                SELECT 1 FROM perception.support s
                JOIN perception.observation o ON o.id = s.observation_id
                JOIN perception.segment g ON g.id = s.segment_id
                WHERE s.target_kind = 'node' AND s.target_id = n.id AND s.kind = 'evidence'
                  AND o.trust = 'owner_proven' AND g.author = 'owner' AND g.origin = 'new' AND NOT g.outside)
            ORDER BY n.id
            """
        ).fetchall()
        if not _settled_by_structure(conn, r[0])
    ]


def _surprises(conn: psycopg.Connection) -> list[tuple[UUID, str, UUID | None, str, str | None]]:
    """(surprise, kind, matter, slot, the overdue expectation's on_miss) of the open surprises a question
    may settle; a contradiction one of whose facets the user has spoken for is settled."""
    return [
        tuple(r)  # type: ignore[misc]
        for r in conn.execute(
            """
            SELECT s.id, s.kind, s.matter_id, s.slot, x.on_miss FROM perception.surprise s
            LEFT JOIN perception.expectation x ON x.id = s.expectation_id
            WHERE s.state = 'open' AND NOT (s.kind = 'contradiction' AND EXISTS (
                SELECT 1 FROM perception.support o WHERE o.target_kind = 'facet'
                  AND o.target_id IN (s.facet_a, s.facet_b) AND o.kind = 'owner'))
            ORDER BY s.id
            """
        ).fetchall()
    ]


# the open overdues whose awaited step the user already said had not come after the window's end: a no of
# the user's (an owner support with the verdict no) on a step of the awaited kind on the matter, said (the
# answer's own time) at or after the overdue's due time
_TOLD_NOT_COME = """
SELECT s.id FROM perception.surprise s
WHERE s.kind = 'overdue' AND s.state = 'open' AND EXISTS (
    SELECT 1 FROM perception.support o
    JOIN perception.observation a ON a.id = o.observation_id
    JOIN perception.edge e ON e.edge_id = o.target_id AND e.type = 'part_of' AND e.to_id = s.matter_id
    JOIN perception.node v ON v.id = e.from_id
    WHERE o.target_kind = 'edge' AND o.kind = 'owner' AND o.verdict = 'no'
      AND v.type = ANY(SELECT 'event.' || k FROM unnest(string_to_array(s.slot, '|')) AS k)
      AND lower(a.t_valid) >= s.due_at)
ORDER BY s.id
"""


def _told_not_come(conn: psycopg.Connection) -> set[UUID]:
    """The open overdues the user's own word already settled (W9 item 5): after the window's end the user
    said no to a step of the awaited kind on that matter, so the user has said the step had not come by its
    due time, and asking the overdue would ask the same again. The alarm itself stands (nothing is
    silenced), and a no said before the window's end settles nothing about the wait."""
    return {r[0] for r in conn.execute(_TOLD_NOT_COME).fetchall()}


# the two ends of a proposed merge state one key (a key or soft key facet of one name and issuer) with two
# values: a key already says they are two
_KEYS_DIFFER = """
SELECT EXISTS (
    SELECT 1 FROM perception.edge e
    JOIN perception.facet a ON a.node_id = e.from_id AND upper_inf(a.sys) AND a.strength IN ('key', 'soft')
    JOIN perception.facet b ON b.node_id = e.to_id AND upper_inf(b.sys) AND b.strength IN ('key', 'soft')
    WHERE e.edge_id = %s AND upper_inf(e.sys) AND a.name = b.name AND a.issuer = b.issuer
      AND a.value_norm <> b.value_norm
)
"""


def _proposals(conn: psycopg.Connection) -> list[UUID]:
    """The proposed merges a question may settle: never one whose two ends state one key with two values
    (W8-1: a key settled that they are two, so asking is needless)."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT edge_id FROM perception.edge WHERE type = 'same_as' AND status = 'proposed' "
            "AND upper_inf(sys) ORDER BY edge_id"
        ).fetchall()
        if not (row := conn.execute(_KEYS_DIFFER, (r[0],)).fetchone()) or not row[0]
    ]


def candidates(
    conn: psycopg.Connection, types: GraphTypes, table: cal.Table, config: Config
) -> list[Candidate]:
    """The candidate questions the store's doubts call for now, priced (see the module docstring)."""
    w = config.weight
    held_ = held(conn, types=types)
    surprises = _surprises(conn)
    proposals = _proposals(conn)
    shapes = edge_shapes(conn, [h[3] for h in held_] + proposals)
    matter_type = {h[0]: h[1] for h in held_}
    for m, t in _owner_opened(conn):
        matter_type[m] = t
    for _sid, _, m, _, _ in surprises:
        if m is not None and m not in matter_type:
            row = conn.execute("SELECT type FROM perception.node WHERE id = %s", (m,)).fetchone()
            if row is not None:
                matter_type[m] = row[0]

    def stakes(m: UUID | None) -> float:
        return _stakes(types, matter_type[m], config) if m is not None and m in matter_type else 1.0

    def doubt(kind: str, id_: object, value: float) -> dict[str, Any]:
        return {"kind": kind, "id": str(id_), "value": round(value, 6)}

    overdue = {
        (m, slot): sid for sid, kind, m, slot, on_miss in surprises if kind == "overdue" and on_miss == "ask"
    }
    provisional = {m for m, _ in _owner_opened(conn)}
    out: list[Candidate] = []
    groups: dict[tuple[UUID, str], list[tuple[UUID, str, str, UUID, UUID, str, str]]] = {}
    for h in held_:
        groups.setdefault((h[0], h[2]), []).append(h)
    for (m, to_state), rows in sorted(groups.items(), key=lambda x: (str(x[0][0]), x[0][1])):
        about: list[dict[str, Any]] = [{"kind": "matter", "id": str(m)}]
        for h in rows:
            p = table.precision(shapes[h[3]]) if h[3] in shapes else table.precision(cal.Shape("", "", ""))
            about.append(doubt("edge", h[3], w["held_step"] * stakes(m) * p))
            about.append({"kind": "node", "id": str(h[4])})
        # a question about unanchored claims alone (`wait_claim`) names those claims only: the matter's
        # standing rests on other mails, which the question must not rest on
        only_claims = all(claim_source(conn, h[0], h[3], types)[0] == "unverified" for h in rows)
        if rows[0][6] == "provisional" and not only_claims:
            about.append(doubt("standing", m, w["standing"] * stakes(m)))
        kinds = {h[5].removeprefix("event.") for h in rows}
        for (om, slot), sid in sorted(overdue.items(), key=lambda x: str(x[1])):
            if om == m and kinds & set(slot.split("|")):
                about.append(doubt("surprise", sid, w["overdue"] * stakes(m)))
        out.append(
            Candidate(
                question_id("confirm_step", m, to_state, rows[0][3]),
                "confirm_step",
                tuple(about),
                [{"code": "confirm", "to": to_state}, {"code": "reject"}],
            )
        )
    for m in sorted(provisional, key=str):
        out.append(
            Candidate(
                question_id("confirm_matter", m),
                "confirm_matter",
                ({"kind": "matter", "id": str(m)}, doubt("standing", m, w["standing"] * stakes(m))),
                [{"code": "confirm"}, {"code": "reject"}],
            )
        )
    for e in proposals:
        out.append(
            Candidate(
                question_id("identity", e),
                "identity",
                (doubt("edge", e, w["merge"] * table.precision(shapes[e])),),
                ["same", "different"],
            )
        )
    told = _told_not_come(conn)
    for sid, kind, m, _slot, on_miss in surprises:
        if kind == "overdue" and (on_miss != "ask" or sid in told):
            continue
        weight = w.get(kind)
        if weight is None:
            continue
        about = [doubt("surprise", sid, weight * stakes(m))]
        if m is not None:
            about.insert(0, {"kind": "matter", "id": str(m)})
        options: Any = (
            [{"code": "a"}, {"code": "b"}]
            if kind == "contradiction"
            else [{"code": "confirm"}, {"code": "reject"}]
        )
        out.append(Candidate(question_id(kind, sid), kind, tuple(about), options))
    return out


def _matter(about: Iterable[Mapping[str, Any]]) -> str | None:
    return next((str(a["id"]) for a in about if a["kind"] == "matter"), None)


def settled_in_window(conn: psycopg.Connection) -> set[str]:
    """The matters the past-days read (D-188) both opened and closed: closed, and every statement of every
    step rests on a mail that read queued (`intake.backfill`). Nothing is asked about them: they are over."""
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT h.matter_id FROM perception.matter_head h WHERE h.status = 'closed' "
            "AND EXISTS (SELECT 1 FROM perception.intake i WHERE i.backfill) "
            "AND NOT EXISTS (SELECT 1 FROM perception.edge e "
            "JOIN perception.support s ON s.target_kind = 'edge' AND s.target_id = e.edge_id "
            "LEFT JOIN perception.intake i ON i.observation_id = s.observation_id "
            "WHERE e.to_id = h.matter_id AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys) "
            "AND NOT coalesce(i.backfill, false))"
        ).fetchall()
    }


def refresh(conn: psycopg.Connection, types: GraphTypes, table: cal.Table, config: Config) -> list[UUID]:
    """Write the candidate questions (`candidates`) inside the caller's transaction: new ones inserted,
    candidates updated with their doubts and value, candidates whose doubts are all settled deleted. A
    question in any other state is left as it is. Returns the candidate ids."""
    silenced = {
        (r[0], r[1])
        for r in conn.execute(
            "SELECT q.kind, a ->> 'id' FROM perception.question q, jsonb_array_elements(q.about) a "
            "WHERE q.state = 'dismissed' AND q.reply = 'never' AND a ->> 'kind' = 'matter'"
        ).fetchall()
    }
    settled = settled_in_window(conn)
    for matter in sorted(
        settled
    ):  # a question released before the matter closed inside the window: withdrawn
        conn.execute(
            "UPDATE perception.question SET state = 'expired' WHERE state = 'released' AND about @> %s",
            (Jsonb([{"kind": "matter", "id": matter}]),),
        )
    found = [
        c
        for c in candidates(conn, types, table, config)
        if (c.kind, _matter(c.about)) not in silenced and _matter(c.about) not in settled
    ]
    ids = [c.id for c in found]
    # the merge proposals' questions written at proposal time (tools.run) give way to the manager's own; an
    # `applied` card is the replay's (`replay.write`), never a candidate of the doubts
    conn.execute(
        "DELETE FROM perception.question WHERE state = 'candidate' AND kind <> %s AND NOT (id = ANY(%s))",
        (APPLIED, ids),
    )
    for c in found:
        value = sum(c.doubts.values())
        conn.execute(
            "INSERT INTO perception.question (id, kind, about, options, value, cost) "
            "VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET about = EXCLUDED.about, options = EXCLUDED.options, "
            "value = EXCLUDED.value, cost = EXCLUDED.cost WHERE perception.question.state = 'candidate'",
            (c.id, c.kind, Jsonb(list(c.about)), Jsonb(c.options), value, config.cost),
        )
    return ids


# -- release ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Released:
    released: tuple[UUID, ...]
    expired: tuple[UUID, ...]
    day: date
    before: int  # questions already released that day (`applied` cards never count)
    applied: tuple[UUID, ...] = ()  # the `applied` cards released at once, outside the budget


def _doubts(about: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], float]:
    return {(a["kind"], a["id"]): float(a.get("value", 0.0)) for a in about if a["kind"] in DOUBT_KINDS}


def expire(conn: psycopg.Connection, now: datetime) -> list[UUID]:
    """Released questions past `expires_at` and unanswered expire: their doubts stay "still proposed"."""
    return [
        r[0]
        for r in conn.execute(
            "UPDATE perception.question SET state = 'expired' WHERE state = 'released' AND expires_at <= %s "
            "RETURNING id",
            (now,),
        ).fetchall()
    ]


def release(
    conn: psycopg.Connection,
    now: datetime,
    config: Config,
    zone: str,
    *,
    types: GraphTypes | None = None,
    guards_only: bool = False,
) -> Released:
    """Release at most what is left of the day's budget (see the module docstring), inside the caller's
    transaction. With the playbooks (`types`), the questions whose answer would prevent a pending alarm
    (`overdue.guards`) come first, by value; `guards_only` releases those alone (the overdue check's caller
    runs it just before the check)."""
    from pisa.perception.store import overdue  # overdue reads this module's claims

    expired = expire(conn, now)
    applied = tuple(
        r[0]
        for r in conn.execute(
            "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s "
            "WHERE kind = %s AND state = 'candidate' RETURNING id",
            (now, now + config.expire_after, APPLIED),
        ).fetchall()
    )  # at once and outside the budget: an applied card asks nothing, so it takes no question's place
    tz = ZoneInfo(zone)
    day = now.astimezone(tz).date()
    start = datetime.combine(day, datetime.min.time(), tz)
    before = released_on(conn, start)
    left = config.budget - before
    if left <= 0:
        return Released((), tuple(expired), day, before, applied)
    covered: set[tuple[str, str]] = set()
    for (about,) in conn.execute(
        "SELECT about FROM perception.question WHERE state = 'released' AND kind <> %s", (APPLIED,)
    ).fetchall():
        covered |= set(_doubts(about))
    rows = [
        r
        for r in conn.execute(
            "SELECT id, kind, about, options FROM perception.question WHERE state = 'candidate' "
            "AND kind <> %s AND (ask_window IS NULL OR ask_window @> %s::timestamptz)",
            (APPLIED, now),
        ).fetchall()
        if askable(conn, r[1], r[2], config, zone)
    ]
    keys = content_keys(conn, [(r[0], r[1], r[2], r[3]) for r in rows])
    pool = sorted(((r[0], keys[r[0]], _doubts(r[2])) for r in rows), key=lambda p: p[1])
    guard = overdue.guards(conn, now, types, zone) if types is not None else {}
    chosen: list[UUID] = []
    _cover(pool, chosen, covered, left, config, set(guard))
    if not guards_only:
        _cover(pool, chosen, covered, left, config, None)
    for qid in chosen:
        conn.execute(
            "UPDATE perception.question SET state = 'released', released_at = %s, expires_at = %s, "
            "ask_window = NULL WHERE id = %s",
            (now, now + config.expire_after, qid),
        )
    return Released(tuple(chosen), tuple(expired), day, before, applied)


def released_on(conn: psycopg.Connection, start: datetime) -> int:
    """The questions released in the user's day that starts at `start`: what the day's budget counts. An
    `applied` card is outside the budget, so it never counts."""
    row = conn.execute(
        "SELECT count(*) FROM perception.question WHERE released_at >= %s AND released_at < %s "
        "AND kind <> %s",
        (start, start + timedelta(days=1), APPLIED),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _cover(
    pool: Sequence[tuple[UUID, str, dict[tuple[str, str], float]]],
    chosen: list[UUID],
    covered: set[tuple[str, str]],
    left: int,
    config: Config,
    only: set[UUID] | None,
) -> None:
    """The greedy weighted set cover over the questions of `pool` (id, content key, doubts; those in `only`,
    when given), adding to `chosen` (at most `left` in all) and `covered`. Equal values (to 1e-9, whatever
    order their doubts were summed in) go to the smaller content key (`content_key`), never to the id."""
    while len(chosen) < left:
        best: tuple[float, str, UUID, dict[tuple[str, str], float]] | None = None
        for qid, key, doubts in pool:
            if qid in chosen or (only is not None and qid not in only):
                continue
            gain = sum(v for d, v in doubts.items() if d not in covered)
            if gain < config.cost * config.release_at:
                continue
            value = round(gain / config.cost, 9)
            if best is None or value > best[0] or (value == best[0] and key < best[1]):
                best = (value, key, qid, doubts)
        if best is None:
            break
        chosen.append(best[2])
        covered |= set(best[3])


# What a node is, by content (W9, A1's ruling (a)): its type, its key and soft key facets, and every support
# by the message key of its observation (source, subject, revision: the item's own ids, never the
# observation's digest, which for the user's answer names the question's random id) and its span (part,
# selector). An edge is its type, label and both ends (a `same_as`'s in content order: the store keeps the
# pair in id order); a surprise its kind, slot, the nodes and observations it names and its due time.
_NODE_FACTS = """
    SELECT n.id, n.type, NULL::text, NULL::text, NULL::text, NULL::text, NULL::jsonb, NULL::jsonb
    FROM perception.node n WHERE n.id = ANY(%(ids)s)
    UNION ALL
    SELECT f.node_id, 'facet', f.name, f.issuer, f.value_norm, NULL, NULL, NULL FROM perception.facet f
    WHERE f.node_id = ANY(%(ids)s) AND upper_inf(f.sys) AND f.strength IN ('key', 'soft')
    UNION ALL
    SELECT s.target_id, s.kind, o.source, o.subject, o.revision, g.part_id, g.selector, s.sub_selector
    FROM perception.support s JOIN perception.observation o ON o.id = s.observation_id
    LEFT JOIN perception.segment g ON g.id = s.segment_id
    WHERE s.target_kind = 'node' AND s.target_id = ANY(%(ids)s)
"""
_EDGE_KEYS = """
    SELECT DISTINCT ON (e.edge_id) e.edge_id, e.type,
           CASE WHEN e.type = 'role' THEN coalesce(e.label, '') ELSE '' END, e.from_id, e.to_id
    FROM perception.edge e WHERE e.edge_id = ANY(%s) ORDER BY e.edge_id, e.ver DESC
"""
_SURPRISE_KEYS = """
    SELECT u.id, u.kind, u.slot, u.node_a, u.node_b, a.source, a.subject, a.revision, b.source, b.subject,
           b.revision, u.due_at
    FROM perception.surprise u LEFT JOIN perception.observation a ON a.id = u.observation_a
    LEFT JOIN perception.observation b ON b.id = u.observation_b WHERE u.id = ANY(%s)
"""


def _digest(content: Any) -> str:
    return hashlib.sha256(canonical(content).encode("utf-8")).hexdigest()


def node_keys(conn: psycopg.Connection, nodes: Iterable[UUID]) -> dict[UUID, str]:
    """Each node's content key: the sha-256 of what it is by content (see `_NODE_FACTS`), never an id."""
    facts: dict[UUID, list[str]] = {}
    for r in conn.execute(_NODE_FACTS, {"ids": sorted(set(nodes))}).fetchall():
        facts.setdefault(r[0], []).append(canonical(list(r[1:])))
    return {n: _digest(sorted(f)) for n, f in facts.items()}


def content_keys(
    conn: psycopg.Connection, questions: Sequence[tuple[UUID, str, Any, Any]]
) -> dict[UUID, str]:
    """Each question's content key (`content_key`) by id, for (id, kind, about, options) rows."""
    abouts = [list(q[2]) for q in questions]
    ids: dict[str, set[UUID]] = {}
    for about in abouts:
        for a in about:
            ids.setdefault(a["kind"], set()).add(UUID(str(a["id"])))
    edges = {
        r[0]: (r[1], r[2], r[3], r[4])
        for r in conn.execute(_EDGE_KEYS, (sorted(ids.get("edge", ())),)).fetchall()
    }
    surprises = {
        r[0]: r[1:] for r in conn.execute(_SURPRISE_KEYS, (sorted(ids.get("surprise", ())),)).fetchall()
    }
    keys = node_keys(
        conn,
        {
            *(n for k in ("matter", "node", "standing") for n in ids.get(k, ())),
            *(n for e in edges.values() for n in e[2:]),
            *(n for u in surprises.values() for n in u[2:4] if n is not None),
        },
    )

    def node(n: UUID | None) -> str:
        return keys.get(n, "") if n is not None else ""

    def item(kind: str, id_: UUID) -> list[Any]:
        if kind == "edge" and id_ in edges:
            t, label, a, b = edges[id_]
            ends = [node(a), node(b)]
            return [kind, t, label, *(sorted(ends) if t == "same_as" else ends)]  # a pair kept in id order
        if kind == "surprise" and id_ in surprises:
            k, slot, a, b, *obs, due = surprises[id_]
            at = due.astimezone(UTC).isoformat() if due is not None else ""
            return [kind, k, slot, node(a), node(b), obs, at]
        return [kind, node(id_)]

    return {
        qid: _digest([kind, options, sorted(canonical(item(a["kind"], UUID(str(a["id"])))) for a in about)])
        for (qid, kind, _, options), about in zip(questions, abouts, strict=True)
    }


def content_key(conn: psycopg.Connection, kind: str, about: Any, options: Any) -> str:
    """A question's content key (W9, A1's ruling (a)): the sha-256 of its kind, its options and what each
    thing it is about is, by content: a node by its type, key facets and the message keys and spans of its
    supports (`node_keys`), an edge by its type, label and both ends, a surprise by its kind, slot, the nodes
    and observations it names and its due time; in a fixed order. Never a stored or random id: the same
    captures give the same key in every store, so the release's ties (`_cover`) and anything else that
    orders questions do not depend on the store's random ids."""
    q = UUID(int=0)
    return content_keys(conn, [(q, kind, about, options)])[q]


def card(
    conn: psycopg.Connection, question: UUID, *, config: Config, labels: Labels, types: GraphTypes, lang: str
) -> dict[str, Any]:
    """What the app shows for a question, as typed fields only: its kind, the template and replies in `lang`,
    the state or event label it names, and where its claim came from (`source`: `verified` or `unverified`,
    and `sender`, the claim's display address, when it has one). Never free text.

    `only_sender` (A1's ruling on outside-only claims): true for a `confirm_step` whose every held step
    only outside text states (no clean support: `replay.outside_only`) or rests on a key join (`key_join`:
    only the mail that named the record's key says the record is this matter's; that mail's verification
    and sender are the card's, W8-3) that a mail other than the user's own states (W8-5: the user's own
    mail has no sender to name), the steps a yes makes the user's own event; the card then carries the
    `only_sender` note in `lang` (`note`, filled with `{sender}` by the app), so the user reads that only the
    sender says this."""
    row = conn.execute(
        "SELECT kind, about, options FROM perception.question WHERE id = %s", (question,)
    ).fetchone()
    if row is None:
        raise KeyError("question_unknown")
    kind, about, options = row[0], list(row[1]), row[2]
    matter = _matter(about)
    playbook = None
    if matter is not None:
        node = conn.execute("SELECT type FROM perception.node WHERE id = %s", (UUID(matter),)).fetchone()
        decl = types.matter_of(node[0]) if node is not None else None
        playbook = decl.matter.kind if decl is not None else None
    fields: dict[str, Any] = {}
    source, claim = "verified", None
    only = False
    if kind == "confirm_step":
        to = next(o["to"] for o in options if isinstance(o, Mapping) and o.get("code") == "confirm")
        if playbook is not None:
            fields["state"] = labels.state(playbook, to, lang)
        edge = next((a["id"] for a in about if a["kind"] == "edge"), None)
        if edge is not None:
            source, claim = claim_source(conn, UUID(matter) if matter else None, UUID(edge), types)
            stating = key_join(conn, UUID(matter), UUID(edge)) if matter is not None else None
            if stating and matter is not None:  # the mail that named the record's key says it is this one's
                source, claim = _source_of(conn, UUID(matter), stating, types)
        if matter is not None:
            only = only_sender(
                conn, UUID(matter), [UUID(a["id"]) for a in about if a["kind"] == "edge"], types
            )
    elif kind == "overdue":
        sid = next(a["id"] for a in about if a["kind"] == "surprise")
        slot = conn.execute("SELECT slot FROM perception.surprise WHERE id = %s", (UUID(sid),)).fetchone()
        if slot is not None and playbook is not None:
            fields["event"] = labels.event(playbook, slot[0], lang)
    elif kind in ("identity", "lookalike"):
        edge = next((a["id"] for a in about if a["kind"] == "edge"), None)
        if edge is not None:
            source, claim = claim_source(conn, None, UUID(edge), types)
    elif kind == "contradiction":
        sid = next(a["id"] for a in about if a["kind"] == "surprise")
        obs = conn.execute(
            "SELECT observation_a, observation_b FROM perception.surprise WHERE id = %s", (UUID(sid),)
        ).fetchone()
        if obs is not None and matter is not None:
            sides = [bytes(o) for o in obs if o is not None]
            unanchored = [o for o in sides if not party.author_anchored(conn, UUID(matter), o, types)]
            source = "unverified" if unanchored else "verified"
            claim = unanchored[0] if unanchored else (sides[0] if sides else None)
    out = {
        "question": str(question),
        "kind": kind,
        "template": config.templates.get(kind, {}).get(lang, ""),
        "replies": {r: config.replies[r][lang] for r in REPLIES},
        "fields": fields,
        "source": source,
        "sender": sender(conn, claim),
        "only_sender": only,
    }
    if only:
        out["note"] = config.notes["only_sender"][lang]
    return out


def only_sender(
    conn: psycopg.Connection, matter: UUID, edges: Sequence[UUID], types: GraphTypes | None = None
) -> bool:
    """Whether every one of these held edges of the matter only outside text states (`replay.outside_only`)
    or rests on a key join (`key_join`) that a mail other than the user's own states (a key join only the
    user's own mail states has no sender to name: no note). A yes to them is the user's own event, never a
    confirmation of them (`store.answers` reads the same rule from `outside_only` and `key_join`)."""
    from pisa.perception.store import replay  # replay imports this module

    events = {e.edge_id: e for e in replay.load(conn, matter, types=types)}
    mine = [events[e] for e in edges if e in events]
    return bool(mine) and all(
        replay.outside_only(e) or _sender_named(conn, matter, key_join(conn, matter, e.edge_id), types)
        for e in mine
    )


def _sender_named(
    conn: psycopg.Connection, matter: UUID, stating: Sequence[bytes] | None, types: GraphTypes | None
) -> bool:
    """Whether a key join's word is a sender's other than the user: the stating mail the card names
    (`_source_of`) is not the user's own (`owner_proven`). The user's own mail has no sender to name, so its
    card carries no `only_sender` note (A1's W8-4 ruling 2)."""
    if not stating:
        return False
    _, claim = _source_of(conn, matter, stating, types)
    row = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (claim,)).fetchone()
    return row is not None and row[0] != "owner_proven"


# -- what a contradiction's two sides say, by code (D15, design 5.4) -----------------------------------------

_AMOUNT = re.compile(r"^(?P<pre>[€$£]|eur|usd|gbp)?\s*(?P<body>[\d.,]+)\s*(?P<post>[€$£]|eur|usd|gbp)?$")
_PLAIN = re.compile(r"^\d+$")
_GROUPED = re.compile(r"^\d{1,3}([.,]\d{3})+([.,]\d{1,2})?$")  # 1.234,50 or 1,234.50 (the groups, then cents)
_CENTS = re.compile(r"^(\d+)[.,](\d{1,2})$")
_CURRENCY = {"€": "EUR", "$": "USD", "£": "GBP", "eur": "EUR", "usd": "USD", "gbp": "GBP"}


def _tag(lang: str) -> str:
    return "it-IT" if lang.lower().startswith("it") else "en-US"


def day_shown(day: date, lang: str) -> str:
    """A day as the app shows it, by code: "9 Dec", "9 dic"."""
    return f"{day.day} {MONTHS_SHORT[_tag(lang)][day.month - 1]}"


def _instant(text: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _when_shown(value: str, zone: str, lang: str) -> str | None:
    """A `when` facet's stored value (`perception.when`: an RFC 3339 instant, or a period "start/end") as the
    app shows it: an instant, "Thu 17 Dec, 10:30"; a whole local day, "Thu 17 Dec". Anything else (a week, a
    month, words) is None: not asked."""
    tz, tag = ZoneInfo(zone), _tag(lang)
    first, _, last = value.partition("/")
    start = _instant(first)
    if start is None:
        return None
    local = start.astimezone(tz)
    day = f"{WEEKDAYS_SHORT[tag][local.weekday()]} {local.day} {MONTHS_SHORT[tag][local.month - 1]}"
    if not last or last == first:
        return f"{day}, {local:%H:%M}"
    end = _instant(last)
    if end is None:
        return None
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    whole = local == midnight and end.astimezone(tz) == datetime.combine(
        local.date() + timedelta(days=1), datetime.min.time(), tz
    )
    return day if whole else None


def _amount_shown(value: str, lang: str) -> str | None:
    """An `amount` facet's stored value as the app shows it: a number with at most two decimals and, when it
    names one, the currency's code ("12.50 EUR", "12,50 EUR"). A form that could be read two ways ("1.234") or
    that this does not read is None: not asked."""
    m = _AMOUNT.match(value.strip().casefold())
    if m is None or (m["pre"] and m["post"]):
        return None
    body = m["body"]
    if _PLAIN.match(body):
        whole, cents = body, ""
    elif (c := _CENTS.match(body)) and not _GROUPED.match(body):
        whole, cents = c[1], c[2]
    elif (g := _GROUPED.match(body)) and (g[2] is not None or len({ch for ch in body if ch in ".,"}) == 2):
        whole = re.sub(r"[.,]", "", body[: -len(g[2])] if g[2] is not None else body)
        cents = g[2][1:] if g[2] is not None else ""
    else:
        return None
    number = f"{int(whole)}" + (f".{cents.ljust(2, '0')}" if cents else "")
    if lang.lower().startswith("it"):
        number = number.replace(".", ",")
    code = _CURRENCY.get(m["pre"] or m["post"] or "")
    return f"{number} {code}" if code else number


def sides(
    conn: psycopg.Connection, surprise: UUID, config: Config, zone: str, lang: str
) -> tuple[str, str, str] | None:
    """(the slot, side a, side b) of an open contradiction, each side shown by code from the stored value
    (`_when_shown`, `_amount_shown`); None when the slot is not one `config` asks about, or a side does not
    read: such a contradiction is never a question (D15)."""
    row = conn.execute(
        "SELECT s.slot, "
        "(SELECT value_norm FROM perception.facet WHERE id = s.facet_a ORDER BY ver DESC LIMIT 1), "
        "(SELECT value_norm FROM perception.facet WHERE id = s.facet_b ORDER BY ver DESC LIMIT 1) "
        "FROM perception.surprise s WHERE s.id = %s AND s.kind = 'contradiction'",
        (surprise,),
    ).fetchone()
    if row is None or row[0] not in config.slots or row[1] is None or row[2] is None:
        return None
    read = (lambda v: _when_shown(v, zone, lang)) if row[0] == "when" else (lambda v: _amount_shown(v, lang))
    a, b = read(row[1]), read(row[2])
    return (row[0], a, b) if a is not None and b is not None and a != b else None


def askable(
    conn: psycopg.Connection, kind: str, about: Iterable[Mapping[str, Any]], config: Config, zone: str
) -> bool:
    """Whether a candidate may be released to the user: its kind is one the config releases (D15) and, for a
    contradiction, it names a matter and its slot is a date or an amount whose two sides code can show."""
    if kind not in config.kinds:
        return False
    if kind != "contradiction":
        return True
    about = list(about)
    sid = next((UUID(a["id"]) for a in about if a["kind"] == "surprise"), None)
    return _matter(about) is not None and sid is not None and sides(conn, sid, config, zone, "en") is not None


def snooze_window(now: datetime, config: Config) -> Range[datetime]:
    return Range(now + config.snooze, None, "[)")


__all__ = [
    "APPLIED",
    "APPLIED_REPLY",
    "DOUBT_KINDS",
    "HELD_REASONS",
    "KINDS",
    "LABELS_FILE",
    "NOTES",
    "QUESTIONS_FILE",
    "REPLIES",
    "WAIT_REASONS",
    "Candidate",
    "Config",
    "Labels",
    "Released",
    "awaits",
    "candidates",
    "card",
    "claim_source",
    "content_key",
    "content_keys",
    "edge_shapes",
    "expire",
    "held",
    "key_join",
    "load_config",
    "load_labels",
    "node_keys",
    "only_sender",
    "question_id",
    "refresh",
    "release",
    "released_on",
    "sender",
    "snooze_window",
    "stray",
    "template",
    "wait_claim",
]
