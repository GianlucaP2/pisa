"""The seven graph tools' handlers over the store: one call in, one MCP result out (spec 4.1, 4.2).

`call(session, name, arguments)` runs one tool call inside the caller's transaction and returns a `Result`:
the MCP `structuredContent`, `is_error` for a refusal the model can fix (with a code of spec 4.2), or a
protocol error (V1, JSON-RPC -32602). A `Session` is what a call needs besides its arguments: the connection,
the turn (`tools.turn`), the catalog's graph types, who writes, and the observations in hand (the one under
read, as JSON, with its blob loaders). The executor (`tools.executor`) and the broker's door
(`tools.mcp`) both come through here: there is one path.

**The validations, in the table's order** (the first failure refuses the call or drops the field):

- V1: the arguments satisfy the tool's input schema and nothing more; the tool is one the turn offers (an
  extraction call offers the write tools only); every id names a node or edge the turn has shown (a card, a
  read's result, a node or edge it made) and the store holds. Protocol error, `invalid_params`.
- V2: the turn's budget (`tools.turn.charge`, data in `catalog/budgets.toml`). `budget_exhausted`.
- V3 against the store: each pointer's segment exists, is not expired (its part's text or blob is still
  stored, its observation not purged) and was shown in this call or returned by a read in this turn
  (`perception.turn_segment`). A segment that fails is not shown to the pure checks, which then drop the
  pointer (`pointer_unresolved`); a call left with no evidence is refused. Code copies the span's own
  characters and their hash into the support.
- V3 (pure part), V4, V5 (pure part), V6, V7 (facet names), V8: `plan.validate` on the one call, against a
  `plan.Context` built here from the store (the segments' structure and trust, the ids' types).
- V5 against the store: a pointer outside the observation under read must lie in an observation that already
  supports an endpoint (a node or one of its facets); otherwise it is dropped (`evidence_not_local`), and a
  call left with no evidence is refused.
- V7: a facet's value is copied from the pointed span and its strength is the catalog's for that name; `key`
  only when the value stands whole and its fidelity is `source`, `rendition`, or `decoded` with a valid check
  (else it is kept as `attribute`, `key_demoted`). Then the key guard (`Session.keys`, by default
  `pisa.perception.tools.keys` over `catalog/keys.toml`, given the segment's full source text, or a decoded
  code's value): a span that cannot be a key (`check_key`'s detail) drops the facet (`key_refused`, never
  repaired); a key whose type has no standard validator is stored `soft` (`key_soft`). A soft key is no hard
  key: it is not unique, it confirms no edge (V9 reads `key` facets only) and it accepts no merge; it becomes
  `key` only through `graph.raise_key` (the user's yes, M6). A live `key` another node holds refuses the facet
  (`key_conflict`), and so does a soft key whose value another node holds as a validated `key`; either way a
  same_as proposal between the two follows (`graph.propose_same_as`).
- V9: the grade is `grade.grade` of the supports; for a `part_of` edge code looks for a key match: a live key
  facet of the matter (its own cluster, or an entity a live `role` edge of the matter binds), supported in
  another observation on a span that is not a reading, whose value stands whole in one of the edge's own
  evidence spans (a span that may be evidence and is no reading and no quote). For an event of a kind the
  user does not author (the kind's `author` is not `owner`: what a shop, a carrier or a venue does), one of
  the two statements must lie in a span another author wrote: the user's own chat turns, notes and sent mail
  never confirm by themselves what someone else must do (the steps of a matter the user opens in their own
  words stay below `confirmed` until the other side states its key). Then code adds its own `key_match`
  support and the edge is `confirmed` by key. Nothing else lifts a grade here.
- V10: `when` is a pointer to words (or to a record's field); its span is kept as a support with the slot
  `when`, and code resolves it (`perception.when`: the product's ICU path for words, structure for a field)
  against the observation's capture time and the user's zone (`Session.owner_zone`), or keeps it as words;
  untagged words are read first in the user's language (`Session.owner_lang`), English and the store's.
  The resolved period is stored on the support (`when_valid`, migration 0014) and as the event's `when` facet
  (its normalized value is the period, so two stated times are compared as times, never as words). An event
  whose kind reports what happened (no playbook rule tracks its time) takes the period as its valid time when
  it does not lie after the capture ("yesterday" in a chat is valid yesterday); an event that schedules a
  time (an appointment) keeps its observation's valid time, the time being a field of what it states (spec
  2.2 rule 1). Any other event node's valid time is its observation's. A facet named `when` (a booking's) is
  stored by the same normaliser.
- V11, V12, V13: the graph primitives (`store.graph`): the same call twice returns the same row
  (`created: false`); retraction of own hypotheses only, in scope; a merge is a proposal, accepted only on a
  shared live hard key, with a question candidate for the user. D17: a `create_node` whose key the store
  already holds from the same anchored issuer returns the stored node (`created: false`; journal code
  `key_same_issuer` for an entity, `matter_same_identity` for a matter: `store.binder.same_identity`, which
  the executor asks after the plan's steps).

Every write call, accepted or refused, appends one `change_log` row (`tool_call` or `tool_refused`: the tool,
codes, the target's id; never text); the primitives add their own.

**Pointers' spans** come only from `plan.span` (the pointer's words, as offsets into the segment's text as
shown), and then from the resolver, which copies the source's own characters.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from pisa.catalog.graph import GraphTypes
from pisa.perception import when as whenmod
from pisa.perception.observation import segment_id
from pisa.perception.store import graph
from pisa.perception.store.graph import FacetSpec, Op, Support, Target, Write
from pisa.perception.store.resolve import BlobLoader, ImageSize, Refusal, Resolved, resolve
from pisa.perception.tools import INVALID_PARAMS, READ_TOOLS, WRITE_TOOLS, check_arguments, names
from pisa.perception.tools import keys as keysmod
from pisa.perception.tools import plan as planmod
from pisa.perception.tools import turn as turnmod
from pisa.perception.tools import words as wordmod
from pisa.perception.tools.prompt import shown_text
from pisa.perception.tools.turn import Turn

# the counter of the budget each tool spends
COUNTER: Mapping[str, turnmod.Counter] = {
    "graph.search": "reads",
    "graph.neighbors": "reads",
    "graph.timeline": "reads",
    "graph.create_node": "nodes",
    "graph.create_edge": "edges",
    "graph.propose_merge": "merges",
    "graph.retract": "edges",
}
CODES = (
    "invalid_params",
    "budget_exhausted",
    *planmod.CODES[1:],
    "key_demoted",
    "key_refused",
    "key_soft",
    "key_conflict",
    "conflicting_keys",
    "not_yours",
    "not_in_scope",
)
_KEY_FIDELITY = frozenset({"source", "rendition", "decoded"})
_QUOTE_ORIGINS = frozenset({"quoted", "forwarded"})
_PART_OF = "part_of"
_OWNER = "owner"  # the segment author, and the event kinds' author, that is the user
_LOCAL = re.compile(r"^s[0-9]+$")
# the origins whose text a data block shows as words (`prompt.data_block`): a pointer may name words there
_WORDS_ORIGINS = frozenset({"new", "scene"})


@dataclass(frozen=True)
class Result:
    """One tool call's outcome. `structured` is the MCP `structuredContent`; `is_error` marks a refusal the
    model can fix; `protocol_error` a call that never reached the tool (JSON-RPC `error_code`)."""

    structured: dict[str, Any]
    is_error: bool = False
    code: str | None = None
    protocol_error: bool = False
    error_code: int | None = None
    target: UUID | None = None
    created: bool = False
    refusals: tuple[planmod.Refusal, ...] = ()

    @property
    def text(self) -> str:
        """The result as text, beside `structuredContent` (MCP)."""
        return json.dumps(self.structured, ensure_ascii=False, sort_keys=True)


class KeyGuard(Protocol):
    """V7's key guard: `check_key` gives a refusal detail for a key span that cannot be a key (None: it may),
    given the segment's full source text; `validated` whether the key's type has a standard validator."""

    def check_key(
        self, shown: planmod.Shown, pointer: Mapping[str, Any], facet: str, issuer: str, *, text: str | None
    ) -> str | None: ...

    def validated(self, facet: str, issuer: str) -> bool: ...


@cache
def _key_rules() -> keysmod.KeyRules:
    return keysmod.load()


class CatalogKeys:
    """The key guard of `pisa.perception.tools.keys` over `catalog/keys.toml`."""

    def check_key(
        self, shown: planmod.Shown, pointer: Mapping[str, Any], facet: str, issuer: str, *, text: str | None
    ) -> str | None:
        return keysmod.check_key(shown, pointer, facet, issuer, _key_rules(), text=text)

    def validated(self, facet: str, issuer: str) -> bool:
        return keysmod.validated(facet, issuer, _key_rules())


# the language tags the store has seen, on its parts, segments and descriptions
_SEEN_LANGS = """
    SELECT lang FROM perception.part WHERE lang IS NOT NULL
    UNION SELECT lang FROM perception.segment WHERE lang IS NOT NULL
    UNION SELECT lang FROM perception.description WHERE lang IS NOT NULL
    ORDER BY 1
"""


@dataclass
class Session:
    """What a tool call needs besides its arguments. `observations` maps an observation id (32 bytes) to its
    JSON when the caller holds it (the one under read); any other is rebuilt from the store."""

    conn: psycopg.Connection
    turn: Turn
    types: GraphTypes
    actor: str = "model"  # model | code (a field map)
    observations: dict[bytes, Mapping[str, Any]] = field(default_factory=dict)
    load_blob: BlobLoader | None = None
    image_size: ImageSize | None = None
    keys: KeyGuard = field(default_factory=CatalogKeys)
    owner_zone: str = "UTC"  # the user's zone: what a `when` pointer's words are read in (V10)
    owner_lang: str = ""  # the user's language: the first an untagged `when` pointer's words are read in
    _seen_langs: tuple[str, ...] | None = field(default=None, repr=False)

    def languages(self) -> tuple[str, ...]:
        """The languages untagged words are read in first (`perception.when.known_languages`): the user's,
        English, then the tags the store has seen, read once per session."""
        if self._seen_langs is None:
            self._seen_langs = tuple(r[0] for r in self.conn.execute(_SEEN_LANGS).fetchall())
        return whenmod.known_languages(self.owner_lang, self._seen_langs)

    def op(self, tool: str) -> Op:
        return Op(self.actor, tool=tool, agent=self.turn.agent, turn_id=self.turn.id)


# -- pointers ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Seg:
    """A stored segment as the tools need it."""

    id: bytes
    observation_id: bytes
    observation: Mapping[str, Any]  # the observation JSON (in hand, or rebuilt from the store)
    local: str  # its id in that JSON
    author: str
    origin: str
    instruction: bool
    trust: str
    whole: Resolved  # the whole segment, resolved

    def shown(self, under_read: bytes | None) -> planmod.Shown:
        """What a data block shows of this segment (`prompt.data_block`): its words, for a text of an origin
        that shows them and no instruction."""
        text = self.whole.text
        words = None
        if text is not None and self.origin in _WORDS_ORIGINS and not self.instruction:
            words = wordmod.split(shown_text(text, ""))
        return planmod.Shown(
            local=self.observation_id == under_read,
            author=self.author,
            origin=self.origin,
            trust=self.trust,
            words=words,
            descriptions=(self.whole.description,) if self.whole.description is not None else (),
            instruction=self.instruction,
        )


@dataclass(frozen=True)
class Evidence:
    """A resolved pointer: the support to write and the words it copied."""

    support: Support
    resolved: Resolved
    seg: Seg

    @property
    def words(self) -> str | None:
        return _words(self.resolved)


def _words(r: Resolved) -> str | None:
    """The characters a span states, as code copies them: its text, a string field's value, or a decoded
    code's value when its check is valid. None for anything else (a region, a time span, a caption)."""
    if r.text is not None:
        return r.text
    if isinstance(r.value, str):
        return r.value
    if isinstance(r.value, Mapping) and r.fidelity == "decoded":
        decoded = cast(Mapping[str, Any], r.value)
        if isinstance(decoded.get("value"), str) and decoded.get("check") == "ok":
            return decoded["value"]
    return None


def _rebuilt(conn: psycopg.Connection, obs_id: bytes) -> dict[str, Any] | None:
    """An observation's parts, segments and descriptions as the resolver reads them, from the store. A blob
    part names its stored address in place of its digest; local ids are `s<idx>` and `d<n>`."""
    head = conn.execute(
        "SELECT purged_at IS NOT NULL FROM perception.observation WHERE id = %s", (obs_id,)
    ).fetchone()
    if head is None or head[0]:
        return None
    parts = []
    for pid, role, media_type, fidelity, blob, body, derived_from, parent in conn.execute(
        "SELECT part_id, role, media_type, fidelity, blob_digest, body, derived_from, parent_part "
        "FROM perception.part WHERE observation_id = %s ORDER BY part_id",
        (obs_id,),
    ).fetchall():
        part: dict[str, Any] = {"id": pid, "role": role, "fidelity": fidelity, "media_type": media_type}
        if blob is not None:
            part["blob"] = {"mediaType": media_type, "digest": "sha256:" + bytes(blob).hex(), "size": 0}
        elif body is None:
            continue  # expired: its segments do not resolve
        elif media_type.startswith("text/"):
            part["text"] = body
        else:
            part["json"] = json.loads(body)
        if derived_from:
            part["derived_from"] = derived_from
        if parent:
            part["parent"] = parent
        parts.append(part)
    segments, descriptions = [], []
    for sid, part_id, idx, kind, selector, author, origin, outside in conn.execute(
        "SELECT id, part_id, idx, kind, selector, author, origin, outside FROM perception.segment "
        "WHERE observation_id = %s ORDER BY idx",
        (obs_id,),
    ).fetchall():
        local = f"s{idx}"
        segments.append(
            {"id": local, "part": part_id, "kind": kind, "selector": selector, "author": author,
             "origin": origin, "outside": outside}
        )  # fmt: skip
        for kind_, fidelity, value, partial, agent, gen, version in conn.execute(
            "SELECT kind, fidelity, value, partial, agent, generator, generator_version "
            "FROM perception.description WHERE segment_id = %s ORDER BY id",
            (sid,),
        ).fetchall():
            if value is None:
                continue  # expired
            descriptions.append(
                {"id": f"d{len(descriptions) + 1}", "segment": local, "kind": kind_, "fidelity": fidelity,
                 "partial": partial, "generated_by": {"agent": agent, "name": gen, "version": version},
                 **value}
            )  # fmt: skip
    return {"id": "sha256:" + obs_id.hex(), "data": {"parts": parts, "segments": segments,
            "descriptions": descriptions}}  # fmt: skip


def _segment(session: Session, name: str) -> Seg | None:
    """The stored segment a pointer names (a local id of the observation under read, or a stored id), if it
    exists and is not expired; None otherwise. Seen-ness is checked by the caller."""
    conn, under = session.conn, session.turn.under_read
    stored: bytes | None = None
    obs_id: bytes | None = None
    doc: Mapping[str, Any] | None = None
    if _LOCAL.match(name):
        if under is None or under not in session.observations:
            return None
        doc = session.observations[under]
        local = next((s for s in doc["data"]["segments"] if s["id"] == name), None)
        if local is None:
            return None
        stored, obs_id = bytes.fromhex(segment_id(doc["id"], local["part"], local["selector"])), under
    else:
        try:
            stored = bytes.fromhex(name)
        except ValueError:
            return None
    row = conn.execute(
        "SELECT g.observation_id, g.author, g.origin, g.instruction, o.trust, g.part_id, g.selector "
        "FROM perception.segment g JOIN perception.observation o ON o.id = g.observation_id "
        "WHERE g.id = %s AND o.purged_at IS NULL",
        (stored,),
    ).fetchone()
    if row is None:
        return None
    obs_id = bytes(row[0])
    if doc is None:
        doc = session.observations.get(obs_id) or _rebuilt(conn, obs_id)
        if doc is None:
            return None
    local_id = next(
        (
            s["id"]
            for s in doc["data"]["segments"]
            if segment_id(doc["id"], s["part"], s["selector"]) == stored.hex()
        ),
        None,
    )
    if local_id is None:
        return None
    whole = resolve(doc, {"segment": local_id}, load_blob=session.load_blob, image_size=session.image_size)
    if isinstance(whole, Refusal):
        return None
    return Seg(stored, obs_id, doc, local_id, row[1], row[2], bool(row[3]), row[4], whole)


def _pointers(args: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    out = list(args.get("evidence", ()))
    out += [f["value"] for f in args.get("facets", ())]
    if "when" in args:
        out.append(args["when"])
    return out


def _evidence(
    session: Session, pointer: Mapping[str, Any], seg: Seg, slot: str | None, *, for_key: bool = False
) -> Evidence | str:
    """Resolve a pointer the pure checks kept into a support; a refusal code when its words are not there."""
    span = planmod.span(seg.shown(session.turn.under_read), pointer)
    if isinstance(span, planmod.Refusal):
        return "pointer_unresolved"
    start, end = span
    asked: dict[str, Any] = {"segment": seg.local}
    if pointer.get("description") is not None:
        asked["description"] = pointer["description"]
    if start is not None or end is not None:  # (None, None): the whole segment, as is
        asked["start"], asked["end"] = start, end
    found = resolve(
        seg.observation, asked, for_key=for_key, load_blob=session.load_blob, image_size=session.image_size
    )
    if isinstance(found, Refusal):
        return found.code if found.code == "pointer_resolves_to_reading_for_key" else "pointer_unresolved"
    sub = None
    if start is not None or end is not None:
        sub = {"type": "TextPositionSelector", "start": start, "end": end}
    words = _words(found)
    quote = words
    sha = hashlib.sha256(words.encode("utf-8")).digest() if words is not None else None
    support = Support(
        "evidence",
        session.actor,
        seg.observation_id,
        seg.id,
        sub_selector=sub,
        slot=slot or pointer.get("slot"),
        quote=quote,
        quote_sha=sha,
        as_read=found.as_read,
    )
    return Evidence(support, found, seg)


# -- values ------------------------------------------------------------------------------------------------


def normalize(value: str) -> str:
    """A facet value as compared: NFKC, case folded, white space collapsed. Structure only."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _stands_whole(text: str, start: int, end: int) -> bool:
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    return not (before.isalnum() or after.isalnum())


def contains_whole(text: str, value: str) -> bool:
    """Whether `value` stands whole somewhere in `text` (both normalized)."""
    if not value:
        return False
    at = text.find(value)
    while at >= 0:
        if _stands_whole(text, at, at + len(value)):
            return True
        at = text.find(value, at + 1)
    return False


def _facet_value(ev: Evidence) -> tuple[str, bool] | None:
    """(the value as shown, whether it may be a hard key's), from the resolved span; None: no value."""
    r = ev.resolved
    if r.text is not None:
        whole = ev.seg.whole
        if r.start is None or whole.text is None:
            return r.text, not r.as_read and not r.partial
        if r.description is not None:
            full = ev.seg.whole.text or ""
            s = r.start or 0
            e = r.end if r.end is not None else len(full)
            return r.text, _stands_whole(full, s, e) and not r.as_read and not r.partial
        offset = whole.start or 0
        s, e = (r.start or 0) - offset, (r.end or 0) - offset
        return r.text, _stands_whole(whole.text, s, e) and not r.as_read and not r.partial
    value = r.value
    if isinstance(value, Mapping) and isinstance(value.get("value"), str):  # a decoded code
        decoded = cast(Mapping[str, Any], value)
        return decoded["value"], r.fidelity == "decoded" and decoded.get("check") == "ok" and not r.partial
    if isinstance(value, str | int | float) and not isinstance(value, bool):
        return str(value), not r.as_read and not r.partial
    return None


# -- results -----------------------------------------------------------------------------------------------


def _journal(
    session: Session, name: str, op: str, codes: Sequence[str], target: Target | None = None
) -> None:
    turn = session.turn
    session.conn.execute(
        "INSERT INTO perception.change_log (op_id, turn_id, actor, agent, tool, op, target_kind, target_id, "
        "codes) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (uuid4(), turn.id, session.actor, turn.agent, name, op,
         target.kind if target else None, target.id if target else None, list(codes)),
    )  # fmt: skip


def _rejected(refusals: Sequence[planmod.Refusal]) -> list[dict[str, str]]:
    return [{"field": r.field, "code": r.code} for r in refusals]


def _refused_shape(
    session: Session, name: str, code: str, refusals: Sequence[planmod.Refusal]
) -> dict[str, Any]:
    """A refusal's `structuredContent`: the tool's output fields, empty, with the code."""
    budget = turnmod.remaining(session.conn, session.turn)
    rejected = _rejected(refusals)
    if name == "graph.create_node":
        return {"node": "", "created": False, "status": "provisional", "rejected": rejected, "budget": budget,
                "code": code}  # fmt: skip
    if name == "graph.create_edge":
        return {"edge": "", "created": False, "grade": "hypothesis", "basis": [], "rejected": rejected,
                "budget": budget, "code": code}  # fmt: skip
    if name == "graph.propose_merge":
        return {"proposal": "", "state": "refused", "code": code, "budget": budget}
    if name == "graph.retract":
        return {"retracted": False, "code": code}
    if name == "graph.search":
        return {"results": [], "code": code}
    if name == "graph.neighbors":
        return {"nodes": [], "edges": [], "code": code}
    return {"items": [], "expected": [], "code": code}


def _refuse(
    session: Session,
    name: str,
    code: str,
    refusals: Sequence[planmod.Refusal] = (),
    *,
    detail: str = "",
    held: bool = False,
) -> Result:
    if name in WRITE_TOOLS:
        _journal(session, name, "tool_refused", [c for c in (code, detail, "held" if held else "") if c])
    structured = _refused_shape(session, name, code, refusals)
    if held:
        structured["held"] = True
    return Result(structured, True, code, refusals=tuple(refusals))


def protocol_error(session: Session, name: str, detail: str) -> Result:
    if name in WRITE_TOOLS:
        _journal(session, name, "tool_refused", ["invalid_params", detail])
    return Result(
        {"code": "invalid_params", "detail": detail},
        True,
        "invalid_params",
        protocol_error=True,
        error_code=INVALID_PARAMS,
        refusals=(planmod.Refusal("", "invalid_params", "", detail),),
    )


# -- the call ----------------------------------------------------------------------------------------------


def offered(turn: Turn) -> tuple[str, ...]:
    """The tools a turn of this kind offers: an extraction call needs no read."""
    return WRITE_TOOLS if turn.extraction else names()


def _uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _ids(session: Session, name: str, args: Mapping[str, Any]) -> tuple[dict[str, str], set[str]] | str:
    """V1's ids: each names a node or edge the turn showed and the store holds. Returns the node types
    (id -> type) and the edge ids, or the refusal's detail."""
    conn, nodes, edges = session.conn, {}, set()
    for f, wants in planmod.ID_FIELDS[name]:
        if f not in args:
            continue
        ident = _uuid(args[f])
        if ident is None or str(ident) != args[f]:
            return f"unknown_{wants}"
        if not turnmod.seen_ref(conn, session.turn, wants, ident):
            return f"unknown_{wants}"
        if wants == "node":
            row = conn.execute("SELECT type FROM perception.node WHERE id = %s", (ident,)).fetchone()
            if row is None:
                return "unknown_node"
            nodes[args[f]] = row[0]
        else:
            row = conn.execute(
                "SELECT 1 FROM perception.edge WHERE edge_id = %s LIMIT 1", (ident,)
            ).fetchone()
            if row is None:
                return "unknown_edge"
            edges.add(args[f])
    return nodes, edges


def _unseen_dropped(
    args: dict[str, Any], segs: Mapping[str, Seg], notes: list[planmod.Refusal]
) -> dict[str, Any] | None:
    """A pre-checked call's pointers whose segment the store check did not pass are dropped
    (`pointer_unresolved`); None when no evidence is left."""
    out = dict(args)
    if "evidence" in out:
        kept = []
        for i, p in enumerate(out["evidence"]):
            if p["segment"] in segs:
                kept.append(p)
            else:
                notes.append(
                    planmod.Refusal("n1", "pointer_unresolved", f"/evidence/{i}", "store", dropped=True)
                )
        if not kept:
            return None
        out["evidence"] = kept
    if "facets" in out:
        out["facets"] = [f for f in out["facets"] if f["value"]["segment"] in segs]
    if "when" in out and out["when"]["segment"] not in segs:
        del out["when"]
    return out


def call(
    session: Session,
    name: str,
    arguments: Any,
    *,
    checked: planmod.Step | None = None,
    same: tuple[UUID, str] | None = None,
) -> Result:
    """Run one tool call (see the module docstring), inside the caller's transaction. `checked`: the call's
    step as the plan contract already checked it with the whole plan (the executor's case, so that a step
    keeps what the plan's earlier steps say of it, such as a restatement); its pure refusals and drops then
    stand, and the store's checks follow. `same` (the executor's, for a `graph.create_node`): the stored
    node that is what the call would make, and its code (`store.binder.same_identity`)."""
    if name not in offered(session.turn):
        return protocol_error(session, name if name in names() else "", "unknown_tool")
    found = check_arguments(name, arguments)
    if found:
        return protocol_error(session, name, found[0][0])
    args = dict(arguments)
    ids = _ids(session, name, args)
    if isinstance(ids, str):
        return protocol_error(session, name, ids)
    nodes, edges = ids
    if not turnmod.charge(session.conn, session.turn, COUNTER[name]):
        return _refuse(session, name, "budget_exhausted")
    if name in READ_TOOLS:
        from pisa.perception.tools import read

        return read.run(session, name, args)
    # V3 (store): the segments that exist, are not expired, and were shown or read in this turn
    segs: dict[str, Seg] = {}
    for pointer in _pointers(args):
        key = pointer["segment"]
        if key in segs:
            continue
        seg = _segment(session, key)
        if seg is not None and turnmod.seen_segment(session.conn, session.turn, seg.id):
            segs[key] = seg
    if checked is None:
        context = planmod.Context(
            segments={k: s.shown(session.turn.under_read) for k, s in segs.items()},
            candidates=nodes,
            edges=frozenset(edges),
            extraction=session.turn.extraction,
        )
        checked = planmod.validate(
            [{"ref": "n1", "tool": name, "arguments": args}], session.types, context
        ).steps[0]
    if not checked.accepted:
        last = checked.refusals[-1]
        return _refuse(session, name, last.code, checked.refusals, detail=last.detail, held=last.held)
    notes = list(checked.refusals)
    kept = _unseen_dropped(
        {**dict(checked.arguments), **{f: args[f] for f, _ in planmod.ID_FIELDS[name] if f in args}},
        segs,
        notes,
    )
    if kept is None:
        return _refuse(session, name, "pointer_unresolved", notes)
    args = kept
    if name == "graph.create_node":
        return _create_node(session, args, segs, notes, same)
    if name == "graph.create_edge":
        return _create_edge(session, args, segs, notes)
    if name == "graph.propose_merge":
        return _propose_merge(session, args, segs, notes)
    return _retract(session, args)


# -- evidence of a write -----------------------------------------------------------------------------------


def _supported_by(conn: psycopg.Connection, node_ids: Sequence[UUID]) -> set[bytes]:
    """The observations that support these nodes or their live facets."""
    rows = conn.execute(
        "SELECT DISTINCT s.observation_id FROM perception.support s WHERE (s.target_kind = 'node' "
        "AND s.target_id = ANY(%s)) OR (s.target_kind = 'facet' AND s.target_id IN "
        "(SELECT id FROM perception.facet WHERE node_id = ANY(%s) AND upper_inf(sys)))",
        (list(node_ids), list(node_ids)),
    ).fetchall()
    return {bytes(r[0]) for r in rows}


def _local_or_endpoint(
    session: Session, ev: Evidence, endpoints: Sequence[UUID], cache: dict[str, set[bytes]]
) -> bool:
    """V5 (store): the pointer lies in the observation under read, or in one that supports an endpoint."""
    if ev.seg.observation_id == session.turn.under_read:
        return True
    if not endpoints:
        return False
    if "obs" not in cache:
        cache["obs"] = _supported_by(session.conn, endpoints)
    return ev.seg.observation_id in cache["obs"]


def _evidence_of(
    session: Session,
    args: Mapping[str, Any],
    segs: Mapping[str, Seg],
    notes: list[planmod.Refusal],
    endpoints: Sequence[UUID],
) -> list[Evidence] | str:
    """The call's evidence pointers resolved, V3's copy and V5 against the store; a refusal code when none
    is left."""
    cache: dict[str, set[bytes]] = {}
    out: list[Evidence] = []
    for i, pointer in enumerate(args["evidence"]):
        got = _evidence(session, pointer, segs[pointer["segment"]], None)
        if isinstance(got, str):
            notes.append(planmod.Refusal("n1", "pointer_unresolved", f"/evidence/{i}", got, dropped=True))
            continue
        if not _local_or_endpoint(session, got, endpoints, cache):
            notes.append(planmod.Refusal("n1", "evidence_not_local", f"/evidence/{i}", dropped=True))
            continue
        out.append(got)
    if not out:
        return notes[-1].code if notes else "pointer_unresolved"
    return out


def _captured(conn: psycopg.Connection, obs_id: bytes) -> datetime | None:
    row = conn.execute("SELECT t_captured FROM perception.observation WHERE id = %s", (obs_id,)).fetchone()
    return row[0] if row else None


def _lang(doc: Mapping[str, Any], r: Resolved) -> str | None:
    """The span's own language tag: its description's, else its segment's, else its part's (spec 2.1)."""
    data = doc.get("data", {})
    if r.description is not None:
        d = next((x for x in data.get("descriptions", ()) if x.get("id") == r.description), {})
        if d.get("lang"):
            return str(d["lang"])
    seg = next((x for x in data.get("segments", ()) if x.get("id") == r.segment), {})
    part = next((x for x in data.get("parts", ()) if x.get("id") == r.part), {})
    tag = seg.get("lang") or part.get("lang")
    return str(tag) if tag else None


def _stated(session: Session, ev: Evidence, direction: whenmod.Direction) -> whenmod.Stated | None:
    """V10: the time a pointer's span states, resolved by code (`perception.when`); None: words kept."""
    doc, r = ev.seg.observation, ev.resolved
    if r.kind == "field":
        part = next((p for p in doc.get("data", {}).get("parts", ()) if p.get("id") == r.part), {})
        return whenmod.from_field(r.value, zone=whenmod.record_zone(part) or session.owner_zone)
    words = ev.words
    captured = _captured(session.conn, ev.seg.observation_id)
    if words is None or captured is None:
        return None
    lang = _lang(doc, r)
    return whenmod.from_words(
        words,
        lang=lang,
        captured=captured,
        zone=session.owner_zone,
        direction=direction,
        known=session.languages() if not lang else (),
    )


def _period(stated: whenmod.Stated) -> Range[datetime]:
    start, end = stated.bounds()
    return Range(start, end, "[]" if start == end else "[)")


def _when(
    session: Session, args: Mapping[str, Any], segs: Mapping[str, Seg], direction: whenmod.Direction
) -> tuple[Evidence, whenmod.Stated | None] | None:
    """V10: `when` kept as a support with the slot `when`, with the period code resolved it to (or words)."""
    if "when" not in args:
        return None
    got = _evidence(session, args["when"], segs[args["when"]["segment"]], "when")
    if not isinstance(got, Evidence):
        return None
    stated = _stated(session, got, direction)
    if stated is None:
        return got, None
    support = replace(got.support, when_valid=_period(stated), when_precision=stated.precision)
    return Evidence(support, got.resolved, got.seg), stated


def _valid_of(conn: psycopg.Connection, obs_id: bytes) -> Range[datetime] | None:
    row = conn.execute("SELECT t_valid FROM perception.observation WHERE id = %s", (obs_id,)).fetchone()
    return row[0] if row else None


# -- create_node -------------------------------------------------------------------------------------------


def _facet_specs(
    session: Session,
    type_: str,
    args: Mapping[str, Any],
    segs: Mapping[str, Seg],
    notes: list[planmod.Refusal],
) -> tuple[list[tuple[int, FacetSpec]], list[tuple[int, FacetSpec, UUID]]]:
    """The facets to write, and the soft keys a validated key of another node already holds (V7: refused,
    and a merge proposal follows)."""
    strengths = session.types.facets_of(type_)
    out: list[tuple[int, FacetSpec]] = []
    held: list[tuple[int, FacetSpec, UUID]] = []
    cache: dict[str, set[bytes]] = {}
    for i, facet in enumerate(args.get("facets", ())):
        path = f"/facets/{i}"
        pointer = facet["value"]
        strength = strengths[facet["name"]]
        got = _evidence(
            session, pointer, segs[pointer["segment"]], pointer.get("slot"), for_key=strength == "key"
        )
        if isinstance(got, str) and got == "pointer_resolves_to_reading_for_key":
            got = _evidence(session, pointer, segs[pointer["segment"]], pointer.get("slot"))
            if isinstance(got, Evidence):
                notes.append(planmod.Refusal("n1", "key_demoted", path, "reading"))
                strength = "attribute"
        if isinstance(got, str):
            notes.append(planmod.Refusal("n1", "pointer_unresolved", f"{path}/value", got, dropped=True))
            continue
        if not _local_or_endpoint(session, got, (), cache):
            notes.append(planmod.Refusal("n1", "evidence_not_local", f"{path}/value", dropped=True))
            continue
        value = _facet_value(got)
        if value is None:
            notes.append(
                planmod.Refusal("n1", "pointer_unresolved", f"{path}/value", "no_value", dropped=True)
            )
            continue
        shown, may_key = value
        if strength == "key" and not (may_key and got.resolved.fidelity in _KEY_FIDELITY):
            notes.append(planmod.Refusal("n1", "key_demoted", path, "not_whole"))
            strength = "attribute"
        if strength == "key":  # the key guard: a span that cannot be a key is dropped, never repaired
            seg = got.seg
            # what the guard checks: the segment's text, or a decoded code's value (an image has no text)
            text = (
                seg.whole.text if seg.whole.text is not None or got.resolved.fidelity != "decoded" else shown
            )
            refused = session.keys.check_key(
                seg.shown(session.turn.under_read), pointer, facet["name"], "", text=text
            )
            if refused is not None:
                notes.append(planmod.Refusal("n1", "key_refused", path, refused, dropped=True))
                continue
            if not session.keys.validated(facet["name"], ""):
                notes.append(planmod.Refusal("n1", "key_soft", path, "no_validator"))
                strength = "soft"
        support = Support(
            got.support.kind, got.support.added_by, got.support.observation_id, got.support.segment_id,
            sub_selector=got.support.sub_selector, slot=got.support.slot, quote=shown,
            quote_sha=hashlib.sha256(shown.encode("utf-8")).digest(), as_read=got.support.as_read,
        )  # fmt: skip
        norm = normalize(shown)
        if facet["name"] == whenmod.TIME_FACET:  # a time is stored as the period it states (V10)
            stated = _stated(session, got, whenmod.direction_of(_event_kind(session, type_), session.types))
            norm = stated.canonical() if stated is not None else norm
        spec = FacetSpec(facet["name"], norm, strength, "", shown, (support,))
        holder = _validated_holder(session.conn, spec) if strength == "soft" else None
        if holder is not None:
            held.append((i, spec, holder))
            continue
        out.append((i, spec))
    return out, held


def _event_kind(session: Session, type_: str) -> str | None:
    return type_.removeprefix("event.") if session.types.node_class(type_) == "event" else None


def _validated_holder(conn: psycopg.Connection, spec: FacetSpec) -> UUID | None:
    row = conn.execute(
        "SELECT node_id FROM perception.facet WHERE name = %s AND issuer = %s AND value_norm = %s "
        "AND strength = 'key' AND upper_inf(sys) LIMIT 1",
        (spec.name, spec.issuer, spec.value_norm),
    ).fetchone()
    return row[0] if row else None


def _create_node(
    session: Session,
    args: dict[str, Any],
    segs: Mapping[str, Seg],
    notes: list[planmod.Refusal],
    same: tuple[UUID, str] | None = None,
) -> Result:
    """`same`: the node the store already holds for what this call would make, and the code that says why
    (`store.binder.same_identity`): the call's evidence and facets join it, and nothing is made."""
    name = "graph.create_node"
    conn, types = session.conn, session.types
    type_ = args["type"]
    cls = types.node_class(type_)
    assert cls is not None  # V6 passed
    evidence = _evidence_of(session, args, segs, notes, ())
    if isinstance(evidence, str):
        return _refuse(session, name, evidence, notes)
    facets, held = _facet_specs(session, type_, args, segs, notes)
    supports = [e.support for e in evidence]
    kind = _event_kind(session, type_)
    when = _when(session, args, segs, whenmod.direction_of(kind, types))
    valid = _valid_of(conn, evidence[0].seg.observation_id) if cls == "event" else None
    if when is not None:
        said, stated = when
        supports.append(said.support)
        if stated is not None and cls == "event":
            named = {spec.name for _, spec in facets}
            if whenmod.TIME_FACET in types.facets_of(type_) and whenmod.TIME_FACET not in named:
                facets.append(
                    (
                        -1,
                        FacetSpec(
                            whenmod.TIME_FACET,
                            stated.canonical(),
                            "attribute",
                            "",
                            said.words,
                            (said.support,),
                        ),
                    )
                )
            captured = _captured(conn, evidence[0].seg.observation_id)
            if kind not in whenmod.schedules(types) and captured is not None and stated.start <= captured:
                valid = _period(stated)  # what happened, when the words say it did
    op = session.op(name)
    if same is not None:
        w = graph.join_node(conn, op, same[0], code=same[1], supports=supports, facets=[f for _, f in facets])
    else:
        w = graph.create_node(
            conn, op, type=type_, cls=cls, supports=supports, facets=[f for _, f in facets],
            attrs=args.get("attrs"), valid=valid,
        )  # fmt: skip
    if not w.accepted or w.target_id is None:
        return _refuse(session, name, w.codes[0] if w.codes else "refused", notes)
    node_id = w.target_id
    turnmod.show_refs(conn, session.turn, "node", [node_id])
    kept = []
    for (i, spec), fw in zip(facets, w.facets, strict=True):
        if i < 0:
            continue  # code's own `when` facet (V10): no argument of the call, nothing to report
        if fw.accepted:
            kept.append({"name": spec.name, "strength": spec.strength})
            continue
        notes.append(
            planmod.Refusal("n1", fw.codes[0] if fw.codes else "refused", f"/facets/{i}", dropped=True)
        )
        if "key_conflict" in fw.codes and fw.holder is not None:  # V7: a merge proposal between the two
            graph.propose_same_as(
                conn,
                op,
                node_id,
                fw.holder,
                supports=list(spec.supports),
                corroboration=session.turn.corroboration,
            )
    for i, spec, holder in held:  # V7: a soft key a validated key of another node holds
        notes.append(planmod.Refusal("n1", "key_conflict", f"/facets/{i}", "validated_holder", dropped=True))
        if holder != node_id:
            graph.propose_same_as(
                conn,
                op,
                node_id,
                holder,
                supports=list(spec.supports),
                corroboration=session.turn.corroboration,
            )
    status = conn.execute("SELECT status FROM perception.node WHERE id = %s", (node_id,)).fetchone()
    codes = ["created" if w.created else "exists", *([same[1]] if same else []), *(r.code for r in notes)]
    _journal(session, name, "tool_call", codes, Target("node", node_id))
    structured = {
        "node": str(node_id),
        "created": w.created,
        "status": "confirmed" if status and status[0] == "confirmed" else "provisional",
        "facets": kept,
        "rejected": _rejected(notes),
        "budget": turnmod.remaining(conn, session.turn),
    }
    return Result(structured, target=node_id, created=w.created, refusals=tuple(notes))


# -- create_edge -------------------------------------------------------------------------------------------


def _matter_keys(conn: psycopg.Connection, matter: UUID) -> list[tuple[UUID, str]]:
    """(facet id, value_norm) of the live key facets on the matter's side: its own cluster, and the clusters
    of the entities its live `role` edges bind."""
    rows = conn.execute(
        """
        WITH side AS (
            SELECT id FROM perception.node
            WHERE canonical_id = (SELECT canonical_id FROM perception.node WHERE id = %s)
            UNION
            SELECT n.id FROM perception.edge e
            JOIN perception.node b ON b.id = e.to_id
            JOIN perception.node n ON n.canonical_id = b.canonical_id
            WHERE e.from_id = %s AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)
        )
        SELECT f.id, f.value_norm FROM perception.facet f JOIN side ON side.id = f.node_id
        WHERE f.strength = 'key' AND upper_inf(f.sys) ORDER BY f.id
        """,
        (matter, matter),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


# A span of a support as the key match reads it: (observation, segment, sub_selector, the copied words), on a
# segment that may be evidence, is no reading and no quote: the edge's own, and the other part_of edges' into
# its matter.
_SPANS = """
    SELECT s.observation_id, s.segment_id, s.sub_selector, s.quote, g.author FROM perception.support s
    JOIN perception.segment g ON g.id = s.segment_id
    JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
    WHERE s.kind = 'evidence' AND s.state = 'resolved' AND s.quote IS NOT NULL AND NOT s.as_read
      AND p.fidelity IN ('source', 'rendition', 'decoded') AND NOT g.instruction
      AND g.origin NOT IN ('quoted', 'forwarded', 'signature', 'boilerplate') AND s.target_kind = 'edge'
"""
# The edge's own spans in a stable order (the segment, then the offsets, then the words): the key match takes
# the first span that holds, and a support's id is random, so ordering by it made the chosen span differ
# from run to run.
_OWN_SPANS = _SPANS + (
    " AND s.target_id = %s ORDER BY s.segment_id, (s.sub_selector->>'start')::int NULLS FIRST, "
    "(s.sub_selector->>'end')::int NULLS FIRST, s.sub_selector::text NULLS FIRST, s.quote"
)
_OTHER_SPANS = (
    _SPANS  # noqa: S608 (constants only)
    + " AND s.target_id IN (SELECT edge_id FROM perception.edge WHERE to_id = %s AND type = 'part_of' "
    "AND status = 'live' AND upper_inf(sys) AND edge_id <> %s)"
)


def _needs_other_author(conn: psycopg.Connection, edge_id: UUID, types: GraphTypes) -> bool:
    """Whether the edge's event is of a kind the user does not author (`author` is not `owner`): what a
    counterpart, a carrier or anyone but the user does. The user's own words alone never confirm such a
    step: its key match needs one of its two statements in a span another author wrote."""
    row = conn.execute(
        "SELECT n.type FROM perception.edge e JOIN perception.node n ON n.id = e.from_id "
        "WHERE e.edge_id = %s AND upper_inf(e.sys)",
        (edge_id,),
    ).fetchone()
    head, _, kind = (row[0] if row else "").partition(".")
    event = types.events.get(kind) if head == "event" else None
    return event is None or event.author != _OWNER


def key_match(
    conn: psycopg.Connection, edge_id: UUID, matter: UUID, types: GraphTypes
) -> tuple[Support, bool] | None:
    """V9's code support for a `part_of` edge into `matter`, from the store (see the module docstring): a
    live key of the matter's side stands whole in one of the edge's own evidence spans, and another
    observation states it too (the key facet's own support there, or the evidence of another live `part_of`
    edge into the matter); every span counted may be evidence, is no reading and no quote. For an event of a
    kind the user does not author, one of the two spans is another author's than the user's: the user's
    own statements never confirm by themselves what someone else must do. With whether both statements are
    an anchored author's (`party.key_anchored`, A1's W9 ruling (b): keys count only from anchored senders or
    the user), an anchored pair first. None otherwise."""
    from pisa.perception.store import party  # store.party reads this module's `normalize`

    keys = _matter_keys(conn, matter)
    if not keys:
        return None
    own = conn.execute(_OWN_SPANS, (edge_id,)).fetchall()
    if not own:
        return None
    others = conn.execute(_OTHER_SPANS, (matter, edge_id)).fetchall()
    needs_other = _needs_other_author(conn, edge_id, types)
    pairs: list[tuple[Support, bytes, list[bytes]]] = []  # the key match, its own end, the other statements
    for obs, seg, sub, quote, author in own:
        text = normalize(quote)
        # the other statement must be another author's when this one is the user's and the step is not
        other_author = needs_other and author == _OWNER
        for facet_id, value in keys:
            if not contains_whole(text, value):
                continue
            elsewhere = [
                bytes(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT s.observation_id FROM perception.support s "
                    "JOIN perception.segment g ON g.id = s.segment_id "
                    "JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id "
                    "WHERE s.target_kind = 'facet' AND s.target_id = %s AND s.observation_id <> %s "
                    "AND p.fidelity <> 'reading' AND NOT s.as_read AND (NOT %s OR g.author <> %s) "
                    "ORDER BY s.observation_id",
                    (facet_id, obs, other_author, _OWNER),
                ).fetchall()
            ]
            elsewhere += [
                bytes(o)
                for o, _, _, q, a in others
                if bytes(o) != bytes(obs)
                and not (other_author and a == _OWNER)
                and contains_whole(normalize(q), value)
            ]
            if elsewhere:
                pairs.append(
                    (Support("key_match", "code", bytes(obs), bytes(seg), sub, "key"), bytes(obs), elsewhere)
                )
    if not pairs:
        return None
    ok = party.key_anchored(conn, matter, {o for _, x, e in pairs for o in (x, *e)}, types)
    anchored = next((m for m, x, e in pairs if x in ok and any(o in ok for o in e)), None)
    return (anchored, True) if anchored is not None else (pairs[0][0], False)


def _create_edge(
    session: Session, args: dict[str, Any], segs: Mapping[str, Seg], notes: list[planmod.Refusal]
) -> Result:
    name = "graph.create_edge"
    conn = session.conn
    from_id, to_id = UUID(args["from"]), UUID(args["to"])
    evidence = _evidence_of(session, args, segs, notes, (from_id, to_id))
    if isinstance(evidence, str):
        return _refuse(session, name, evidence, notes)
    supports = [e.support for e in evidence]
    row = conn.execute("SELECT type FROM perception.node WHERE id = %s", (from_id,)).fetchone()
    when = _when(
        session,
        args,
        segs,
        whenmod.direction_of(_event_kind(session, row[0]) if row else None, session.types),
    )
    if when is not None:
        supports.append(when[0].support)
    op = session.op(name)
    rule = session.turn.corroboration
    w = graph.create_edge(
        conn, op, from_id=from_id, to_id=to_id, type=args["type"], supports=supports, label=args.get("label"),
        corroboration=rule, reason=args.get("reason"),
    )  # fmt: skip
    if not w.accepted or w.target_id is None:
        return _refuse(session, name, w.codes[0] if w.codes else "refused", notes)
    edge_id = w.target_id
    if args["type"] == _PART_OF:
        w = code_supports(conn, edge_id, to_id, rule, session.types) or w
    turnmod.show_refs(conn, session.turn, "edge", [edge_id])
    codes = ["created" if w.created else "exists", *(r.code for r in notes)]
    _journal(session, name, "tool_call", codes, Target("edge", edge_id))
    grade, basis = w.grade or "hypothesis", list(w.basis)
    structured = {
        "edge": str(edge_id),
        "created": w.created,
        "grade": grade,
        "basis": basis,
        "rejected": _rejected(notes),
        "budget": turnmod.remaining(conn, session.turn),
    }
    return Result(structured, target=edge_id, created=w.created, refusals=tuple(notes))


def code_supports(
    conn: psycopg.Connection, edge_id: UUID, matter: UUID, rule: Any, types: GraphTypes
) -> Write | None:
    """Add code's key match to a `part_of` edge when one holds; the regraded write, or None. A key match
    with a statement no anchored author made (`key_match`) is kept held (`support.state = 'held'`): it counts
    for no grade, under any key guard, and the replay names the edge with a key claim (A1's W9 ruling (b),
    `store.keyclaim`)."""
    found = key_match(conn, edge_id, matter, types)
    if found is None:
        return None
    support, anchored = found
    op = Op("code", tool="graph.create_edge")
    w = graph.add_support(conn, op, Target("edge", edge_id), support, corroboration=rule)
    if w.accepted and not anchored:
        conn.execute(
            "UPDATE perception.support SET state = 'held' WHERE target_kind = 'edge' AND target_id = %s "
            "AND kind = 'key_match' AND added_by = 'code' AND route IS NULL AND observation_id = %s "
            "AND segment_id = %s",
            (edge_id, support.observation_id, support.segment_id),
        )
        w = graph.regrade(conn, Target("edge", edge_id), op, corroboration=rule)
    return Write(True, edge_id, False, w.codes, w.grade, w.basis) if w.accepted else None


# -- propose_merge -----------------------------------------------------------------------------------------


def _question(conn: psycopg.Connection, edge_id: UUID) -> UUID:
    """The question candidate for a merge proposal (one per proposal; `store.questions` prices it)."""
    # imported here: store.questions reads store.party, which reads this module's `normalize`
    from pisa.perception.store import questions

    qid = questions.question_id("identity", edge_id)
    conn.execute(
        "INSERT INTO perception.question (id, kind, about, options, value, cost) "
        "VALUES (%s, 'identity', %s, %s, 0, 0) ON CONFLICT (id) DO NOTHING",
        (qid, Jsonb([{"kind": "edge", "id": str(edge_id)}]), Jsonb(["same", "different"])),
    )
    return qid


def _propose_merge(
    session: Session, args: dict[str, Any], segs: Mapping[str, Seg], notes: list[planmod.Refusal]
) -> Result:
    name = "graph.propose_merge"
    conn = session.conn
    a, b = UUID(args["a"]), UUID(args["b"])
    evidence = _evidence_of(session, args, segs, notes, (a, b))
    if isinstance(evidence, str):
        return _refuse(session, name, evidence, notes)
    w = graph.propose_same_as(
        conn, session.op(name), a, b, supports=[e.support for e in evidence],
        corroboration=session.turn.corroboration, reason=args.get("reason"),
    )  # fmt: skip
    if not w.accepted or w.target_id is None:
        return _refuse(session, name, w.codes[0] if w.codes else "refused", notes)
    turnmod.show_refs(conn, session.turn, "edge", [w.target_id])
    structured: dict[str, Any] = {
        "proposal": str(w.target_id),
        "state": w.state or "proposed",
        "budget": turnmod.remaining(conn, session.turn),
    }
    if w.state == "proposed":
        structured["question"] = str(_question(conn, w.target_id))
    _journal(session, name, "tool_call", [w.state or "proposed"], Target("edge", w.target_id))
    return Result(structured, target=w.target_id, created=w.created, refusals=tuple(notes))


# -- retract -----------------------------------------------------------------------------------------------


def _retract(session: Session, args: dict[str, Any]) -> Result:
    name = "graph.retract"
    edge_id = UUID(args["edge"])
    w = graph.retract(
        session.conn, session.op(name), edge_id, outside_context=session.turn.outside,
        under_read=session.turn.under_read,
    )  # fmt: skip
    if not w.accepted:
        code = w.codes[0] if w.codes else "not_yours"
        _journal(session, name, "tool_refused", [code], Target("edge", edge_id))
        return Result({"retracted": False, "code": code}, True, code)
    _journal(session, name, "tool_call", list(w.codes), Target("edge", edge_id))
    return Result({"retracted": True}, target=edge_id)


__all__ = [
    "CODES",
    "COUNTER",
    "CatalogKeys",
    "Evidence",
    "KeyGuard",
    "Result",
    "Seg",
    "Session",
    "call",
    "code_supports",
    "contains_whole",
    "key_match",
    "normalize",
    "offered",
    "protocol_error",
]
