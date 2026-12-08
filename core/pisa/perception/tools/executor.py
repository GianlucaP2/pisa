"""The executor of an extraction plan (spec 4.4, D-142): one observation, its plan, one transaction.

`execute(conn, observation, plan, ...)` runs, in one transaction:

1. **one ingest** of the observation through the real entry point (`store.ingest`, with the caller's gate);
   a refused observation runs no plan (there is nothing to cite), a duplicate runs it again (every write is
   idempotent, V11). For a model's plan, the extraction call's **priming set** is recorded
   (`store.expectation.record_priming`: the awaited expectations of the observation's sense at its time and
   the facets their cues name), record-only: the call is never shown it yet;
2. **the plan**, in order, each step through the tools' one path (`tools.run.call`) in an extraction turn
   whose context is the data block the call showed (`prompt.data_block` over the observation and the candidate
   cards: its segments are "shown in this call", its cards the ids the plan may name), with the trust level
   and the outside marks the store computed, never the adapter's own (V8 reads the store's level). `$n`
   names the node or edge an earlier step made. A refused step drops only what spec 4.2 says: its own
   write, and any later step that names it (`invalid_params`, `refused_ref`); a dropped field drops only
   that field. The plan goes on. The steps run first as a trial in a savepoint: when one of them made a
   node the store already holds under one key of one anchored issuer (D17, `store.binder.same_identity`:
   a second entity for a soft key, a second matter for a booking or an order), the trial is undone and the
   plan runs again with that step answered by the stored node (`created: false`), so nothing is made twice;
3. **the corroboration pass** (`store.copass.after_plan`): code's own `structure` supports (the same parent,
   thread or record, and A1's ruling 2: a soft key a field map read from an independent structured record)
   on every live `part_of` edge into a matter the plan's edges point into. `field_maps` say which field of
   a record states a key and which party a record's source is (ruling 2); without them the pass reads no
   record field. Before it, the matters' party addresses (`store.party.anchor`: the recipients of the
   user's own sent mail, an aligned-authenticated sender) are written, which `party_key` reads;
4. **mention linking** (`store.mentions.link`): each segment of the observation that states a known entity's
   live key, soft key or name whole, or that is the words of an actor the store knows, is tied to that
   entity as a `mention` row: evidence of mention only, read by no grade;
5. **regrade**: every edge and node the plan touched is recomputed from its supports (`graph.regrade`);
6. **the replay** (`store.replay.run`, spec 3.6): every matter one of the plan's edges or event nodes points
   into or out of is replayed, and its `matter_state`, `matter_head`, question candidates and expectations
   written (an event that meets a missed expectation withdraws its overdue surprise);
7. **contradictions** (`store.contradiction.detect`): in the scopes the plan's nodes and edges reach, two
   live values of a single-valued slot stated by independent observations become a `surprise` row, which
   changes no grade and no state;
8. **late binding** (B6, with `field_maps`): a structured record that waited (`fieldmap` `skipped =
   "waits"`, `store.waiting`) and that a matter step 6 replayed now awaits at the record's time (a late
   order mail; an order step the shop takes after the user's own word only reported it) is planned again by
   its field map over the store as it now is; a plan that joins its event to a stored matter runs as its
   first pass would have, in this transaction, its waiting binding row replaced by what this plan stores
   (`_late_bind`). A plan that would wait again or open a matter writes nothing. The records go in their
   time order, a placed one's matter awaited from too; a delivery again finds none waiting.

The turn is deleted at the end; what it wrote stays. An exception rolls back everything, the ingest included.

`execute_record(conn, observation, maps=..., binder=...)` is the same for a record of a sense with a field
map, whose plan code builds with no model call: in the same transaction, the store's candidate search for the
record (`store.candidates`, spec 3.7 Q3), the field map's plan over those candidates (`fieldmap.plan_for`,
which asks the binder before it would open a new matter), `execute` with that plan as code, and the binder's
decision stored with the observation (`store.binder.record_decision`) unless the gate refused it, and a join
through an expectation that asks nothing of the party (`store.binder.record_join`): both before the
corroboration pass, so it treats either association as one on the record's first pass.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception.observation import segment_id
from pisa.perception.store import binder as bindermod
from pisa.perception.store import candidates as candmod
from pisa.perception.store import (
    contradiction,
    copass,
    expectation,
    graph,
    mentions,
    overdue,
    replay,
    waiting,
)
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.graph import Target
from pisa.perception.store.ingest import Gate, IngestResult, ingest
from pisa.perception.store.resolve import BlobLoader, ImageSize
from pisa.perception.tools import fieldmap, run
from pisa.perception.tools import plan as planmod
from pisa.perception.tools import turn as turnmod
from pisa.perception.tools.prompt import Card, data_block

_REFERENCE = re.compile(r"^\$(n[1-9][0-9]*)$")
NONCE = "0" * 16  # the context does not depend on the marker; the call's own marker is the caller's


@dataclass(frozen=True)
class StepOutcome:
    ref: str
    tool: str
    result: run.Result

    @property
    def accepted(self) -> bool:
        return not self.result.is_error


@dataclass(frozen=True)
class Executed:
    ingest: IngestResult
    steps: tuple[StepOutcome, ...] = ()
    made: Mapping[str, UUID] = field(default_factory=dict)  # ref -> the node or edge it made or found

    @property
    def refusals(self) -> list[tuple[str, str]]:
        """(ref, code) of every refused step and dropped field, in order."""
        out = []
        for s in self.steps:
            if s.result.is_error and s.result.code:
                out.append((s.ref, s.result.code))
            out += [(s.ref, r.code) for r in s.result.refusals if r.dropped or r.code == "key_demoted"]
        return out


def _substitute(
    args: Mapping[str, Any], tool: str, made: Mapping[str, tuple[str, UUID]], refused: set[str]
) -> dict[str, Any] | str:
    """The arguments with each `$n` replaced by the id its step made; the refusal's detail otherwise."""
    out = dict(args)
    for f, wants in planmod.ID_FIELDS.get(tool, ()):
        value = out.get(f)
        if not isinstance(value, str) or not value.startswith("$"):
            continue
        m = _REFERENCE.match(value)
        if m is None:
            return "bad_ref"
        ref = m.group(1)
        if ref in refused:
            return "refused_ref"
        if ref not in made or made[ref][0] != wants:
            return "bad_ref"
        out[f] = str(made[ref][1])
    return out


def _regrade(
    conn: psycopg.Connection, turn: turnmod.Turn, touched: Sequence[Target], types: GraphTypes
) -> None:
    """Recompute what the plan touched, after code's key match on every live `part_of` edge into a matter the
    plan linked (a later item that states the matter's key confirms an earlier item's link too)."""
    rule = turn.corroboration
    op = graph.Op("code", agent=turn.agent)
    edges = [t.id for t in touched if t.kind == "edge"]
    matters = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT to_id FROM perception.edge WHERE edge_id = ANY(%s) AND type = 'part_of'",
            (edges,),
        ).fetchall()
    ]
    for matter in matters:
        for (edge_id,) in conn.execute(
            "SELECT edge_id FROM perception.edge WHERE to_id = %s AND type = 'part_of' AND status = 'live' "
            "AND upper_inf(sys) ORDER BY edge_id",
            (matter,),
        ).fetchall():
            run.code_supports(conn, edge_id, matter, rule, types)
    for target in touched:
        graph.regrade(conn, target, op, corroboration=rule)


def _seeds(conn: psycopg.Connection, touched: Sequence[Target]) -> list[UUID]:
    """The nodes a plan touched: its nodes, and both ends of its edges."""
    nodes = [t.id for t in touched if t.kind == "node"]
    edges = [t.id for t in touched if t.kind == "edge"]
    if edges:
        for a, b in conn.execute(
            "SELECT from_id, to_id FROM perception.edge WHERE edge_id = ANY(%s) AND upper_inf(sys)", (edges,)
        ).fetchall():
            nodes += [a, b]
    return list(dict.fromkeys(nodes))


def _run_plan(
    session: run.Session,
    steps: Sequence[Any],
    checked: Sequence[planmod.Step],
    same: Mapping[str, tuple[UUID, str]],
) -> tuple[list[StepOutcome], dict[str, tuple[str, UUID]], list[Target]]:
    """The plan's steps in order through the tools' one path: each step's outcome, what each ref made (its
    kind and id), and the targets touched. `same`: the steps (by ref) the stored node answers
    (`binder.same_identity`)."""
    outcomes: list[StepOutcome] = []
    made: dict[str, tuple[str, UUID]] = {}
    refused: set[str] = set()
    touched: list[Target] = []
    for raw, pure in zip(steps, checked, strict=True):
        if not (isinstance(raw, Mapping) and set(raw) == {"ref", "tool", "arguments"}) or not pure.ref:
            tool = str(raw.get("tool", "")) if isinstance(raw, Mapping) else ""
            outcomes.append(StepOutcome("", tool, run.protocol_error(session, tool, "step_shape")))
            continue
        ref, name = pure.ref, pure.tool
        arguments = (
            _substitute(raw["arguments"], name, made, refused)
            if isinstance(raw["arguments"], Mapping)
            else raw["arguments"]
        )
        if isinstance(arguments, str):
            result = run.protocol_error(session, name, arguments)
        else:
            substituted = (
                _substitute(pure.arguments, name, made, refused) if pure.accepted else pure.arguments
            )
            step = replace(pure, arguments=substituted) if isinstance(substituted, Mapping) else pure
            result = run.call(session, name, arguments, checked=step, same=same.get(ref))
        outcomes.append(StepOutcome(ref, name, result))
        if result.is_error or result.target is None:
            refused.add(ref)
            continue
        kind = planmod.MAKES.get(name)
        if kind is not None:
            made[ref] = (kind, result.target)
        edge = name in ("graph.create_edge", "graph.propose_merge", "graph.retract")
        touched.append(Target("edge" if edge else "node", result.target))
    return outcomes, made, touched


def execute(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    plan: Any,
    *,
    types: GraphTypes,
    gate: Gate,
    blobs: BlobStore,
    owner_zone: str,
    owner_lang: str = "",
    cards: Sequence[Card] = (),
    media: Mapping[str, bytes] | None = None,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
    actor: str = "model",
    keys: run.KeyGuard | None = None,
    field_maps: fieldmap.FieldMaps | None = None,
    association: Callable[[psycopg.Connection, bytes], None] | None = None,
    known: datetime | None = None,
    unread: bool = False,
    binder: bindermod.Weights | None = None,
    late: bool = True,
) -> Executed:
    """Ingest `observation`, run `plan` (a list of steps, or `{"plan": [...]}`) and regrade, in one
    transaction (see the module docstring). `association(conn, observation id)` stores, once the ingest
    passed and before the corroboration pass, how a field map's record joined a matter by association (the
    binder's decision, a join through an expectation that asks nothing of the party), so the pass reads it
    whatever route made the join. `known` is the instant the item reached the store, on the user's time line
    (never a server clock): the expectations this item's writes derived are first known then
    (`overdue.know`, A1's W9 ruling 2). With none, nothing is stamped. `unread` says the model's answer for
    this item was not a plan (`plan` is then empty): the store records it (`replay.mark_unread`) for the
    replay, and an extraction that gives a plan later clears it. With `field_maps`, the records that wait and
    that a matter this item replayed now awaits are placed (`_late_bind`, B6), the binder (`binder`) asked
    as on their first pass; `late=False` (a record so placed) places none itself."""
    with conn.transaction():
        ingested = ingest(conn, observation, gate=gate, blobs=blobs, media=media)
        if ingested.status == "refused":
            return Executed(ingested)
        obs_id = bytes.fromhex(observation["id"].removeprefix("sha256:"))
        if association is not None:
            association(conn, obs_id)
        if actor == "model":  # an extraction call: what it would be told to look for, recorded only
            data = observation["data"]
            expectation.record_priming(
                conn, obs_id, data["sense"], datetime.fromisoformat(data["times"]["captured"])
            )
            replay.mark_unread(conn, obs_id, unread)
        stored = {
            bytes(r[0]): (bool(r[1]), bool(r[2]))
            for r in conn.execute(
                "SELECT id, instruction, outside FROM perception.segment WHERE observation_id = %s", (obs_id,)
            ).fetchall()
        }
        local = {
            s["id"]: bytes.fromhex(segment_id(observation["id"], s["part"], s["selector"]))
            for s in observation["data"]["segments"]
        }
        instruction = frozenset(k for k, v in local.items() if stored.get(v, (False, False))[0])
        held_outside = frozenset(k for k, v in local.items() if stored.get(v, (False, True))[1])
        level = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (obs_id,)).fetchone()
        block = data_block(
            observation, types, cards=cards, owner_zone=owner_zone, nonce=NONCE, instruction=instruction,
            load_blob=load_blob, image_size=image_size, trust=level[0] if level else None,
            outside=held_outside,
        )  # fmt: skip
        shown = [local[k] for k in block.context.segments if local.get(k) in stored]
        outside = any(stored[s][1] for s in shown)
        turn = turnmod.open_turn(conn, "extraction", under_read=obs_id, outside=outside)
        turnmod.show_segments(conn, turn, shown, "shown")
        turnmod.show_refs(conn, turn, "node", [UUID(c.node) for c in cards])
        session = run.Session(
            conn, turn, types, actor, {obs_id: observation}, load_blob, image_size, owner_zone=owner_zone,
            owner_lang=owner_lang,
        )  # fmt: skip
        if keys is not None:
            session.keys = keys
        steps = planmod.steps_of(plan)
        if not isinstance(steps, list):
            steps = [steps]
        checked = planmod.validate(steps, types, block.context).steps
        # a trial first, in a savepoint: when the plan made a node the store already holds under one key of
        # one anchored issuer (D17, `binder.same_identity`), the trial is undone and the plan runs again
        # with that step answered by the stored node. The probe's own writes (party anchors) never stay.
        same: dict[str, tuple[UUID, str]] = {}
        with conn.transaction() as trial:
            outcomes, made, touched = _run_plan(session, steps, checked, {})
            fresh = {
                made[o.ref][1]: o.ref
                for o in outcomes
                if o.tool == "graph.create_node" and o.result.created and o.ref in made
            }
            if fresh:
                with conn.transaction() as probe:
                    found = bindermod.same_identity(conn, list(fresh), types)
                    raise psycopg.Rollback(probe)
                same = {fresh[node]: stored for node, stored in found.items()}
            if same:
                raise psycopg.Rollback(trial)
        if same:
            outcomes, made, touched = _run_plan(session, steps, checked, same)
        records = (
            copass.records_of(field_maps, types.facets_of, types.events)
            if field_maps is not None
            else copass.NO_RECORDS
        )
        copass.after_plan(
            conn,
            [t.id for t in touched if t.kind == "edge"],
            corroboration=turn.corroboration,
            records=records,
            types=types,
        )
        mentions.link(conn, observation, parties=records.parties, load_blob=load_blob, image_size=image_size)
        _regrade(conn, turn, touched, types)
        replayed = replay.matters_touched(
            conn, [t.id for t in touched if t.kind == "edge"], [t.id for t in touched if t.kind == "node"]
        )
        replay.run(conn, replayed, types)
        contradiction.detect(conn, _seeds(conn, touched), types=types)
        if late and field_maps is not None:
            _late_bind(
                conn, replayed, maps=field_maps, binder=binder, types=types, gate=gate, blobs=blobs,
                owner_zone=owner_zone, keys=keys, known=known,
            )  # fmt: skip
        if known is not None:
            overdue.know(conn, known)
        turnmod.end_turn(conn, turn)
        return Executed(ingested, tuple(outcomes), {r: i for r, (_, i) in made.items()})


def _keys_stated(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    maps: fieldmap.FieldMaps,
    types: GraphTypes,
    found: Sequence[fieldmap.Candidate],
) -> dict[str, frozenset[str]]:
    """For a field map with a `party = "key"` join: per candidate matter of that join's kind, the record's key
    values its own mails state (`candidates.keys_stated`: the user's own mail or an anchored party's, with
    the catalog's carriers)."""
    fm = maps.get(observation["data"]["sense"])
    if fm is None:
        return {}
    kinds = {f"matter.{j.kind}" for j in fm.joins if j.party == "key"}
    record = fieldmap.record_of(observation)
    if not kinds or record is None:
        return {}
    matters = [UUID(c.card.node) for c in found if c.card.type in kinds]
    stated = candmod.keys_stated(conn, matters, fieldmap.record_keys(fm, record, types), types)
    return {str(m): v for m, v in stated.items()}


def _titles_stated(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    maps: fieldmap.FieldMaps,
    types: GraphTypes,
    found: Sequence[fieldmap.Candidate],
) -> dict[str, frozenset[str]]:
    """For a field map with a `party = "name"` join: per candidate matter of that join's kind, the record's
    string fields its own mails state most of (`candidates.titles_stated`: the user's own mail or an anchored
    party's)."""
    fm = maps.get(observation["data"]["sense"])
    if fm is None:
        return {}
    kinds = {f"matter.{j.kind}" for j in fm.joins if j.party == "name"}
    record = fieldmap.record_of(observation)
    if not kinds or record is None:
        return {}
    matters = [UUID(c.card.node) for c in found if c.card.type in kinds]
    titled = candmod.titles_stated(conn, matters, fieldmap.record_texts(fm, record), types)
    return {str(m): v for m, v in titled.items()}


def execute_record(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    *,
    maps: fieldmap.FieldMaps,
    binder: bindermod.Weights | None,
    types: GraphTypes,
    gate: Gate,
    blobs: BlobStore,
    owner_zone: str,
    media: Mapping[str, bytes] | None = None,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
    keys: run.KeyGuard | None = None,
    field_maps: fieldmap.FieldMaps | None = None,
    known: datetime | None = None,
    late: bool = True,
) -> tuple[fieldmap.FieldPlan, Executed]:
    """Search the store, build the field map's plan (asking the binder), and execute it as code, in one
    transaction (see the module docstring). `binder=None` opens a new matter wherever no candidate matter
    is found, as before the binder."""
    with conn.transaction():
        query = fieldmap.query_for(observation, maps, types)
        found = fieldmap.from_store(candmod.find(conn, query)) if query is not None else []
        stated = _keys_stated(conn, observation, maps, types, found)
        titled = _titles_stated(conn, observation, maps, types, found)
        fp = fieldmap.plan_for(
            observation,
            maps,
            types,
            found,
            load_blob=load_blob,
            binder=binder,
            stated=stated,
            titled=titled,
        )

        ex = execute(
            conn, observation, list(fp.plan), types=types, gate=gate, blobs=blobs, owner_zone=owner_zone,
            cards=[c.card for c in found], media=media, load_blob=load_blob, image_size=image_size,
            actor=fieldmap.MADE_BY, keys=keys, field_maps=field_maps,
            association=_associate(fp, binder), known=known, binder=binder, late=late,
        )  # fmt: skip
        return fp, ex


def _associate(
    fp: fieldmap.FieldPlan, binder: bindermod.Weights | None
) -> Callable[[psycopg.Connection, bytes], None]:
    """How the record's plan joined a matter by association, stored with the observation: the binder's
    decision, a join through an expectation that asks nothing of the party."""

    def associate(c: psycopg.Connection, obs_id: bytes) -> None:
        if fp.decision is not None and binder is not None:
            bindermod.record_decision(c, obs_id, fp.decision, binder)
        if fp.joined_any is not None:
            bindermod.record_join(c, obs_id, UUID(fp.joined_any[0]), fp.joined_any[1])

    return associate


def _placed(fp: fieldmap.FieldPlan) -> UUID | None:
    """The stored matter a record's plan joins its event to, or None: the plan waits, opens a matter of its
    own, or is not valid."""
    if fp.skipped is not None or not fp.ok or "matter" in fp.creates.values():
        return None
    to = next((s["arguments"]["to"] for s in fp.plan if s["arguments"].get("type") == "part_of"), None)
    return UUID(to) if isinstance(to, str) and not to.startswith("$") else None


def _late_bind(
    conn: psycopg.Connection,
    matters: Sequence[UUID],
    *,
    maps: fieldmap.FieldMaps,
    binder: bindermod.Weights | None,
    types: GraphTypes,
    gate: Gate,
    blobs: BlobStore,
    owner_zone: str,
    keys: run.KeyGuard | None,
    known: datetime | None,
) -> None:
    """B6, late binding: the records that wait (`store.waiting`) and that an awaited expectation of one of
    `matters` now covers are planned again by their field map over the store as it now is. A plan that joins
    the record's event to a stored matter (through the expectation, its chain, or the binder) is executed as
    the record's first pass would have been: its waiting binding row is replaced by what this plan stores
    (`_associate`), and the matter it joined is awaited from too, so a placed shipment can place the delivery
    that waited behind it. A plan that would wait again or open a matter of its own writes nothing (the
    record keeps waiting). The records are tried in their time order, from the first again after each one is
    placed, until a pass places none: the same store gives the same placements."""
    seen = list(dict.fromkeys(matters))
    failed: set[bytes] = set()
    while True:
        for obs_id in waiting.records(conn, seen):
            if obs_id in failed:
                continue
            matter = _place(
                conn, obs_id, maps=maps, binder=binder, types=types, gate=gate, blobs=blobs,
                owner_zone=owner_zone, keys=keys, known=known,
            )  # fmt: skip
            if matter is None:
                failed.add(obs_id)
                continue
            failed.clear()
            if matter not in seen:
                seen.append(matter)
            break
        else:
            return


def _place(
    conn: psycopg.Connection,
    obs_id: bytes,
    *,
    maps: fieldmap.FieldMaps,
    binder: bindermod.Weights | None,
    types: GraphTypes,
    gate: Gate,
    blobs: BlobStore,
    owner_zone: str,
    keys: run.KeyGuard | None,
    known: datetime | None,
) -> UUID | None:
    """One waiting record placed now, or None (nothing written): see `_late_bind`."""
    observation = waiting.observation(conn, obs_id)
    if observation is None:
        return None
    with conn.transaction() as trial:
        query = fieldmap.query_for(observation, maps, types)
        found = fieldmap.from_store(candmod.find(conn, query)) if query is not None else []
        fp = fieldmap.plan_for(
            observation, maps, types, found, binder=binder,
            stated=_keys_stated(conn, observation, maps, types, found),
            titled=_titles_stated(conn, observation, maps, types, found),
        )  # fmt: skip
        matter = _placed(fp)
        if matter is None:
            raise psycopg.Rollback(trial)
        conn.execute("DELETE FROM perception.binding WHERE observation_id = %s", (obs_id,))
        execute(
            conn, observation, list(fp.plan), types=types, gate=gate, blobs=blobs, owner_zone=owner_zone,
            cards=[c.card for c in found], actor=fieldmap.MADE_BY, keys=keys, field_maps=maps,
            association=_associate(fp, binder), known=known, binder=binder, late=False,
        )  # fmt: skip
    return matter


__all__ = ["NONCE", "Executed", "StepOutcome", "execute", "execute_record"]
