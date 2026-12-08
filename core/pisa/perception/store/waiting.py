"""Records that wait (B6, late binding): a structured record a field map placed nowhere while the binder saw a
matter that could take it (`tools.fieldmap`, `unplaced = "wait"`, `skipped = "waits"`) is stored with its
entities and its binding row (`perception.binding`: no matter) and makes no event. When a matter later awaits
the record's sense at the record's time (an awaited expectation, `open` or `missed`, whose window holds the
record's capture), the record's own field map may place it now (`tools.executor`): a late order mail, or an
order step taken once the shop confirms what the user's word only reported.

`records(conn, matters)` lists the waiting records such an awaited expectation of one of `matters` covers, in
the records' time order (capture, then id: never a random id). `observation(conn, id)` is the record as the
store holds it, in the shape the field map and the executor read: its parts' bodies and its segments, with its
stored id and capture time, so the executor's ingest takes it as the delivery it already holds (`duplicate`)
and writes nothing of it again. A record whose body expired, or that holds a blob part, is not rebuilt.

Nothing here writes or logs; it reads ids, codes, times and the record's stored fields.
"""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import psycopg

# a binding row with no matter, whose observation's evidence holds no event and no matter (it opened nothing),
# of a sense an awaited expectation of the given matters names, captured inside that expectation's window
_WAITING = """
SELECT o.id FROM perception.binding x
JOIN perception.observation o ON o.id = x.observation_id
WHERE x.matter_id IS NULL AND o.purged_at IS NULL AND NOT o.deleted
  AND NOT EXISTS (
    SELECT 1 FROM perception.support s JOIN perception.node n ON n.id = s.target_id
    WHERE s.target_kind = 'node' AND s.observation_id = o.id AND n.class IN ('event', 'matter'))
  AND EXISTS (
    SELECT 1 FROM perception.expectation e
    WHERE e.matter_id = ANY(%s) AND e.state IN ('open', 'missed') AND o.sense = ANY(e.senses)
      AND e.time_window @> o.t_captured)
ORDER BY o.t_captured, o.id
"""
_OBSERVATION = """
SELECT source, type, sense, subject, revision, thread_ref, parent_ref, t_valid, t_captured, clock, actor_role,
       actor_ids, actor_name, proof, proof_ref, privacy, retention_class, adapter, adapter_version, channel,
       account_class
FROM perception.observation WHERE id = %s
"""
_PARTS = """
SELECT part_id, role, media_type, fidelity, blob_digest, body FROM perception.part
WHERE observation_id = %s ORDER BY part_id
"""
_SEGMENTS = """
SELECT part_id, idx, kind, selector, author, origin, outside, lang FROM perception.segment
WHERE observation_id = %s ORDER BY idx
"""


def records(conn: psycopg.Connection, matters: Sequence[UUID]) -> list[bytes]:
    """The waiting records an awaited expectation of `matters` covers, in time order (see the docstring)."""
    if not matters:
        return []
    return [bytes(r[0]) for r in conn.execute(_WAITING, (list(matters),)).fetchall()]


def _instant(value: Any) -> str:
    return value.isoformat().replace("+00:00", "Z")


def observation(conn: psycopg.Connection, observation_id: bytes) -> dict[str, Any] | None:
    """The stored record, rebuilt for its field map and the executor; None when it cannot be (see above)."""
    row = conn.execute(_OBSERVATION, (observation_id,)).fetchone()
    if row is None:
        return None
    (source, type_, sense, subject, revision, thread, parent, valid, captured, clock, actor_role, actor_ids,
     actor_name, proof, proof_ref, privacy, retention, adapter, adapter_version, channel,
     account_class) = row  # fmt: skip
    parts = []
    for part_id, role, media_type, fidelity, blob, body in conn.execute(_PARTS, (observation_id,)).fetchall():
        if blob is not None or body is None:
            return None
        part: dict[str, Any] = {"id": part_id, "role": role, "fidelity": fidelity, "media_type": media_type}
        if media_type.endswith("json"):
            part["json"] = json.loads(body)
        else:
            part["text"] = body
        parts.append(part)
    segments = []
    for part_id, idx, kind, selector, author, origin, outside, lang in conn.execute(
        _SEGMENTS, (observation_id,)
    ).fetchall():
        seg: dict[str, Any] = {
            "id": f"s{idx + 1}", "part": part_id, "kind": kind, "selector": selector, "author": author,
            "origin": origin, "outside": outside,
        }  # fmt: skip
        if lang is not None:
            seg["lang"] = lang
        segments.append(seg)
    ref: dict[str, Any] = {"revision": revision}
    if thread is not None:
        ref["thread"] = thread
    if parent is not None:
        ref["parent"] = parent
    times: dict[str, Any] = {"valid": {"start": _instant(valid.lower)}, "captured": _instant(captured)}
    if valid.upper is not None and valid.upper != valid.lower:
        times["valid"]["end"] = _instant(valid.upper)
    times["clock"] = clock
    actor: dict[str, Any] = {"role": actor_role, "ids": actor_ids}
    if actor_name is not None:
        actor["name"] = actor_name
    trust: dict[str, Any] = {"proof": proof}
    if proof_ref is not None:
        trust["proof_ref"] = proof_ref
    return {
        "id": "sha256:" + bytes(observation_id).hex(),
        "source": source,
        "type": type_,
        "subject": subject,
        "data": {
            "sense": sense, "channel": channel, "account_class": account_class, "ref": ref, "times": times,
            "actor": actor, "trust": trust, "parts": parts, "segments": segments, "privacy": privacy,
            "retention": {"class": retention}, "adapter": {"name": adapter, "version": adapter_version},
        },
    }  # fmt: skip


__all__ = ["observation", "records"]
