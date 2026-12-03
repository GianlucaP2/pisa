"""The importer of people, places, organisations and the user's own identity (perception spec 7, M4's T4.5).

A contacts card (`adapters.contacts`: one vCard 4.0 card as a JSContact card, sense `contacts`) becomes graph
rows through the same ingest and tools as every other observation, with no model call: `plan_for(observation)`
builds by code the plan a model would emit, and `import_card` runs it through the executor
(`tools.executor.execute`, `made_by = code`), so every write passes V1 to V13.

**The plan**, by the card's `kind`, citing only field segments by JSON Pointer (nothing here reads words):

- `individual`: a `person` node at `/uid`, with an `email` facet per address, a `phone` facet per number
  (both `key` in the catalog) and its `name`; then an `org` node (its `name`) per organisation, and a `place`
  node (its `address`) per postal address with a `located_at` edge from the person;
- `org`: an `org` node with its `name`, and its places as above;
- `location`: a `place` node with its `name` and its first `address`;
- `group`: nothing (an empty plan, `skipped = "group"`).

A node holds at most the eight facets a `create_node` call takes: the name first, then the addresses and the
numbers in the card's order (the rest are left out: `FACETS_MAX`).

**The user's word on their own keys.** An email or a phone number has no standard check, so the tools store
it `soft` (V7): it confirms nothing and accepts no merge. The card the user marked as their own (record
`self`, an `owner_proven` capture from the signed app) is the user's own statement of who they are: after the
plan, in a second transaction (a facet is raised in a later transaction than it was written), the user's own
word is recorded as an `owner` support on the person node (which makes it the user's: `store.identity`) and
on each of its soft keys, and each is raised to `key` (`graph.raise_key`). So the user's confirmed addresses
are hard keys of the user's node (stage 0's "owner identity: the owner entity's hard facets"), and the proof
`account_sent` holds only for them (`store.ingest`). With `hard = "all"`, every imported card's keys are
raised on the user's word too (the user's own address book); the default is the user's own card only.

**Idempotence.** A card already imported (its observation stored and supporting a node) is not planned
again: the result names the nodes it supports (`created = False`). A later revision of a card is a new
observation and plans afresh; its node may then meet the earlier one's hard key, and V7 turns that into a
merge proposal, never a silent merge.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception.store import graph
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.graph import Op, Support, Target
from pisa.perception.store.identity import SELF_TYPE
from pisa.perception.store.ingest import Gate
from pisa.perception.tools import run
from pisa.perception.tools.executor import Executed, execute

SENSE = "contacts"
MADE_BY = "code"
AGENT = "contacts.import"
FACETS_MAX = 8  # the most facets one create_node call takes (tools/schema.json)
Hard = Literal["self", "all"]
_KEYS = ("email", "phone")


@dataclass(frozen=True)
class CardPlan:
    plan: tuple[dict[str, Any], ...]
    nodes: Mapping[str, str] = field(default_factory=dict)  # ref -> node type
    skipped: str | None = None  # why the plan is empty: no_record, group


@dataclass(frozen=True)
class Imported:
    status: str  # the ingest's status
    nodes: tuple[UUID, ...] = ()  # the nodes the card supports
    created: bool = False
    raised: int = 0  # soft keys raised to `key` on the user's word
    refusals: tuple[tuple[str, str], ...] = ()  # (ref, code) of every refused step and dropped field
    executed: Executed | None = None


def _record(data: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]] | None:
    for part in data["parts"]:
        if part["role"] == "record" and isinstance(part.get("json"), Mapping):
            return part["id"], part["json"]
    return None


def _fields(data: Mapping[str, Any], part: str) -> dict[str, str]:
    """JSON Pointer -> the local id of the field segment that points at it."""
    out: dict[str, str] = {}
    for seg in data["segments"]:
        sel = seg["selector"]
        first = sel[0] if isinstance(sel, list) else sel
        if seg["part"] == part and first.get("type") == "FragmentSelector":
            out.setdefault(first["value"], seg["id"])
    return out


def plan_for(observation: Mapping[str, Any]) -> CardPlan:
    """The code-made plan for one contacts card (see the module docstring)."""
    data = observation["data"]
    found = _record(data)
    if found is None:
        return CardPlan((), skipped="no_record")
    part, card = found
    segs = _fields(data, part)
    kind = card.get("kind", "individual")
    if kind == "group":
        return CardPlan((), skipped="group")
    steps: list[dict[str, Any]] = []
    nodes: dict[str, str] = {}

    def at(pointer: str, slot: str | None = None) -> dict[str, Any]:
        pointer_ = {"segment": segs[pointer]}
        if slot is not None:
            pointer_["slot"] = slot
        return pointer_

    def node(type_: str, evidence: str, facets: list[tuple[str, str, str]]) -> str:
        ref = f"n{len(steps) + 1}"
        args: dict[str, Any] = {"type": type_, "evidence": [at(evidence)]}
        kept = [{"name": n, "value": at(p, slot)} for n, p, slot in facets if p in segs][:FACETS_MAX]
        if kept:
            args["facets"] = kept
        args["reason"] = f"contacts {type_}"
        steps.append({"ref": ref, "tool": "graph.create_node", "arguments": args})
        nodes[ref] = type_
        return ref

    def pointers(group: str, member: str) -> list[str]:
        return [f"/{group}/{k}/{member}" for k in card.get(group, {}) if f"/{group}/{k}/{member}" in segs]

    name = [("name", "/name/full", "name")] if "/name/full" in segs else []
    addresses = pointers("addresses", "full")
    if kind == "location":
        node("place", "/uid", name + [("address", p, "attribute") for p in addresses[:1]])
        return CardPlan(tuple(steps), nodes)
    if kind == "org":
        holder = node("org", "/uid", name)
    else:
        keys = [("email", p, "key") for p in pointers("emails", "address")]
        keys += [("phone", p, "key") for p in pointers("phones", "number")]
        holder = node("person", "/uid", name + keys)
        for p in pointers("organizations", "name"):
            node("org", p, [("name", p, "name")])
    for p in addresses:
        place = node("place", p, [("address", p, "attribute")])
        steps.append(
            {
                "ref": f"n{len(steps) + 1}",
                "tool": "graph.create_edge",
                "arguments": {
                    "from": f"${holder}",
                    "to": f"${place}",
                    "type": "located_at",
                    "evidence": [at(p)],
                    "reason": "contacts located_at",
                },
            }
        )
    return CardPlan(tuple(steps), nodes)


def _supported(conn: psycopg.Connection, obs_id: bytes) -> list[UUID]:
    rows = conn.execute(
        "SELECT DISTINCT s.target_id FROM perception.support s JOIN perception.node n ON n.id = s.target_id "
        "WHERE s.target_kind = 'node' AND s.observation_id = %s ORDER BY 1",
        (obs_id,),
    ).fetchall()
    return [r[0] for r in rows]


def _own_word(conn: psycopg.Connection, obs_id: bytes, people: Sequence[UUID], is_self: bool) -> int:
    """The user's word on the card (see the module docstring): an `owner` support on the user's node and on
    each soft key of `people` that this card supports, each key raised. Returns the keys raised."""
    op = Op("owner", tool="contacts.import", agent=AGENT)
    uid = conn.execute(
        "SELECT g.id FROM perception.segment g WHERE g.observation_id = %s AND g.selector->>'value' = '/uid'",
        (obs_id,),
    ).fetchone()
    raised = 0
    for person in people:
        if is_self and uid is not None:
            w = graph.add_support(
                conn, op, Target("node", person), Support("owner", "owner", obs_id, bytes(uid[0])),
                corroboration="strict",
            )  # fmt: skip
            assert w.accepted, w.codes
        for facet_id, seg in conn.execute(
            "SELECT DISTINCT f.id, s.segment_id FROM perception.facet f JOIN perception.support s "
            "ON s.target_kind = 'facet' AND s.target_id = f.id WHERE f.node_id = %s AND upper_inf(f.sys) "
            "AND f.strength IN ('soft', 'key') AND f.name = ANY(%s) AND s.observation_id = %s "
            "AND s.segment_id IS NOT NULL ORDER BY 1",
            (person, list(_KEYS), obs_id),
        ).fetchall():
            w = graph.add_support(
                conn, op, Target("facet", facet_id), Support("owner", "owner", obs_id, bytes(seg)),
                corroboration="strict",
            )  # fmt: skip
            assert w.accepted, w.codes
            r = graph.raise_key(conn, op, facet_id)
            raised += "raised" in r.codes
    return raised


def import_card(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    *,
    types: GraphTypes,
    gate: Gate,
    blobs: BlobStore,
    owner_zone: str,
    keys: run.KeyGuard | None = None,
    hard: Hard = "self",
) -> Imported:
    """Ingest one contacts card and import it (see the module docstring), in two transactions: the plan
    through the executor, then the user's word on the keys."""
    if observation["data"]["sense"] != SENSE:
        raise ValueError("not_a_contacts_card")
    obs_id = bytes.fromhex(observation["id"].removeprefix("sha256:"))
    with conn.transaction():
        already = _supported(conn, obs_id)
    if already:
        return Imported("duplicate", tuple(already))
    cp = plan_for(observation)
    ex = execute(
        conn, observation, list(cp.plan), types=types, gate=gate, blobs=blobs, owner_zone=owner_zone,
        actor=MADE_BY, keys=keys,
    )  # fmt: skip
    if ex.ingest.status == "refused":
        return Imported("refused", refusals=tuple(ex.refusals), executed=ex)
    people = [ex.made[r] for r, t in cp.nodes.items() if t == "person" and r in ex.made]
    is_self = observation["type"] == SELF_TYPE
    raised = 0
    if people and (is_self or hard == "all"):
        with conn.transaction():
            row = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (obs_id,)).fetchone()
            if row is not None and row[0] == "owner_proven":
                raised = _own_word(conn, obs_id, people, is_self)
    with conn.transaction():
        nodes = _supported(conn, obs_id)
    created = any(s.result.created for s in ex.steps if s.tool == "graph.create_node")
    return Imported(ex.ingest.status, tuple(nodes), created, raised, tuple(ex.refusals), ex)


__all__ = ["FACETS_MAX", "SENSE", "CardPlan", "Imported", "import_card", "plan_for"]
