"""The user's answer to a question, and taking it back (design 5.3).

**One transaction.** The caller's lock (the loop's `PERCEPTION` advisory lock, waited for at most 5 seconds:
`Busy`, which the route answers `503 try_again`, never a request held for minutes) -> the answer's observation
through the adapter and the real gate (`store.answers.record`, `trust.proof_ref` = the signed op) -> the
answer's effect (`store.answers.answer`) -> `after` (the loop's `after_answer`: refresh and know, never a
release). A failure anywhere leaves nothing.

**Idempotent.** `answer_id` is the answer observation's subject, so the same POST again finds the observation
stored and answers the first result with 200; it is never applied twice. Another `answer_id` on a question
already answered is 409 `question_decided`; an expired one is 410 `question_expired`.

**Undo** (24 hours, as Forse): the answer's observation is erased by the one eraser (`store.erase`); the
question is `released` again until its `expires_at`. After 24 hours, or with no answer to take back, 409
`undo_expired`.

**An `applied` card** (contract 2.10: a step the owner's key promotion applied with no question) has one
reply, its undo: the card is decided (`answered`, reply `undo`, with the signed undo's op id) and the matter
is replayed, so the step is held as if the promotion had not applied it, and stays held (`replay.undone`).
The same undo again (the same op id) answers the first result; another is 409 `question_decided`; after the
card expired, 409 `undo_expired`. An answer to it is 400 `validation_failed`.

Nothing here logs; results carry ids, codes and times.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.catalog.loader import Catalog
from pisa.domain.errors import PisaError
from pisa.perception.store import answers, questions, replay
from pisa.perception.store import erase as eraser
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.grade import Corroboration
from pisa.perception.store.ingest import Gate
from pisa.perception.store.questions import Config, Labels

LOCK_WAIT_MS = 5_000  # the lock's wait: after it, `Busy`
UNDO_FOR = timedelta(hours=24)
STATES = {"yes": "answered", "no": "answered", "not_now": "snoozed", "never": "dismissed"}


class Busy(Exception):
    """The loop's lock was not free within `LOCK_WAIT_MS`: nothing was done."""


@dataclass(frozen=True)
class Kit:
    """What an answer needs of the store: the catalog (the answer sense), the real gate, the blobs, the
    graph's types, the corroboration rule, the question manager's config and the labels."""

    catalog: Catalog
    gate: Gate
    blobs: BlobStore
    types: GraphTypes
    rule: Corroboration
    config: Config
    labels: Labels

    def error(self, code: str) -> PisaError:
        """One of design 5.6's errors, in English (`message · action`, `catalog/labels.toml`)."""
        message, _, action = self.labels.text(code, "en").partition(" · ")
        return PisaError(code, message, action)  # type: ignore[arg-type]


def take(conn: psycopg.Connection, lock: int) -> None:
    """The transaction-level advisory lock, waited for at most `LOCK_WAIT_MS` (`Busy` after it). Call it
    first in a transaction: the wait is that transaction's own."""
    conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{LOCK_WAIT_MS}ms",))
    try:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))
    except psycopg.errors.LockNotAvailable:
        raise Busy from None
    conn.execute(
        "SELECT set_config('lock_timeout', '0', true)"
    )  # the rest of the transaction waits as before


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _done(question: UUID, reply: str, said: datetime) -> dict[str, Any]:
    return {
        "question": str(question),
        "state": STATES[reply],
        "undo_until": _instant(said + UNDO_FOR),
    }


def answer(
    conn: psycopg.Connection,
    kit: Kit,
    *,
    question: UUID,
    reply: str,
    choice: str | None,
    answer_id: str,
    device: str,
    op_id: str,
    now: datetime,
    lock: int,
    after: Callable[[psycopg.Connection], None],
) -> dict[str, Any]:
    """Apply the user's signed answer (see the module docstring): `{"question", "state", "undo_until"}`.
    Raises `Busy`, and a `PisaError`: 404 `not_found`, 400 `validation_failed`, 409 `question_decided`, 410
    `question_expired`."""
    if reply not in questions.REPLIES or choice not in (None, "a", "b"):
        raise PisaError(
            "validation_failed", f"There is no option {choice!r} in these options.", "Check the request"
        )
    with conn.transaction():
        take(conn, lock)
        row = conn.execute(
            "SELECT kind, state, released_at, expires_at, answer_observation, reply FROM perception.question "
            "WHERE id = %s FOR UPDATE",
            (question,),
        ).fetchone()
        if row is None or row[2] is None:
            raise _unknown()
        kind, state, _, expires_at, current, said = row
        if kind == questions.APPLIED:  # its one reply is its undo (`undo`)
            raise _no_reply(reply)
        source = f"pisa:app/{device}"
        stored = conn.execute(
            "SELECT id, t_captured FROM perception.observation WHERE source = %s AND subject = %s",
            (source, answer_id),
        ).fetchone()
        if stored is not None:
            first = said or ("not_now" if state == "candidate" else None)  # a "not now" sets no `reply`
            if current is not None and bytes(current) == bytes(stored[0]) and first is not None:
                return _done(question, first, stored[1])  # the same answer again: the first result
            raise kit.error("question_decided")
        if state in ("answered", "dismissed") or (current is not None and state == "candidate"):
            raise kit.error("question_decided")
        if state == "expired" or (expires_at is not None and expires_at <= now):
            raise kit.error("question_expired")
        if state != "released":
            raise _unknown()
        if kind == "contradiction" and reply == "yes" and choice is None:
            raise PisaError("validation_failed", "The choice must be one of: a, b.", "Check the request")
        if choice is not None and not (kind == "contradiction" and reply == "yes"):
            raise PisaError(
                "validation_failed", f"There is no option {choice!r} in these options.", "Check the request"
            )
        raw = {
            "answer_id": answer_id, "said_at": _instant(now), "device": device, "op_id": op_id,
            "question": str(question), "reply": reply,
        }  # fmt: skip
        if choice is not None:
            raw["choice"] = choice
        try:
            obs = answers.record(conn, raw, catalog=kit.catalog, gate=kit.gate, blobs=kit.blobs)
            answers.answer(
                conn, question, reply, obs, types=kit.types, rule=kit.rule, now=now, config=kit.config,
                choice=choice,
            )  # fmt: skip
        except answers.AnswerError as refused:
            if str(refused) == "question_closed":
                raise kit.error("question_decided") from None
            raise PisaError(
                "validation_failed", f"There is no option {choice!r} in these options.", "Check the request"
            ) from None
        after(conn)
        return _done(question, reply, now)


def _no_option(choice: str | None) -> PisaError:
    return PisaError(
        "validation_failed", f"There is no option {choice!r} in these options.", "Check the request"
    )


def _no_reply(reply: str) -> PisaError:
    return PisaError(
        "validation_failed", f"There is no option {reply!r} in these options.", "Check the request"
    )


def _unknown() -> PisaError:
    return PisaError("not_found", "There is no question with that id.", "Check the id")


def undo(
    conn: psycopg.Connection,
    kit: Kit,
    *,
    question: UUID,
    now: datetime,
    lock: int,
    after: Callable[[psycopg.Connection], None],
    op_id: str = "",
) -> dict[str, Any]:
    """Take the question's answer back within 24 hours: the answer's observation is erased and the question is
    `released` again until its `expires_at` (`{"question", "state": "released"}`). An `applied` card's undo
    takes back the promoted step instead (see the module docstring; `op_id` the signed undo's). Raises
    `Busy`, and a `PisaError`: 404 `not_found`, 409 `undo_expired` or `question_decided`, 410
    `question_expired`."""
    with conn.transaction():
        take(conn, lock)
        row = conn.execute(
            "SELECT released_at, expires_at, answer_observation, kind, state, reply, undone_by, about "
            "FROM perception.question WHERE id = %s FOR UPDATE",
            (question,),
        ).fetchone()
        if row is None:
            raise _unknown()
        released_at, expires_at, current, kind, state, said, undone_by, about = row
        if kind == questions.APPLIED:
            return _undo_applied(
                conn, kit, question, state, said, undone_by, released_at, expires_at, about, now, op_id, after
            )
        taken = (
            conn.execute(
                "SELECT t_captured FROM perception.observation WHERE id = %s", (bytes(current),)
            ).fetchone()
            if current is not None
            else None
        )
        if current is None or released_at is None or taken is None or now > taken[0] + UNDO_FOR:
            raise PisaError("undo_expired", "This can't be undone any more.", "Change it by hand")
        until = expires_at if expires_at is not None else released_at + kit.config.expire_after
        if until <= now:
            raise kit.error("question_expired")
        eraser.erase(conn, [bytes(current)], types=kit.types, rule=kit.rule, blobs=kit.blobs)
        conn.execute(
            "UPDATE perception.question SET state = 'released', expires_at = %s, ask_window = NULL, "
            "reply = NULL, choice = NULL, answered_at = NULL WHERE id = %s",
            (until, question),
        )
        after(conn)
        return {"question": str(question), "state": "released"}


def _undo_applied(
    conn: psycopg.Connection, kit: Kit, question: UUID, state: str, said: str | None, undone_by: str | None,
    released_at: datetime | None, expires_at: datetime | None, about: Any, now: datetime, op_id: str,
    after: Callable[[psycopg.Connection], None],
) -> dict[str, Any]:  # fmt: skip
    """An `applied` card's undo, inside the caller's transaction (see the module docstring)."""
    done = {"question": str(question), "state": "released"}
    if said == questions.APPLIED_REPLY:
        if op_id and undone_by == op_id:
            return done  # the same undo again: the first result
        raise kit.error("question_decided")
    if released_at is None:
        raise _unknown()
    if state != "released" or (expires_at is not None and expires_at <= now):
        raise PisaError("undo_expired", "This can't be undone any more.", "Change it by hand")
    conn.execute(
        "UPDATE perception.question SET state = 'answered', reply = %s, answered_at = %s, undone_by = %s "
        "WHERE id = %s",
        (questions.APPLIED_REPLY, now, op_id or None, question),
    )
    matters = [UUID(a["id"]) for a in about if a["kind"] == "matter"]
    replay.run(conn, matters, kit.types)  # the step is held again, and asked about as V14 says
    after(conn)
    return done


__all__ = ["LOCK_WAIT_MS", "STATES", "UNDO_FOR", "Busy", "Kit", "answer", "take", "undo"]
