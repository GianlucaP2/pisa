"""The user's answers and corrections (spec 3.5, 4.4's owner tools row, 7's M6 row, T6.3).

**An observation first.** Every answer (yes, no, not now, never) and every correction (unlink, move, split,
merge, forget) is first an `owner_proven` observation of the sense `answer` (`record`: the app's signed tap,
through the adapter and the real ingest gate), then, for what it settles, `owner` supports that rest on it.
That is the only way a grade becomes `confirmed` by the owner (`store.grade`), and every effect has the answer
as its provenance: erasing the answer (`store.erase`, the one eraser) undoes it.

**What an answer does** (`answer`), by the question's kind (`store.questions`), inside one transaction:

- `confirm_step`: a no rejects every step of that transition the replay holds now for the user's word
  (`questions.held`) and the question's own edges still live; a yes confirms those with a clean support of
  their own, and when only outside text states the step, it is the user's own event (made by the owner, an
  owner-confirmed `part_of`, its `by` attribute `your_yes`): a lure or an injected line is never what the
  user's yes moves (`_confirm_step`); the replay then applies the step (V14 is met by the owner, never by
  silence), terminal and money steps included, as the user's statement: the outside edge keeps its grade
  and no owner support, the step's only support is the owner's, its record shows `by` `your_yes`, and
  erasing the answer takes the event and its edge away again (A1's ruling on outside-only claims);
- `confirm_matter` (the one tap): a yes confirms the matter (its node `confirmed`) and its key facts: the
  user's own opening steps (`part_of` edges whose evidence is the user's own new words), the matter's
  `role` edges and the key facets of the entities they bind; a no retires the matter and rejects those
  opening steps;
- `identity`: a yes accepts the proposed merge, a no rejects it (a live one is split);
- `contradiction`: the chosen side's facet gets the owner's yes, the other the owner's no; a no picks
  neither (both get the no);
- `overdue`: a yes says the awaited step happened: code makes the event of the expected kind (`made_by =
  owner`, `by` `your_yes`), joined to the matter by an owner-confirmed `part_of`, so the replay applies it
  and the overdue is withdrawn; a no is an owner-confirmed absence (`absence`, migration 0018): the line is
  armed again with the window and the follow-up its playbook's `after_no` names (`store.expectation`);
- `lookalike`: recorded only (the look-alike's anchor reads the owner's word when that change lands);
- `not now`: the question goes back to the candidates, asked again after the snooze (it keeps its release
  time, so it still counts in that day's budget); `never`: dismissed, and that question kind is silenced
  for that matter.

Then the touched matters are replayed. A question is answered once; an unanswered one never acts.

**Nothing outward.** An answer writes only to the perception store (the answer's observation, owner
supports, the events and edges it makes, an absence, the question row, the replay's cache): it never
produces a send, a payment or any request or proposal for one. A step the user's yes settled is a belief;
any outward action still needs its own signed card on the product line.

**Corrections** (`correct`), the same way: `unlink` (the owner's no on a `part_of` edge), `move` (that no,
and a `part_of` into another matter with the owner's yes), `split` (the no on a `same_as`), `merge` (a
`same_as` proposed and accepted by the owner's yes), `forget` (the owner's no on every live edge of a node,
and the node retired). Erasing data itself is the eraser's (spec 3.3).

**Erasure of an answer** (`store.erase.erase`, spec 3.3 for an answer or a correction observation): its
supports go with it, each target is regraded (an edge's verdict undone: `graph._owner_status`; a node or
an edge the owner made with nothing else under it deleted; a node's status recomputed), the touched
matters replayed, and the questions it answered expire. The world is then what it was before the answer
(the property test).

Nothing here logs; the journal holds ids and codes.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.catalog.loader import Catalog
from pisa.perception.adapters import observe
from pisa.perception.store import graph, questions, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.grade import Corroboration
from pisa.perception.store.graph import Op, Support, Target
from pisa.perception.store.ingest import Gate, ingest
from pisa.perception.store.questions import Config, snooze_window

SENSE = "answer"
_ABSENCE_NS = UUID("5d2c7e1a-8b4f-4c3e-9a61-0f7e2b3c4d5a")
CORRECTIONS = ("unlink", "move", "split", "merge", "forget")


class AnswerError(ValueError):
    """A refused answer: the message is a code."""


@dataclass(frozen=True)
class Applied:
    observation: bytes
    question: UUID | None
    codes: tuple[str, ...]
    edges: tuple[UUID, ...] = ()  # the edges the owner's word was written on
    nodes: tuple[UUID, ...] = ()
    matters: tuple[UUID, ...] = ()  # the matters replayed
    changed: tuple[UUID, ...] = field(default=())  # of them, those whose replay changed
    absences: tuple[UUID, ...] = ()  # the owner-confirmed absences written (an overdue's no)


def record(
    conn: psycopg.Connection,
    raw: Mapping[str, Any],
    *,
    catalog: Catalog,
    gate: Gate,
    blobs: BlobStore,
    context: Mapping[str, Any] | None = None,
) -> bytes:
    """The answer's observation, through the adapter and the real ingest (refused: `AnswerError`)."""
    obs = observe(SENSE, dict(raw), context or {}, catalog)
    result = ingest(conn, obs, gate=gate, blobs=blobs)
    if result.status == "refused":
        raise AnswerError(result.codes[0] if result.codes else "refused")
    oid = bytes.fromhex(obs["id"].removeprefix("sha256:"))
    row = conn.execute("SELECT trust FROM perception.observation WHERE id = %s", (oid,)).fetchone()
    if row is None or row[0] != "owner_proven":
        raise AnswerError("owner_not_proven")
    return oid


def _owner(observation: bytes, verdict: str) -> Support:
    return Support("owner", "owner", observation, verdict=verdict)


def _verdict(
    conn: psycopg.Connection, op: Op, edges: Iterable[UUID], obs: bytes, verdict: str, rule: Corroboration
) -> list[UUID]:
    done = []
    for e in edges:
        w = graph.owner_verdict(conn, op, e, _owner(obs, verdict), corroboration=rule)
        if w.accepted:
            done.append(e)
    return done


def _ids(about: Sequence[Mapping[str, Any]], kind: str) -> list[UUID]:
    return [UUID(a["id"]) for a in about if a["kind"] == kind]


def _held_edges(conn: psycopg.Connection, matter: UUID, to_state: str, types: GraphTypes) -> list[UUID]:
    return [h[3] for h in questions.held(conn, matter, to_state, types)]


def _confirm_step(
    conn: psycopg.Connection, op: Op, matter: UUID, targets: Sequence[UUID], obs: bytes, rule: Corroboration
) -> tuple[list[UUID], list[UUID]]:
    """The user's yes to a held transition: the owner's yes on each held edge that has a clean support (its
    evidence stands on its own: a connected source's record, the user's words, a key on text that is not
    outside text; `replay.outside_only`). A step only outside text states is never confirmed through that
    text (A1's M5 must-hold: a lure or an injected line moves nothing, whatever is said about it): when no
    such edge is left, the user's yes is its own event of the step's kind, made by the owner and joined by an
    owner-confirmed `part_of`, so the state moves on the user's word alone. An edge resting on a key join
    (`questions.key_join`: a courier record a sale's own mail named by its tracking number) is treated so
    too: the answer never raises that association above hypothesis (A1's W8-2 ruling 4). (edges, nodes)
    written."""
    events = {e.edge_id: e for e in replay.load(conn, matter)}
    clean = [
        t for t in targets
        if t in events and not replay.outside_only(events[t]) and questions.key_join(conn, matter, t) is None
    ]  # fmt: skip
    edges = _verdict(conn, op, clean, obs, "yes", rule)
    if edges or not targets:
        return edges, []
    first = next((events[t] for t in targets if t in events), None)
    if first is None:
        return [], []
    made = graph.create_node(
        conn, op, type=f"event.{first.kind}", cls="event", supports=[_owner(obs, "yes")],
        attrs={"status": "done", "relation": "advances", "by": replay.BY_YOUR_YES},
    )  # fmt: skip
    if not made.accepted or made.target_id is None:
        return [], []
    w = graph.create_edge(
        conn, op, from_id=made.target_id, to_id=matter, type="part_of", supports=[_owner(obs, "yes")],
        corroboration=rule,
    )  # fmt: skip
    return ([w.target_id] if w.accepted and w.target_id is not None else []), [made.target_id]


def _openers(conn: psycopg.Connection, matter: UUID) -> list[UUID]:
    """The matter's `part_of` edges whose evidence is the user's own new words."""
    return [
        r[0]
        for r in conn.execute(
            """
            SELECT DISTINCT e.edge_id FROM perception.edge e
            JOIN perception.support s
                ON s.target_kind = 'edge' AND s.target_id = e.edge_id AND s.kind = 'evidence'
            JOIN perception.observation o ON o.id = s.observation_id AND o.trust = 'owner_proven'
            JOIN perception.segment g ON g.id = s.segment_id AND g.author = 'owner' AND g.origin = 'new'
            WHERE e.to_id = %s AND e.type = 'part_of' AND upper_inf(e.sys) AND e.status = 'live'
            ORDER BY e.edge_id
            """,
            (matter,),
        ).fetchall()
    ]


def _key_facts(conn: psycopg.Connection, matter: UUID) -> tuple[list[UUID], list[UUID]]:
    """The matter's live `role` edges and the live key facets of the entities they bind."""
    roles = conn.execute(
        "SELECT edge_id, to_id FROM perception.edge WHERE from_id = %s AND type = 'role' AND upper_inf(sys) "
        "AND status = 'live' ORDER BY edge_id",
        (matter,),
    ).fetchall()
    facets = conn.execute(
        "SELECT id FROM perception.facet WHERE node_id = ANY(%s) AND strength IN ('key', 'soft') "
        "AND upper_inf(sys) ORDER BY id",
        ([r[1] for r in roles],),
    ).fetchall()
    return [r[0] for r in roles], [r[0] for r in facets]


def _support_node_or_facet(
    conn: psycopg.Connection, op: Op, target: Target, obs: bytes, verdict: str
) -> None:
    graph.add_support(conn, op, target, _owner(obs, verdict), corroboration="strict")
    if target.kind == "node":
        graph.settle_node(conn, op, target.id)


def _replay(
    conn: psycopg.Connection, types: GraphTypes, edges: Sequence[UUID], nodes: Sequence[UUID]
) -> tuple[list[UUID], list[UUID]]:
    matters = replay.matters_touched(conn, edges, nodes)
    written = replay.run(conn, matters, types)
    return matters, [w.matter_id for w in written if w.changed]


def _question(conn: psycopg.Connection, qid: UUID) -> tuple[str, str, list[Mapping[str, Any]], Any]:
    row = conn.execute(
        "SELECT kind, state, about, options FROM perception.question WHERE id = %s FOR UPDATE", (qid,)
    ).fetchone()
    if row is None:
        raise AnswerError("question_unknown")
    return row[0], row[1], list(row[2]), row[3]


def answer(
    conn: psycopg.Connection,
    question: UUID,
    reply: str,
    observation: bytes,
    *,
    types: GraphTypes,
    rule: Corroboration,
    now: datetime,
    config: Config,
    choice: str | None = None,
) -> Applied:
    """Apply the user's answer to a released question (see the module docstring)."""
    if reply not in ("yes", "no", "not_now", "never"):
        raise AnswerError("reply_unknown")
    with conn.transaction():
        kind, state, about, options = _question(conn, question)
        if state not in ("released", "candidate"):
            raise AnswerError("question_closed")
        op = Op("owner", tool="perception.answer")
        if reply == "not_now":
            conn.execute(
                "UPDATE perception.question SET state = 'candidate', ask_window = %s, "
                "answer_observation = %s, expires_at = NULL WHERE id = %s",
                (snooze_window(now, config), observation, question),
            )
            return Applied(observation, question, ("not_now",))
        if reply == "never":
            conn.execute(
                "UPDATE perception.question SET state = 'dismissed', reply = 'never', answered_at = %s, "
                "answer_observation = %s WHERE id = %s",
                (now, observation, question),
            )
            return Applied(observation, question, ("never",))
        verdict = reply
        edges: list[UUID] = []
        nodes: list[UUID] = []
        codes: list[str] = [kind, reply]
        absences: list[UUID] = []
        matters_about = _ids(about, "matter")
        if kind == "confirm_step":
            to_state = next(o["to"] for o in options if isinstance(o, Mapping) and o.get("code") == "confirm")
            matter = matters_about[0]
            targets = list(dict.fromkeys([*_held_edges(conn, matter, to_state, types), *_ids(about, "edge")]))
            if verdict == "no":
                edges = _verdict(conn, op, targets, observation, "no", rule)
            else:
                edges, made = _confirm_step(conn, op, matter, targets, observation, rule)
                nodes += made
        elif kind == "confirm_matter":
            m = matters_about[0]
            _support_node_or_facet(conn, op, Target("node", m), observation, verdict)
            nodes.append(m)
            edges = _verdict(conn, op, _openers(conn, m), observation, verdict, rule)
            if verdict == "yes":
                roles, facets = _key_facts(conn, m)
                edges += _verdict(conn, op, roles, observation, "yes", rule)
                for f in facets:
                    _support_node_or_facet(conn, op, Target("facet", f), observation, "yes")
        elif kind == "identity":
            edges = _verdict(conn, op, _ids(about, "edge"), observation, verdict, rule)
        elif kind == "contradiction":
            sid = _ids(about, "surprise")[0]
            row = conn.execute(
                "SELECT facet_a, facet_b FROM perception.surprise WHERE id = %s", (sid,)
            ).fetchone()
            if row is None:
                raise AnswerError("surprise_unknown")
            if verdict == "yes" and choice not in ("a", "b"):
                raise AnswerError("choice_missing")
            for side, facet in zip(("a", "b"), row, strict=True):
                said = "yes" if verdict == "yes" and choice == side else "no"
                _support_node_or_facet(conn, op, Target("facet", facet), observation, said)
        elif kind == "overdue" and verdict == "yes":
            sid = _ids(about, "surprise")[0]
            row = conn.execute(
                "SELECT matter_id, slot FROM perception.surprise WHERE id = %s", (sid,)
            ).fetchone()
            if row is None:
                raise AnswerError("surprise_unknown")
            made = graph.create_node(
                conn, op, type=f"event.{row[1].split('|')[0]}", cls="event",
                supports=[_owner(observation, "yes")],
                attrs={"status": "done", "relation": "advances", "by": replay.BY_YOUR_YES},
            )  # fmt: skip
            if made.accepted and made.target_id is not None:
                nodes.append(made.target_id)
                w = graph.create_edge(
                    conn, op, from_id=made.target_id, to_id=row[0], type="part_of",
                    supports=[_owner(observation, "yes")], corroboration=rule,
                )  # fmt: skip
                if w.accepted and w.target_id is not None:
                    edges.append(w.target_id)
        elif kind == "overdue":  # the user's no: an owner-confirmed absence, the line armed again
            sid = _ids(about, "surprise")[0]
            row = conn.execute(
                "SELECT x.id, x.matter_id, x.rule_ref, x.opened_by FROM perception.surprise s "
                "JOIN perception.expectation x ON x.id = s.expectation_id WHERE s.id = %s",
                (sid,),
            ).fetchone()
            if row is not None:
                aid = uuid5(_ABSENCE_NS, f"{observation.hex()}/{sid}")
                conn.execute(
                    "INSERT INTO perception.absence (id, matter_id, expectation_id, rule_ref, opened_by, "
                    "observation_id, said_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (id) DO NOTHING",
                    (aid, row[1], row[0], row[2], row[3], observation, now),
                )
                replay.expect_again(conn, row[1], types)
                absences.append(aid)
                codes.append("absence")
        else:
            codes.append("recorded")  # a look-alike: the answer is kept, nothing acts yet
        conn.execute(
            "UPDATE perception.question SET state = 'answered', reply = %s, choice = %s, answered_at = %s, "
            "answer_observation = %s WHERE id = %s",
            (reply, choice, now, observation, question),
        )
        matters, changed = _replay(conn, types, edges, [*nodes, *matters_about])
        return Applied(
            observation, question, tuple(codes), tuple(edges), tuple(nodes), tuple(matters), tuple(changed),
            tuple(absences),
        )  # fmt: skip


def correct(
    conn: psycopg.Connection,
    correction: str,
    observation: bytes,
    *,
    types: GraphTypes,
    rule: Corroboration,
    edge: UUID | None = None,
    matter: UUID | None = None,
    node: UUID | None = None,
    a: UUID | None = None,
    b: UUID | None = None,
) -> Applied:
    """Apply one correction (see the module docstring); its observation is the user's signed tap."""
    if correction not in CORRECTIONS:
        raise AnswerError("correction_unknown")
    with conn.transaction():
        op = Op("owner", tool="perception.correct")
        edges: list[UUID] = []
        nodes: list[UUID] = []
        if correction in ("unlink", "split", "move"):
            if edge is None:
                raise AnswerError("edge_missing")
            edges = _verdict(conn, op, [edge], observation, "no", rule)
            if correction == "move":
                row = conn.execute(
                    "SELECT from_id FROM perception.edge WHERE edge_id = %s AND type = 'part_of' LIMIT 1",
                    (edge,),
                ).fetchone()
                if row is None or matter is None:
                    raise AnswerError("move_invalid")
                w = graph.create_edge(
                    conn, op, from_id=row[0], to_id=matter, type="part_of",
                    supports=[_owner(observation, "yes")], corroboration=rule,
                )  # fmt: skip
                if w.accepted and w.target_id is not None:
                    edges.append(w.target_id)
        elif correction == "merge":
            if a is None or b is None:
                raise AnswerError("merge_invalid")
            w = graph.propose_same_as(
                conn, op, a, b, supports=[_owner(observation, "yes")], corroboration=rule
            )
            if not w.accepted or w.target_id is None:
                raise AnswerError(w.codes[0] if w.codes else "refused")
            edges = _verdict(conn, op, [w.target_id], observation, "yes", rule)
        else:  # forget
            if node is None:
                raise AnswerError("node_missing")
            live = conn.execute(
                "SELECT edge_id FROM perception.edge WHERE (from_id = %s OR to_id = %s) AND upper_inf(sys) "
                "AND status IN ('live', 'proposed') ORDER BY edge_id",
                (node, node),
            ).fetchall()
            edges = _verdict(conn, op, [r[0] for r in live], observation, "no", rule)
            _support_node_or_facet(conn, op, Target("node", node), observation, "no")
            nodes.append(node)
        targets = [x for x in (matter, node) if x is not None]
        matters, changed = _replay(conn, types, edges, [*nodes, *targets])
        return Applied(
            observation, None, (correction,), tuple(edges), tuple(nodes), tuple(matters), tuple(changed)
        )


__all__ = ["CORRECTIONS", "SENSE", "AnswerError", "Applied", "answer", "correct", "record"]
