"""The key-claim surprise (A1's M5 ruling 9): a key match whose claim the matter's state contradicts.

A key match shows that an item names the matter, never that its claim is true (A1's M4 ruling 4: a real key
with a false claim, the lure pair). So a code `key_match` support may grade a `part_of` edge, but when the
replay holds the step the edge's event claims, the store says so with a `surprise` of kind `key_claim`
(migration 0019), and the state stays where it was.

`claims(records, kinds, keyed)` is pure: the replay's held records whose edge is one of `keyed` (it holds a
code `key_match` that counts for its grade: `replay.keyed`) and whose reason says the matter's state does not
take the claim:
- `unexpected`: no rule of the playbook takes the event's kind from the state;
- `outside_only`: the step would close the matter or move money, and no support of the edge is clean (the
  key match lies on outside text: anyone could send it);
- `hypothesis`: the edge's grade without the key matches on outside text cannot advance the matter.

A step held for any other reason claims nothing the state contradicts: a restatement, the same step again,
an opening, a context event, or a step that awaits the user's confirmation (a question, not a surprise).

**Unanchored keys** (A1's W9 ruling (b), W8-4's principle: keys count only from anchored senders or the
user): an edge whose code key fact (`soft_key`: its `structure` or `key_match`) has an end whose author is not
anchored for the matter (`party.key_anchored`: outside text from an unanchored or look-alike sender) is a key
claim whatever the state does with its step, applied or held (reason `unanchored`, or its contradicted held
reason): a key match on such mail is never a key confirmation (`store.copass` holds the fact, so it counts
for no grade), even when it agrees with the state.

**Collisions** (A1's rule): in a matter whose members carry conflicting values for one slot (two events of
one kind no playbook rule repeats, stating times that do not meet: two matters that share a key), and for an
edge whose step the state contradicts, a key fact never lifts the edge (`replay.collision`; the corroboration
pass keeps the key route's `structure` and `key_match` supports but holds them, `support.state = 'held'`, so
they count for no grade while it holds and the edge stays `corroborated` at most). Every such edge a key
route reaches is a key claim (reason `collision`, or its held reason).

`rebuild(conn, matter_id, found)` writes them inside the caller's transaction, from every replay that writes
(`replay.write`): one row per edge (`idem`), scope `matter`, the matter (`node_a`, `matter_id`), the event
(`node_b`), the edge's first key match (`support_a`) and its observation (`observation_a`), the claimed event
kind (`slot`). A row whose step is no longer held is `cleared`; it opens again if the step is held again.

A surprise never changes a grade, a state or a candidate route. Each raised or cleared row writes one
`change_log` row (op `surprise`, codes only). Nothing here logs.
"""

import hashlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import psycopg

if TYPE_CHECKING:
    from pisa.perception.store.replay import Record

KIND = "key_claim"
SCOPE = "matter"
OP = "surprise"
AGENT = "keyclaim.rebuild"
# the held reasons that mean the matter's state does not take the step the event claims
CONTRADICTED = ("unexpected", "outside_only", "hypothesis")
COLLISION = "collision"  # the matter's members state conflicting values for one slot (A1's collision rule)
UNANCHORED = "unanchored"  # an end of the edge's key fact is not an anchored author's (A1's W9 ruling (b))


@dataclass(frozen=True)
class Claim:
    """A held step whose edge a key match grades: the event, its edge and the kind it claims."""

    event_id: UUID
    edge_id: UUID
    kind: str
    reason: str


def claims(
    records: Iterable["Record"],
    kinds: Mapping[UUID, str],
    keyed: Collection[UUID],
    collided: Collection[UUID] = (),
    unanchored: Collection[UUID] = (),
) -> list[Claim]:
    """The key claims among the replay's records (see the module docstring), in record order. `kinds` maps
    each event to its kind; `collided` holds the edges of a matter whose key matches may not confirm
    (`replay.collision`): each of them a key route reaches (`keyed`, or a code key fact the pass held back
    from confirming, which `rebuild` finds) is a claim too, `collision` when the replay applied or held it
    for another reason; `unanchored` the edges whose key fact has an end no anchored author wrote
    (`replay.EventIn.key_unanchored`): each is a claim, `unanchored` when the replay applied or held it for
    another reason. Pure."""
    out = []
    for r in records:
        if r.event_id not in kinds:
            continue
        held = not r.applied and r.reasons[0] in CONTRADICTED
        if r.edge_id in collided:
            out.append(Claim(r.event_id, r.edge_id, kinds[r.event_id], r.reasons[0] if held else COLLISION))
        elif r.edge_id in unanchored:
            out.append(Claim(r.event_id, r.edge_id, kinds[r.event_id], r.reasons[0] if held else UNANCHORED))
        elif not r.applied and r.reasons[0] in CONTRADICTED and r.edge_id in keyed:
            out.append(Claim(r.event_id, r.edge_id, kinds[r.event_id], r.reasons[0]))
    return out


def idem(edge: UUID) -> bytes:
    return hashlib.sha256(f"{KIND}/{edge}".encode()).digest()


def _scope_key(matter: UUID) -> bytes:
    return hashlib.sha256(f"{SCOPE}/{matter}".encode()).digest()


def _journal(conn: psycopg.Connection, op_id: UUID, surprise: UUID, codes: Sequence[str]) -> None:
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, agent, op, target_kind, target_id, codes) "
        "VALUES (%s, 'code', %s, %s, 'surprise', %s, %s)",
        (op_id, AGENT, OP, surprise, list(codes)),
    )


# the edge's key fact, with its observation: its first code key match (held back or not), else the key
# route's structure fact (`soft_key`); first by capture, then by the observation's and segment's digests
_KEY_MATCH = """
SELECT s.id, s.observation_id FROM perception.support s
JOIN perception.observation o ON o.id = s.observation_id
LEFT JOIN perception.segment g ON g.id = s.segment_id
LEFT JOIN perception.part p ON p.observation_id = g.observation_id AND p.part_id = g.part_id
WHERE s.target_kind = 'edge' AND s.target_id = %s AND s.added_by = 'code'
  AND ((s.kind = 'key_match' AND NOT s.as_read AND coalesce(p.fidelity, '') <> 'reading')
       OR (s.kind = 'structure' AND s.route = 'soft_key' AND s.state IN ('resolved', 'held')))
ORDER BY s.kind = 'structure', o.t_captured, s.observation_id, s.segment_id NULLS FIRST LIMIT 1
"""
_RAISE = """
INSERT INTO perception.surprise (id, kind, scope, scope_key, matter_id, slot, node_a, node_b, support_a,
    observation_a, idem, op_id)
VALUES (%s, 'key_claim', 'matter', %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (idem) DO UPDATE SET state = 'open', cleared_at = NULL, slot = EXCLUDED.slot,
    support_a = EXCLUDED.support_a, observation_a = EXCLUDED.observation_a, detected_at = clock_timestamp()
WHERE perception.surprise.state <> 'open'
RETURNING id
"""


def rebuild(conn: psycopg.Connection, matter_id: UUID, found: Sequence[Claim]) -> list[UUID]:
    """Raise the matter's key claims and clear those no longer found; the ids raised or opened again."""
    op_id = uuid4()
    raised: list[UUID] = []
    wanted: list[bytes] = []
    for c in found:
        km = conn.execute(_KEY_MATCH, (c.edge_id,)).fetchone()
        if km is None:  # a collided edge no key route reaches: no key claim
            continue
        wanted.append(idem(c.edge_id))
        row = conn.execute(
            _RAISE,
            (uuid4(), _scope_key(matter_id), matter_id, c.kind, matter_id, c.event_id, km[0], km[1],
             idem(c.edge_id), op_id),
        ).fetchone()  # fmt: skip
        if row is not None:
            raised.append(row[0])
            _journal(conn, op_id, row[0], [KIND, c.kind, c.reason])
    gone = conn.execute(
        "UPDATE perception.surprise SET state = 'cleared', cleared_at = clock_timestamp() "
        "WHERE kind = 'key_claim' AND matter_id = %s AND state = 'open' AND NOT (idem = ANY(%s)) "
        "RETURNING id, slot",
        (matter_id, wanted),
    ).fetchall()
    for sid, slot in sorted(gone, key=lambda r: str(r[0])):
        _journal(conn, op_id, sid, [KIND, slot, "cleared"])
    return raised


def surprises(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """Every key-claim surprise, for readers (the export, the question manager), in a fixed order."""
    keys = ("id", "matter", "event", "support", "observation", "slot", "state", "detected_at", "cleared_at")
    rows = conn.execute(
        "SELECT id, matter_id, node_b, support_a, observation_a, slot, state, detected_at, cleared_at "
        "FROM perception.surprise WHERE kind = 'key_claim' ORDER BY detected_at, id"
    ).fetchall()
    return [dict(zip(keys, r, strict=True)) for r in rows]


__all__ = ["COLLISION", "CONTRADICTED", "KIND", "UNANCHORED", "Claim", "claims", "rebuild", "surprises"]
