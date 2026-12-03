"""Ingest: the one entry point that writes an observation to the store.

`ingest(conn, observation, gate=..., blobs=..., media=...)` writes the observation, its parts, segments and
descriptions, and the bytes of its blob parts (through the blob store), in one transaction, and returns an
`IngestResult`. There is no ungated path: `gate` is required and has no default.

**In order** (the first refusal ends it; a refusal writes no observation row and one `change_log` row,
`op = 'ingest_refused'`, `actor = 'code'`, the codes, and no id derived from the content):

1. **Duplicate.** An observation whose id is stored already is `duplicate`, and nothing at all is written
   (no row, no change_log row). The id hashes the channel, source, subject, revision and part digests
   (`observation_id`), so the same capture delivered twice is one row; the gate is not asked again.
   The one exception: a delivery of the same capture that states an **earlier** `captured` time (a record
   polled twice, the earlier poll arriving late) passes the gate and replaces the stored row's capture
   columns (`_capture_row`: times, actor, trust, privacy, retention, adapter, class), so the earliest
   delivery is the one kept whatever the order; it returns `duplicate` with `capture_earlier`, and is not
   journalled. Parts, segments and descriptions stay as stored: they follow from the parts, which the id
   fixes.
2. **The gate.** `gate(observation)` returns a verdict; `ok = False` refuses with its codes (`gate_refused`
   when it gives none).
3. **The store's own checks** (codes in `CODES`): `supersedes_self`; `blob_mismatch`, bytes given
   for a blob part are not the ones its descriptor names (digest or size), or a stored blob has another size;
   `blob_missing`, a blob part with no bytes given and none stored; `segment_unresolved`, a segment the
   pointer resolver refuses (any refusal other than `part_missing`, see below).
4. **Writes.** The parts the verdict drops are left out with their segments and descriptions. The trust
   level is computed from the proof (spec 2.2 rule 3; the adapter sends none): `account_sent` proves the
   user only from one of the user's confirmed addresses (`store.identity`, the imported identity), else the
   level is `outside`. A segment of an observation below `owner_proven` is outside text whatever the
   adapter marked (rule 2.1: `outside` is false only for new text of an `owner_proven` capture). The
   gate's taints are keyed by the stored segment id and can only add taint: `quoted`, `forwarded` or
   `injected` sets `outside`; `injected` sets `instruction`; `none` leaves the segment as the adapter
   marked it (it does not mean trusted).

**The source's key is not unique.** Another observation may hold the same (source, subject, revision, channel)
with other parts: a source that changed an item without a new revision (an edited draft, a record number used
again). Both are stored, each under its own id, whatever arrives first; the later arrival's result carries
the code `capture_shared` (`RESULT_CODES`), which is not journalled, since which one is later depends on
arrival.

**Revisions and deletes** (spec 2.2). An observation that names `ref.supersedes` is `revised`; a tombstone
(`ref.deleted`) is stored with `deleted = true`, and no earlier row is changed. When the observation it
supersedes is not stored yet, the claim waits in `supersedes_pending`, and `observation.supersedes` is filled
when that one arrives: once both are in, the rows are the same whatever the order of arrival.

**Quotes of the owner** (spec 2.2 rule 4). A `quoted` segment whose content hash equals a `new` segment of an
`owner_proven` observation gets `quote_of` = that segment (the smallest id when several match). It is set from
both sides (the quote arriving after the owner's text, or before it), so arrival order does not change it.

**`content_sha`** of a segment, from the pointer resolver on the whole segment: a span with its own text (a
text part, a page whose text is known, a string field) and no description: sha-256 of its UTF-8; another JSON
field: sha-256 of the value's canonical JSON; a byte range: the blob address (`BlobStore.address`) of the
bytes' sha-256; anything else (a time span, a region, a page with no text, a media segment read through a
description, or `part_missing`: the resolver needs what the store does not hold, such as a percent region's
image size): sha-256 of the canonical JSON of `[part digest, selector]`, the identity of the span rather than
its content, and for a blob part the blob address of that hash.

**Blob addresses.** The observation names a blob by the sha-256 of its bytes (`blob.digest`); the store keeps
only the blob's keyed address (`BlobStore.address`): in `blob.digest`, `part.blob_digest`, a blob part's
`body_sha`, and the keyed `content_sha` above. No stored column holds a blob's plaintext sha-256 or a plain
hash of its bytes (`pisa.perception.store.blobs`). A span's text, a page's text read from a blob included, is
hashed as text, as the perception spec's threat model (3.3) says.

**`change_log`.** An accepted observation writes one row, `op = 'ingest'`, codes `[status, *verdict codes]`,
with no observation id: the journal is never erased, so it keeps no id derived from content. What depends on
arrival order (a claim that waits) is not journalled, so the journal's rows, apart from their sequence and
clock, do not depend on it either. A refused observation writes one row per arrival.

Nothing here logs; results carry codes and ids, never text.
"""

import hashlib
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from pisa.perception.observation import canonical, part_digest, segment_id
from pisa.perception.store.blobs import BlobStore, digest_of
from pisa.perception.store.gate import Verdict
from pisa.perception.store.identity import sent_by_user
from pisa.perception.store.resolve import Refusal, Resolved, resolve

STATUSES = ("inserted", "duplicate", "revised", "refused")
CODES = ("gate_refused", "supersedes_self", "blob_mismatch", "blob_missing", "segment_unresolved")
RESULT_CODES = (
    "capture_earlier",
    "capture_shared",
    "supersedes_pending",
)  # in the result only, never journalled

# spec 2.2 rule 3: the core computes the level from the proof the adapter states. `account_sent` is
# `owner_proven` only from a confirmed address of the user (`_level`). `lookalike` needs the known senders
# (identity, M4); until then `none` is `outside`.
TRUST_LEVEL = {
    "device_signature": "owner_proven",
    "account_sent": "owner_proven",
    "wearer_gate": "owner_likely",
    "source_auth": "known",
    "none": "outside",
}


Gate = Callable[[Mapping[str, Any]], Verdict]


@dataclass(frozen=True)
class IngestResult:
    status: str  # one of STATUSES
    codes: tuple[str, ...] = ()
    observation_id: str = ""  # `sha256:<hex>`; empty when refused


def _raw(digest: str) -> bytes:
    """`sha256:<hex>` -> the 32 bytes."""
    return bytes.fromhex(digest.removeprefix("sha256:"))


def _when(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _valid(interval: Mapping[str, Any]) -> Range[datetime]:
    """`[start, end)`; with no end, or an end equal to the start, the instant `[start, start]`."""
    start = _when(interval["start"])
    end = _when(interval["end"]) if "end" in interval else None
    if end is None or end == start:
        return Range(start, start, "[]")
    return Range(start, end, "[)")


def _content_sha(
    found: Resolved | Refusal, part: Mapping[str, Any], selector: Any, keyed: Callable[[bytes], bytes]
) -> bytes:
    """See the module docstring; `keyed` is the blob store's address of a sha-256."""
    if isinstance(found, Resolved) and found.description is None:
        if found.text is not None and found.kind in ("text", "page", "field"):
            return hashlib.sha256(found.text.encode("utf-8")).digest()
        if found.kind == "field":
            return hashlib.sha256(canonical(found.value).encode("utf-8")).digest()
        if found.kind == "bytes" and found.data is not None:
            return keyed(hashlib.sha256(found.data).digest())
    identity = hashlib.sha256(canonical([part_digest(part), selector]).encode("utf-8")).digest()
    return keyed(identity) if "blob" in part else identity


_KEY_COLUMNS = ("source", "type", "subject", "sense", "channel")


def _level(conn: psycopg.Connection, data: Mapping[str, Any]) -> str:
    """The trust level of spec 2.2 rule 3. `account_sent` says the item is in the user's own sent store;
    it proves the user only when the sender is one of the user's confirmed addresses (`store.identity`),
    and is `outside` otherwise (fail closed: no identity imported, or another sender)."""
    proof = data["trust"]["proof"]
    if proof == "account_sent" and not sent_by_user(conn, data["actor"]):
        return "outside"
    return TRUST_LEVEL[proof]


def _capture_row(obs: Mapping[str, Any], level: str) -> dict[str, Any]:
    """The observation's columns that one delivery of a capture may state otherwise than another (all but
    the id, the source's key and the revision link); `level` is the trust level `_level` computed."""
    data = obs["data"]
    ref, times, actor, trust = data["ref"], data["times"], data["actor"], data["trust"]
    privacy, retention = data["privacy"], data["retention"]
    return {
        "thread_ref": ref.get("thread"),
        "parent_ref": ref.get("parent"),
        "deleted": bool(ref.get("deleted", False)),
        "t_valid": _valid(times["valid"]),
        "t_captured": _when(times["captured"]),
        "clock": Jsonb(times.get("clock", {})),
        "actor_role": actor["role"],
        "actor_ids": Jsonb(actor.get("ids", [])),
        "actor_name": actor.get("name"),
        "proof": trust["proof"],
        "proof_ref": trust.get("proof_ref"),
        "trust": level,
        "privacy": Jsonb(privacy),
        "origin_tags": list(privacy.get("origin_tags", [])),
        "retention_class": retention["class"],
        "retain_until": _when(retention["until"]) if "until" in retention else None,
        "adapter": data["adapter"]["name"],
        "adapter_version": data["adapter"]["version"],
        "account_class": data["account_class"],
    }


def _refuse(conn: psycopg.Connection, codes: tuple[str, ...]) -> IngestResult:
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, op, codes) "
        "VALUES (%s, 'code', 'ingest_refused', %s)",
        (uuid.uuid4(), list(codes)),
    )
    return IngestResult("refused", codes)


def ingest(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    *,
    gate: Gate,
    blobs: BlobStore,
    media: Mapping[str, bytes] | None = None,
) -> IngestResult:
    """Write `observation` (see the module docstring). `media` maps a blob part's digest (`sha256:<hex>`) to
    its bytes, as the adapter's collector fetched them; a blob already stored needs none."""
    media = media or {}
    with conn.transaction():
        return _ingest(conn, observation, gate, blobs, media)


def _ingest(
    conn: psycopg.Connection,
    obs: Mapping[str, Any],
    gate: Gate,
    blobs: BlobStore,
    media: Mapping[str, bytes],
) -> IngestResult:
    obs_id = _raw(obs["id"])
    stored = conn.execute("SELECT t_captured FROM perception.observation WHERE id = %s", (obs_id,)).fetchone()
    if stored is not None and _when(obs["data"]["times"]["captured"]) >= stored[0]:
        return IngestResult("duplicate", (), obs["id"])
    verdict = gate(obs)
    if not verdict.ok:
        return _refuse(conn, tuple(verdict.codes) or ("gate_refused",))
    level = _level(conn, obs["data"])
    if stored is not None:  # the same capture, delivered with an earlier capture time: the earliest wins
        row = _capture_row(obs, level)
        conn.execute(
            sql.SQL("UPDATE perception.observation SET ({}) = ROW({}) WHERE id = {}").format(
                sql.SQL(", ").join(map(sql.Identifier, row)),
                sql.SQL(", ").join(sql.Placeholder() * len(row)),
                sql.Placeholder(),
            ),
            [*row.values(), obs_id],
        )
        return IngestResult("duplicate", ("capture_earlier",), obs["id"])
    data = obs["data"]
    ref = data["ref"]
    held = conn.execute(
        "SELECT 1 FROM perception.observation WHERE source = %s AND subject = %s AND revision = %s "
        "AND channel = %s",
        (obs["source"], obs["subject"], ref["revision"], data["channel"]),
    ).fetchone()
    codes: list[str] = ["capture_shared"] if held else []
    claim = _raw(ref["supersedes"]) if "supersedes" in ref else None
    if claim == obs_id:
        return _refuse(conn, ("supersedes_self",))

    drops = set(verdict.drops)
    parts = [p for p in data["parts"] if p["id"] not in drops]
    kept_parts = {p["id"]: p for p in parts}
    segments = [(i, s) for i, s in enumerate(data["segments"]) if s["part"] in kept_parts]
    kept_segments = {s["id"] for _, s in segments}
    descriptions = [d for d in data.get("descriptions", ()) if d["segment"] in kept_segments]

    # blob bytes: given and right, or already stored with the same size
    to_store: list[tuple[bytes, str]] = []
    for part in parts:
        if "blob" not in part:
            continue
        desc = part["blob"]
        digest = _raw(desc["digest"])
        given = media.get(desc["digest"])
        if given is not None:
            if digest_of(given) != digest or len(given) != desc["size"]:
                return _refuse(conn, ("blob_mismatch",))
            to_store.append((given, desc["mediaType"]))
            continue
        row = conn.execute(
            "SELECT size FROM perception.blob WHERE digest = %s", (blobs.address(digest),)
        ).fetchone()
        if row is None:
            return _refuse(conn, ("blob_missing",))
        if row[0] != desc["size"]:
            return _refuse(conn, ("blob_mismatch",))

    def load_blob(desc: Mapping[str, Any]) -> bytes | None:
        got = media.get(desc["digest"])
        return got if got is not None else blobs.get(conn, blobs.address(_raw(desc["digest"])))

    seg_rows: list[tuple[Any, ...]] = []
    taints = verdict.taints
    for i, seg in segments:
        stored = segment_id(obs["id"], seg["part"], seg["selector"])
        found = resolve(obs, {"segment": seg["id"]}, load_blob=load_blob)
        if isinstance(found, Refusal) and found.code != "part_missing":
            return _refuse(conn, ("segment_unresolved",))
        taint = taints.get(stored, "none")  # keyed by the stored id; "none" adds nothing, trusts nothing
        seg_rows.append(
            (
                bytes.fromhex(stored),
                obs_id,
                seg["part"],
                i,
                seg["kind"],
                Jsonb(seg["selector"]),
                seg["author"],
                seg["origin"],
                bool(seg["outside"]) or taint != "none" or level != "owner_proven",
                taint == "injected",
                _content_sha(found, kept_parts[seg["part"]], seg["selector"], blobs.address),
                seg.get("lang"),
            )
        )

    # -- writes ------------------------------------------------------------------------------------------
    present = claim is not None and bool(
        conn.execute("SELECT 1 FROM perception.observation WHERE id = %s", (claim,)).fetchone()
    )
    row = {**_capture_row(obs, level), "id": obs_id, "supersedes": claim if present else None}
    for key in _KEY_COLUMNS:
        row[key] = obs[key] if key in obs else data[key]
    row["revision"] = ref["revision"]
    names = list(row)
    inserted = conn.execute(
        sql.SQL(
            "INSERT INTO perception.observation ({}) VALUES ({}) ON CONFLICT (id) DO NOTHING RETURNING id"
        ).format(
            sql.SQL(", ").join(map(sql.Identifier, names)), sql.SQL(", ").join(sql.Placeholder() * len(names))
        ),
        [row[n] for n in names],
    ).fetchone()
    if inserted is None:  # a concurrent ingest stored it first
        return IngestResult("duplicate", (), obs["id"])
    for raw, media_type in to_store:
        blobs.put(conn, raw, media_type)
    for part in parts:
        address = blobs.address(_raw(part["blob"]["digest"])) if "blob" in part else None
        if "blob" in part:
            media_type, body = part["blob"]["mediaType"], None
        elif "text" in part:
            media_type, body = part.get("media_type", "text/plain"), part["text"]
        else:
            media_type, body = part.get("media_type", "application/json"), canonical(part["json"])
        conn.execute(
            "INSERT INTO perception.part (observation_id, part_id, role, media_type, fidelity, blob_digest, "
            "body, body_sha, derived_from, parent_part, generator, source_part, name_shown, lang) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                obs_id,
                part["id"],
                part["role"],
                media_type,
                part["fidelity"],
                address,
                body,
                address if address is not None else _raw(part_digest(part)),
                part.get("derived_from"),
                part.get("parent"),
                Jsonb(part["generated_by"]) if "generated_by" in part else None,
                part.get("source_part"),
                part.get("name"),
                part.get("lang"),
            ),
        )
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO perception.segment (id, observation_id, part_id, idx, kind, selector, author, "
            "origin, outside, instruction, content_sha, lang) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            seg_rows,
        )
    stored_of = {s["id"]: segment_id(obs["id"], s["part"], s["selector"]) for _, s in segments}
    for desc in descriptions:
        gen = desc["generated_by"]
        sid = stored_of[desc["segment"]]
        value = {k: desc[k] for k in ("text", "json", "align") if k in desc}
        conn.execute(
            "INSERT INTO perception.description (id, segment_id, kind, fidelity, value, lang, partial, "
            "engine_score, agent, generator, generator_version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                hashlib.sha256(
                    canonical([sid, desc["kind"], gen["name"], gen["version"], gen.get("input", "")]).encode()
                ).digest(),
                bytes.fromhex(sid),
                desc["kind"],
                desc["fidelity"],
                Jsonb(value) if value else None,
                desc.get("lang"),
                bool(desc.get("partial", False)),
                desc.get("score"),
                gen["agent"],
                gen["name"],
                gen["version"],
            ),
        )

    if claim is not None and not present:
        conn.execute(
            "INSERT INTO perception.supersedes_pending (observation_id, supersedes) VALUES (%s, %s)",
            (obs_id, claim),
        )
        codes.append("supersedes_pending")
    # the revisions that arrived before this one now point at it
    conn.execute(
        "UPDATE perception.observation SET supersedes = %s WHERE id IN "
        "(SELECT observation_id FROM perception.supersedes_pending WHERE supersedes = %s)",
        (obs_id, obs_id),
    )
    conn.execute("DELETE FROM perception.supersedes_pending WHERE supersedes = %s", (obs_id,))
    _link_quotes(conn, obs_id)

    status = "revised" if claim is not None else "inserted"
    conn.execute(
        "INSERT INTO perception.change_log (op_id, actor, op, codes) VALUES (%s, 'code', 'ingest', %s)",
        (uuid.uuid4(), [status, *verdict.codes]),
    )
    return IngestResult(status, (*verdict.codes, *codes), obs["id"])


def _link_quotes(conn: psycopg.Connection, obs_id: bytes) -> None:
    """Set `quote_of` from both sides (see the module docstring)."""
    # this observation's quotes, against the owner's new text already stored (and this observation's own)
    conn.execute(
        """
        UPDATE perception.segment q SET quote_of = (
            SELECT s.id FROM perception.segment s JOIN perception.observation o ON o.id = s.observation_id
            WHERE o.trust = 'owner_proven' AND s.origin = 'new' AND s.content_sha = q.content_sha
            ORDER BY s.id LIMIT 1)
        WHERE q.observation_id = %s AND q.origin = 'quoted'
        """,
        (obs_id,),
    )
    # quotes stored earlier, against this observation's new text when it is the owner's
    conn.execute(
        """
        UPDATE perception.segment q SET quote_of = c.id
        FROM (
            SELECT s.content_sha, (array_agg(s.id ORDER BY s.id))[1] AS id
            FROM perception.segment s JOIN perception.observation o ON o.id = s.observation_id
            WHERE o.id = %s AND o.trust = 'owner_proven' AND s.origin = 'new'
            GROUP BY s.content_sha
        ) c
        WHERE q.origin = 'quoted' AND q.content_sha = c.content_sha
          AND (q.quote_of IS NULL OR q.quote_of > c.id)
        """,
        (obs_id,),
    )
