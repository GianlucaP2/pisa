"""Approvals: Pisa's actions outside Pisa, each waiting for the user's yes.

- **Create** (a conversation tool): the action is stored with its exact effect (`payload`, for its executor)
  and what the user reads (summary, details); at most 5 pending; it expires 10 minutes later.
- **Delivery**: `approval_request` on the device's live socket (the app speaks it in companion mode and
  listens 8 s for "sì" / "no"); an APNs push with category `APPROVAL` (actions approve / reject) when the
  device has no live socket, or is in the background outside companion mode with earbuds. The
  app's Approvals list always shows the pending ones.
- **Decide**: under a row lock, so two decisions (a tap and a voice "sì", two taps) run the action once: the
  second gets `approval_decided`. A late one gets `approval_expired`. An approval that `requires_biometric`
  needs the phone's signature (verified by the caller: `signed`). Approve runs the kind's executor:
  `done` with its result, or `failed` with the cause.
- **Undo** (calendar kinds): before `undo_until` (24 h), the executor's undo restores the event as it was.
- **Pisa acts**: a change in the user's own words is done at once (`act`: origin `words`, no question), and
  every change done on the user's word or spoken yes is announced to their device as `action_done` (Undo).
- **NB1-yescard** (`pisa.domain.yescard`): each approval is one `Action` with its hash and tier. The yes is
  bound to the hash stored at creation: a changed recipient, amount, time or text voids it (nothing runs). A
  spoken yes holds 120 s from the first read-out and counts only within 10 s of Pisa's latest one
  (`read_out`); the phone's card holds 10 minutes; tier 2 (money, Pisa's code) needs a signed yes. After
  acting,
  the kind's read-back asks the provider: the result says it is done only when that confirms it (`verified`).
- Every creation, decision, execution and undo is logged by id and kind; never the details (they hold
  titles and addresses) nor an email's text.
"""

import asyncio
import dataclasses
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses
from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.brain import untrusted
from pisa.brain.untrusted import carried_lines
from pisa.domain import approval_sign, provenance, signing, wrist, yescard
from pisa.domain import approvals as rules
from pisa.domain import guardian as guardian_rules
from pisa.domain import locked as locked_rules
from pisa.domain import notice as notice_rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.domain.reasons import purpose_said
from pisa.infra import locks
from pisa.logging import get_logger
from pisa.ports.push import AppContracts, ApprovalStates, LiveDevices, OutgoingApproval, PushSender
from pisa.services import decisions as decision_log
from pisa.services import guardian, presence, signing_policy
from pisa.services.notifications import enqueue
from pisa.services.push import PushService, drop_token
from pisa.services.server_identity import server_id
from pisa.services.unasked import Unasked

_log = get_logger("pisa.approvals")
SAME_ASK_WITHIN = timedelta(minutes=5)  # the same question again, this soon, is the same one
INTERRUPTED = {
    ("it-IT", "calendar"): "Potrebbe essere stato fatto: Pisa si è interrotto mentre lo faceva. "
    "Controlla il calendario prima di chiederlo di nuovo.",
    ("it-IT", "email"): "Potrebbe essere stata inviata: Pisa si è interrotto mentre lo faceva. "
    "Controlla la posta inviata prima di chiederlo di nuovo.",
    ("en-US", "calendar"): "It may have been done: Pisa was interrupted while doing it. "
    "Check the calendar before asking again.",
    ("en-US", "email"): "It may have been sent: Pisa was interrupted while doing it. "
    "Check the sent mail before asking again.",
}  # never "not done" when Pisa can't know
_COLUMNS = (
    "id, kind, summary, details, payload, status, result, requires_biometric, undo_minutes, undo, "
    "undo_until, undone_at, device_id, lang, created_at, expires_at, decided_at, decided_auth, executed_at, "
    "origin, action_hash, tier, read_out_at, voice_until, verified, field_provenance, via, plan_id, "
    "after_outside, latch, end_state, failure_code, retried_at"
)
# the yes no longer matches the act (a recipient, an amount, a time or a text changed)
CHANGED = {
    "it-IT": "È cambiato dopo che l'hai visto: non ho fatto niente. Chiedimelo di nuovo.",
    "en-US": "It changed after you saw it: nothing was done. Ask me again.",
}
# a contract 2 resume refused (CONTRACT-2 §6.4): the cause, and what to do
REFUSED = {
    "approval_decided": (
        "This approval was already answered.",
        "Nothing to do; ask Pisa again for a new one",
    ),
    "approval_expired": ("This approval expired: nothing was done.", "Ask Pisa again"),
    "approval_changed": (
        "It changed after you saw it (a recipient, an amount, a time or the text): nothing was done.",
        "Look at it again, or ask Pisa again",
    ),
    "biometric_required": (
        "This approval needs a signature by a key the signing policy accepts.",
        "Approve it in pisa",
    ),
}


@dataclass(frozen=True)
class Outcome:
    """What an executor did: the sentence the user hears ("Cena spostata alle 21:00."), for the calendar
    kinds what restores it, and what follows once the result is saved (sync and re-plan)."""

    result: str
    undo: dict[str, Any] | None = None
    then: Callable[[], Awaitable[None]] | None = None
    receipt: dict[str, Any] | None = None  # what the read-back asks the provider about (an id)


class HandedOn(PisaError):
    """The executor did its part and the act now waits on another answer (Google's own approval prompt for a
    send, on its own card): this approval is over, `superseded`, with this message; nothing was done yet."""

    def __init__(self, message: str) -> None:
        super().__init__("provider_error", message, "")


class HandOver(PisaError):
    """Pisa can't finish the action and nothing was done: the user finishes it in the provider's own app
    ("open the draft in Gmail"). The approval ends `handed_over` with this message (never a new question)."""

    def __init__(self, message: str) -> None:
        super().__init__("provider_error", message, "")


class OwnLine(PisaError):
    """A `biometric_required` refusal whose line says what to do (open the app, open the card): a talk says
    that line, never the Face ID line."""

    def __init__(self, message: str, action: str) -> None:
        super().__init__("biometric_required", message, action)


class Unclear(PisaError):
    """The executor's call may have happened (no answer, a server error): nothing proves it didn't. The
    approval fails with `outcome_unknown`: it is read back (`settle`), never run again."""

    def __init__(self, message: str) -> None:
        super().__init__("provider_error", message, "")


Execute = Callable[[dict[str, Any]], Awaitable[Outcome]]
# the provider's state read back after an outcome nobody knows (`outcome_unknown`), with the approval's
# language: `done` (it happened), `handed_over` (the user finishes it in the provider's own app), `unknown`
# (still nobody knows), and what the user is told
Settled = tuple[Literal["done", "handed_over", "unknown"], str]
Settle = Callable[[dict[str, Any], str], Awaitable[Settled]]
Undo = Callable[[dict[str, Any]], Awaitable[str]]
# the provider's state read back after acting: True only when it confirms the act
Verify = Callable[[dict[str, Any], Outcome], Awaitable[bool]]
# an approval of the kind closed without running: the user said no, or it lapsed ("rejected" | "expired");
# called with the approval's id, so its follow-up is told once per approval however many paths close it
Closed = Callable[[str, dict[str, Any], str], Awaitable[None]]
# what the card of an approval that holds several acts adds to its detail (`events`: a space's new events)
Detail = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
# an approval of the kind answered only on its card, never by a spoken or a notification yes: the refusal's
# line in the approval's language, or None when any yes counts (a space's many events, or after outside text)
CardOnly = Callable[[dict[str, Any], str], str | None]
# Google's own approval prompt (a send's): answered by the person on the phone, never by a spoken yes
PROVIDER_PROMPT = "google"
# a tap or a notification's yes to a card newer than 2.12 from a device whose app hasn't connected since the
# process started (its contract unknown): refused, never let through
OPEN_THE_APP = {
    "it-IT": "Apri pisa per approvarla.",
    "en-US": "Open pisa to approve it.",
}
ON_THE_PHONE = {
    "it-IT": "Alla richiesta di Google si risponde sul telefono, dalla sua scheda.",
    "en-US": "Google's request is answered on the phone, on its card.",
}


def _served_row(row: dict[str, Any], contract: str | None) -> bool:
    """A client that speaks `contract` may see this approval: its kind is served, and an event of a space's
    batch (its own approval, kept under the card's yes) only where the card's kind is."""
    batch = "calendar_create_batch" if (row["payload"] or {}).get("batch") else None
    return rules.served(row["kind"], contract) and (batch is None or rules.served(batch, contract))


class ApprovalsService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        push: PushService,
        *,
        owner: Owner,
        live: Callable[[], LiveDevices | None] = lambda: None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        unasked: Unasked | None = None,
    ) -> None:
        self._pool = pool
        self._owner = owner
        self._push = push
        self._live = live
        self._unasked = unasked or Unasked()  # each question Pisa asks is the newest one
        self._clock = clock
        self._execute: dict[str, Execute] = {}
        self._background: set[asyncio.Task[None]] = set()
        self._undo: dict[str, Undo] = {}
        self._verify: dict[str, Verify] = {}
        self._closed: dict[str, Closed] = {}
        self._settle: dict[str, Settle] = {}
        self._detail: dict[str, Detail] = {}
        self._card_only: dict[str, CardOnly] = {}

    def later(self, job: Awaitable[None]) -> None:
        """Run `job` in the background (kept alive until it ends; a failure is logged)."""

        async def guarded() -> None:
            try:
                await job
            except Exception:
                _log.exception("approval_follow_up_failed")

        task = asyncio.create_task(guarded())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def settled(self) -> None:
        """The follow-ups started so far (a calendar change's sync and re-plan), finished (tests, the replay).
        Only this loop's unfinished ones: a follow-up started on another loop (the test client's socket) can't
        be awaited here, and one that ended there may never run its discard (a spin)."""
        loop = asyncio.get_running_loop()
        while running := [t for t in self._background if not t.done() and t.get_loop() is loop]:
            await asyncio.gather(*running, return_exceptions=True)

    def register(
        self,
        kind: str,
        execute: Execute,
        undo: Undo | None = None,
        verify: Verify | None = None,
        closed: Closed | None = None,
        settle: Settle | None = None,
        detail: Detail | None = None,
        card_only: CardOnly | None = None,
    ) -> None:
        self._execute[kind] = execute
        if card_only is not None:
            self._card_only[kind] = card_only
        if detail is not None:
            self._detail[kind] = detail
        if settle is not None:
            self._settle[kind] = settle
        if undo is not None:
            self._undo[kind] = undo
        if verify is not None:
            self._verify[kind] = verify
        if closed is not None:
            self._closed[kind] = closed

    async def _closed_without_running(
        self, key: uuid.UUID, kind: str, payload: dict[str, Any], how: str
    ) -> None:
        closed = self._closed.get(kind)
        if closed is None:
            return
        try:
            await closed(str(key), dict(payload), how)
        except Exception:  # the answer stands; only its follow-up is lost (logged)
            _log.exception("approval_closed_hook_failed", kind=kind)

    # --- create -------------------------------------------------------------------------------------------

    async def create(
        self,
        kind: rules.Kind,
        summary: str,
        details: list[str],
        payload: dict[str, Any],
        *,
        requires_biometric: bool = False,
        device_id: uuid.UUID | None = None,
        lang: str | None = None,
        approval_id: uuid.UUID | None = None,
        origin: rules.Origin = "proposal",
        asked: bool = False,
    ) -> dict[str, Any]:
        """Store the approval and send it to the user. Raises PisaError when 5 are already pending.
        `approval_id`: when the payload already names it (a new event's id derives from it). `origin`:
        Pisa's proposal, or a change held because it came from outside text."""
        lang = lang or self._owner.tag
        now = self._clock()
        approval_id = approval_id or uuid.uuid4()
        # the card names the part only outside text gave ("L'indirizzo viene dalla mail
        # di Marco Rossi"), whichever act asks
        sources = [line for line in carried_lines(lang) if line not in details]  # never dropped
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (locks.APPROVALS_CREATE,))
            # the same
            # question to the same device, still waiting from a moment ago, is that one approval, never a
            # second (checked under the same lock as the insert)
            # the same payload too (two drafts to Mario are two questions), and never an
            # email's send: each draft is its own yes
            same = None if kind == "email_send" else await (
                await conn.execute(
                    "SELECT id FROM approvals WHERE status = 'pending' AND kind = %s AND summary = %s AND "
                    "payload = %s AND device_id IS NOT DISTINCT FROM %s AND created_at > %s AND "
                    "expires_at > %s ORDER BY created_at DESC LIMIT 1",
                    (kind, rules.fit(summary, rules.SUMMARY_MAX), Jsonb(payload), device_id,
                     now - SAME_ASK_WITHIN, now),
                )
            ).fetchone()  # fmt: skip
            # the same action asked again (its digest, the latch): its approval's state, never a second
            # question nor a second run
            latch = await self._latch(conn, kind, payload)
            held = None if same is not None else await (
                await conn.execute(
                    # waiting: this device's card; once the yes was given, anyone's (at most once per act)
                    "SELECT id FROM approvals WHERE latch = %s AND kind = %s AND ("
                    "(status = 'pending' AND expires_at > %s AND device_id IS NOT DISTINCT FROM %s) "
                    "OR status IN ('approved', 'done') "
                    "OR end_state = 'handed_over' OR (end_state = 'failed' AND (failure_code NOT IN "
                    "('not_done', 'auth') OR (retried_at IS NULL AND expires_at > %s)))"
                    ") ORDER BY created_at DESC LIMIT 1",
                    (latch, kind, now, device_id, now),
                )
            ).fetchone()  # fmt: skip
            if same is None and held is None:
                await self._insert(conn, approval_id, kind, summary, details, payload, requires_biometric,
                                   device_id, lang, now, origin, latch, sources)  # fmt: skip
        if same is not None:
            _log.info("approval_repeated", approval_id=str(same[0]), kind=kind)
            return await self._seen(await self._row(same[0]))
        if held is not None:
            _log.info("approval_latched", approval_id=str(held[0]), kind=kind)
            row = await self._row(held[0])
            if row["failure_code"] == "outcome_unknown":  # read back first, and report
                return await self.settle(str(held[0]))
            return await self._seen(row)
        _log.info(
            "approval_created",
            approval_id=str(approval_id),
            kind=kind,
            biometric=requires_biometric,
            origin=origin,
        )
        stored = await self._row(approval_id)
        try:
            await self._deliver(stored, asked=asked)
        except Exception:  # the app's list still shows it: a delivery failure never loses the approval
            _log.exception("approval_delivery_failed", approval_id=str(approval_id))
        return await self._seen(stored)

    async def _insert(
        self, conn: AsyncConnection, approval_id: uuid.UUID, kind: rules.Kind, summary: str,
        details: list[str], payload: dict[str, Any], requires_biometric: bool, device_id: uuid.UUID | None,
        lang: str, now: datetime, origin: rules.Origin, latch: str, sources: list[str],
    ) -> None:  # fmt: skip
        row = await (
            await conn.execute(
                "SELECT count(*) FROM approvals WHERE status = 'pending' AND expires_at > %s", (now,)
            )
        ).fetchone()
        if row and row[0] >= rules.MAX_PENDING:
            raise PisaError(
                "validation_failed",
                f"{rules.MAX_PENDING} approvals are already waiting for the user's answer.",
                "Approve or reject them in the app (Settings → Approvals) first",
            )
        action = await self._action(conn, kind, payload)
        marks = await self._provenance(conn, kind, payload)
        await conn.execute(
            "INSERT INTO approvals (id, kind, summary, details, payload, requires_biometric, "
            "undo_minutes, device_id, lang, created_at, expires_at, origin, action_hash, tier, "
            "field_provenance, via, plan_id, after_outside, latch) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                approval_id, kind, rules.fit(summary, rules.SUMMARY_MAX),
                Jsonb(rules.fit_details(details, sources)), Jsonb(payload),
                yescard.needs_face_id(action, requires_biometric), rules.UNDO_MINUTES[kind], device_id, lang,
                now, now + rules.EXPIRES_AFTER, origin, action.hash, action.tier,
                Jsonb(marks["field_provenance"]), marks["via"], marks["plan_id"], marks["after_outside"],
                latch,
            ),
        )  # fmt: skip

    async def act(
        self,
        kind: rules.Kind,
        summary: str,
        details: list[str],
        payload: dict[str, Any],
        *,
        device_id: uuid.UUID | None,
        lang: str,
        approval_id: uuid.UUID | None = None,
        origin: rules.Origin = "words",
        auth: rules.Auth = "words",
        announce: bool = True,
    ) -> dict[str, Any]:
        """The user's own words are the decision. The change is stored already approved (origin
        `words`, auth `words`), run now, and announced to the device as `action_done` with its Undo: no
        `approval_request`, no question. Returns the approval, `done` or `failed`. An option of Pisa's the
        user chose is its own yes (origin `proposal`, auth how they chose it). Never a change that notifies
        other people (SG-6): its caller makes it a card. Above the `device` signing policy (PK-3) the words
        decide nothing: it is stored as a pending card (`create`, the same origin) and runs nothing; the
        caller reads `status == "pending"` and says a card waits."""
        now = self._clock()
        approval_id = approval_id or uuid.uuid4()
        async with self._pool.connection() as conn:
            action = await self._action(conn, kind, payload)
            if action.face_id:  # RAIL (tier 2): money or Pisa's code is never done on words alone
                raise PisaError(
                    "biometric_required",
                    "Money or pisa's own code needs a signed yes on the phone's card.",
                    "",
                )
            if rules.outward(payload):  # RAIL (SG-6): Google would email the attendees: only a card's yes
                raise PisaError(
                    "validation_failed",
                    "A change that notifies other people needs its card: one yes on it.",
                    "",
                )
            # PK-3: above `device` the words are no decision (an unsigned yes counts only at that policy):
            # the change waits as a card on the phone, which signs it like any card
            above = await self._required(conn, False, now) != "device"
        if above:
            return await self.create(
                kind, summary, details, payload, device_id=device_id, lang=lang, approval_id=approval_id,
                origin=origin, asked=True,
            )  # fmt: skip
        async with self._pool.connection() as conn:
            marks = await self._provenance(conn, kind, payload)
            await conn.execute(
                "INSERT INTO approvals (id, kind, summary, details, payload, status, undo_minutes, "
                "device_id, lang, created_at, expires_at, decided_at, decided_auth, decided_key_kind, "
                "decided_policy, origin, action_hash, tier, field_provenance, via, plan_id, after_outside, "
                "latch) VALUES (%s, %s, %s, %s, %s, 'approved', %s, %s, %s, %s, %s, %s, %s, 'device', "
                "'device', %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    approval_id, kind, rules.fit(summary, rules.SUMMARY_MAX),
                    Jsonb(rules.fit_details(details)), Jsonb(payload), rules.UNDO_MINUTES[kind], device_id,
                    lang, now, now + rules.EXPIRES_AFTER, now, auth, origin, action.hash, action.tier,
                    Jsonb(marks["field_provenance"]), marks["via"], marks["plan_id"], marks["after_outside"],
                    await self._latch(conn, kind, payload),
                ),
            )  # fmt: skip
        _log.info("approval_acted", approval_id=str(approval_id), kind=kind, origin=origin)
        row = await self._row(approval_id)
        await self._run(approval_id, row)
        if not announce:  # silent: done, in the ledger, no toast
            return await self._seen(await self._row(approval_id))
        return await self.done_said(approval_id)

    async def done_part(
        self,
        parent: uuid.UUID,
        approval_id: uuid.UUID,
        kind: rules.Kind,
        summary: str,
        details: list[str],
        payload: dict[str, Any],
        *,
        result: str,
        undo: dict[str, Any] | None,
        field_provenance: dict[str, Any],
        unknown: bool = False,
    ) -> None:
        """One act of an approval that holds several (a space's new events on one card), done under that
        approval's yes: a row of its own, `done`, decided as its parent was (when, how, under which policy,
        from which device), with its own Undo for its kind's window. Its marks are the parent's for it.
        `unknown`: nobody knows whether it happened; the row is `failed` with `outcome_unknown` and no Undo,
        and a later outcome for the same act replaces it. Done again for an act already done: nothing
        changes (a settle, a retry)."""
        now = self._clock()
        status, end, code = ("failed", "failed", "outcome_unknown") if unknown else ("done", "done", None)
        kept = None if unknown else undo
        async with self._pool.connection() as conn:
            action = await self._action(conn, kind, payload)
            await conn.execute(
                "INSERT INTO approvals (id, kind, summary, details, payload, status, result, "
                "requires_biometric, undo_minutes, undo, undo_until, device_id, lang, created_at, "
                "expires_at, decided_at, decided_auth, decided_key_kind, decided_policy, decided_origin, "
                "executed_at, origin, action_hash, tier, field_provenance, via, plan_id, after_outside, "
                "latch, end_state, failure_code) "
                "SELECT %s, %s, %s, %s, %s, %s, %s, false, %s, %s, %s, p.device_id, p.lang, "
                "p.created_at, p.expires_at, p.decided_at, p.decided_auth, p.decided_key_kind, "
                "p.decided_policy, p.decided_origin, %s, p.origin, %s, %s, %s, p.via, p.plan_id, "
                "p.after_outside, %s, %s, %s "
                "FROM approvals p WHERE p.id = %s "
                "ON CONFLICT (id) DO UPDATE SET summary = EXCLUDED.summary, details = EXCLUDED.details, "
                "payload = EXCLUDED.payload, status = EXCLUDED.status, result = EXCLUDED.result, "
                "undo = EXCLUDED.undo, undo_until = EXCLUDED.undo_until, created_at = EXCLUDED.created_at, "
                "expires_at = EXCLUDED.expires_at, decided_at = EXCLUDED.decided_at, "
                "decided_auth = EXCLUDED.decided_auth, decided_key_kind = EXCLUDED.decided_key_kind, "
                "decided_policy = EXCLUDED.decided_policy, decided_origin = EXCLUDED.decided_origin, "
                "executed_at = EXCLUDED.executed_at, action_hash = EXCLUDED.action_hash, "
                "field_provenance = EXCLUDED.field_provenance, latch = EXCLUDED.latch, "
                "end_state = EXCLUDED.end_state, failure_code = EXCLUDED.failure_code "
                "WHERE approvals.failure_code = 'outcome_unknown' AND approvals.kind = EXCLUDED.kind",
                (
                    approval_id, kind, rules.fit(summary, rules.SUMMARY_MAX),
                    Jsonb(rules.fit_details(details)), Jsonb(payload), status, result,
                    rules.UNDO_MINUTES[kind], Jsonb(kept) if kept else None,
                    rules.undo_until(kind, now) if kept else None, now, action.hash, action.tier,
                    Jsonb(field_provenance), await self._latch(conn, kind, payload), end, code, parent,
                ),
            )  # fmt: skip
        _log.info("approval_part_done", approval_id=str(approval_id), parent=str(parent), kind=kind,
                  unknown=unknown)  # fmt: skip

    async def done_said(self, approval_id: uuid.UUID) -> dict[str, Any]:
        """After a change ran on the user's word or spoken yes: `action_done` to their device, and
        the approval as it is now."""
        row = await self._row(approval_id)
        if row["status"] == "done" and row["device_id"] is not None and (live := self._live()) is not None:
            try:
                await live.action_done(
                    row["device_id"], rules.action_done(row, self._clock(), self._owner.tz)
                )
            except Exception:  # the toast is a convenience: the change is done and listed in the app
                _log.exception("action_done_failed", approval_id=str(approval_id))
        return await self._seen(row)

    async def supersede(self, approval_id: str, result: str | None = None) -> None:
        """An email's approval replaced by the read-back of a newer version (a later "sì" answers
        only the latest); a space's events' card whose drafts changed (`result`: what the card says)."""
        key = _parse(approval_id)
        async with self._pool.connection() as conn:
            found = await (
                await conn.execute(
                    "UPDATE approvals SET status = 'superseded', result = coalesce(%s, result) "
                    "WHERE id = %s AND status = 'pending' RETURNING device_id",
                    (result, key),
                )
            ).fetchone()
        if found is not None:
            await self._state(key, found[0], "replaced", "server")

    async def pending_version(self, approval_id: str, version: int) -> dict[str, Any] | None:
        """An email's approval still pending for this version of its draft, or None."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                f"SELECT {_COLUMNS} FROM approvals WHERE id = %s AND status = 'pending' "  # noqa: S608
                "AND expires_at > %s AND (payload->>'version')::int = %s",
                (_parse(approval_id), self._clock(), version),
            )
            return await cur.fetchone()

    async def pending_of(self, device_id: uuid.UUID, kind: str) -> list[dict[str, Any]]:
        """This device's approvals of `kind` still waiting for a yes, oldest first (a correction
        re-makes one)."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                f"SELECT {_COLUMNS} FROM approvals WHERE device_id = %s AND kind = %s "  # noqa: S608
                "AND status = 'pending' AND expires_at > %s ORDER BY created_at",
                (device_id, kind, self._clock()),
            )
            return await cur.fetchall()

    async def unanswered(self, device_id: uuid.UUID, within: timedelta) -> list[dict[str, Any]]:
        """What Pisa asked this device in the last `within` and nobody answered: still pending, or past
        its 10 minutes with no answer (never done, never lost from Pisa's view). A re-made one is superseded
        and left out. Oldest first; `expired` tells which can't be answered any more."""
        now = self._clock()
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                f"SELECT {_COLUMNS}, (status = 'expired' OR expires_at <= %s) AS expired FROM approvals "  # noqa: S608
                "WHERE device_id = %s AND created_at > %s AND status IN ('pending', 'expired') "
                "AND decided_at IS NULL ORDER BY created_at",
                (now, device_id, now - within),
            )
            return await cur.fetchall()

    async def waiting_ids(self, device_id: uuid.UUID) -> list[str]:
        """Every approval still waiting for this device's yes, not expired, oldest first: the conversation's
        (one yes resolves one of them only when it is the only one)."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id FROM approvals WHERE device_id = %s AND status = 'pending' "
                    "AND expires_at > %s ORDER BY created_at",
                    (device_id, self._clock()),
                )
            ).fetchall()
        return [str(r[0]) for r in rows]

    async def pending_for(self, device_id: uuid.UUID, ids: list[str]) -> list[dict[str, Any]]:
        """Of `ids`, the approvals still pending for this device and not expired, oldest first."""
        if not ids:
            return []
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                f"SELECT {_COLUMNS} FROM approvals WHERE id = ANY(%s) AND device_id = %s "  # noqa: S608
                "AND status = 'pending' AND expires_at > %s ORDER BY created_at",
                ([uuid.UUID(i) for i in ids], device_id, self._clock()),
            )
            return await cur.fetchall()

    # --- read ---------------------------------------------------------------------------------------------

    async def list(self, status: str, contract: str | None) -> list[dict[str, Any]]:
        """Pending (or the last 30 days'), for a client that speaks `contract`: a kind newer than it is left
        out (`rules.served`), and so is each event of a space's batch (`_served_row`)."""
        if status not in ("pending", "all"):
            raise PisaError("validation_failed", "The status must be pending or all.", "Fix the request")
        now = self._clock()
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            if status == "pending":
                await cur.execute(
                    f"SELECT {_COLUMNS} FROM approvals WHERE status = 'pending' AND expires_at > %s "  # noqa: S608
                    "ORDER BY created_at",
                    (now,),
                )
            else:
                await cur.execute(
                    f"SELECT {_COLUMNS} FROM approvals WHERE created_at > %s ORDER BY created_at DESC",  # noqa: S608
                    (now - timedelta(days=rules.LIST_ALL_DAYS),),
                )
            rows = [r for r in await cur.fetchall() if _served_row(r, contract)]
            why = await decision_log.why(conn, [str(r["id"]) for r in rows])
            lang = str((await self._owner.settings(conn))["language"])
            drafts = await draft_links(conn, rows)
        return [
            rules.view(r, now, self._owner.tz, drafts.get(str(r["id"])))
            | {"why": _said_why(why.get(str(r["id"])), r["kind"], lang)}
            for r in rows
        ]

    async def row(self, approval_id: str) -> dict[str, Any]:
        """The stored approval (its payload too), for Pisa's own follow-ups."""
        return await self._row(_parse(approval_id))

    async def get(self, approval_id: str) -> dict[str, Any]:
        return await self._seen(await self._row(_parse(approval_id)))

    async def _seen(self, row: dict[str, Any]) -> dict[str, Any]:
        """`rules.view` of a stored approval, with the draft an email's approval has (`draft_ref`,
        `gmail_url`)."""
        async with self._pool.connection() as conn:
            drafts = await draft_links(conn, [row])
        return rules.view(row, self._clock(), self._owner.tz, drafts.get(str(row["id"])))

    async def detail(self, approval_id: str, contract: str | None) -> dict[str, Any]:
        """One approval, with `preview`: an email's whole text (`email_send` only), for the app to show before
        the yes. Never in a push or a log. A kind newer than the client's `contract` is none for it
        (`not_found`, as the list leaves it out)."""
        row = await self._row(_parse(approval_id))
        if not _served_row(row, contract):
            raise PisaError("not_found", f"There is no approval {approval_id}.", "Refresh the Approvals list")
        preview = None
        if row["kind"] == "email_send" and row["payload"].get("draft_id"):
            async with self._pool.connection() as conn:
                found = await (
                    await conn.execute(
                        "SELECT body FROM email_drafts WHERE id = %s",
                        (uuid.UUID(row["payload"]["draft_id"]),),
                    )
                ).fetchone()
            preview = found[0] if found else None
        async with self._pool.connection() as conn:
            action = await self._action(conn, row["kind"], row["payload"])
            signed = await self.signed(conn, row)
        card = yescard.phone_card(
            action, row["summary"], list(row["details"] or []), verified=row["verified"], lang=row["lang"]
        ) | {"action_hash": row["action_hash"] or action.hash}  # the hash the yes is bound to
        view = await self._seen(row) | {"preview": preview, "card": card}
        if (more := self._detail.get(row["kind"])) is not None:
            view |= await more(row)
        return view | {
            "payload": signed["payload"],
            "recipients": signed["recipients"],
            "field_provenance": row["field_provenance"],
            "via": row["via"],
            "plan_id": row["plan_id"],
            "after_outside": row["after_outside"],
        }

    async def k30_subject(self, approval_id: str) -> dict[str, str]:
        """What the phone signs for this approval, from the row as it is now (the digest binds its kind,
        payload and recipients). 404 unknown; 409 no longer pending; 400 not a signed one."""
        row = await self._row(_parse(approval_id))
        if row["status"] == "pending" and row["expires_at"] <= self._clock():
            row["status"] = "expired"
        if row["status"] == "expired":
            raise PisaError("approval_expired", "This approval expired: nothing was done.", "Ask Pisa again")
        if row["status"] != "pending":
            raise PisaError(
                "approval_decided", f"This approval was already answered: it is {row['status']}.", ""
            )
        async with self._pool.connection() as conn:
            action = await self._action(conn, row["kind"], row["payload"])
            # PK-2: above `device` the policy asks every yes for a signature, a card without one of its own
            # too: the iPhone holds a key and must be able to sign it
            asked = await self._required(conn, action.face_id, self._clock()) != "device"
        if not row["requires_biometric"] and not asked:
            raise PisaError(
                "validation_failed", "This approval doesn't need a signature: approve it with a tap.", ""
            )
        digest = action.hash
        return {
            "approval_id": str(row["id"]),
            "kind": row["kind"],
            "summary": row["summary"],
            "digest": digest,
        }

    async def _latch(self, conn: AsyncConnection, kind: str, payload: dict[str, Any]) -> str:
        """The action's digest (`pisa-approval-digest/2`, what the phone shows and signs), from the payload as
        it is now: the same action asked again has the same one, whatever the approval's own bookkeeping (its
        id, the words of the turn that asked, a new event's id made from the approval's)."""
        payload = rules.act_of(payload)
        contract = await self._contract(conn, kind, payload)
        recipients = approval_sign.normalise_recipients([*await self._recipients(conn, kind, payload)])
        latch = approval_sign.digest(kind, contract, recipients)
        if PROVIDER_PROMPT in payload:  # Google's own prompt for the send: its own question, its own latch
            prompt = json.dumps(payload[PROVIDER_PROMPT], sort_keys=True, ensure_ascii=False)
            latch = hashlib.sha256(f"{latch}\n{prompt}".encode()).hexdigest()
        return latch

    async def _action(self, conn: AsyncConnection, kind: str, payload: dict[str, Any]) -> yescard.Action:
        """The act as it is now (its kind, payload and recipients): its hash is the digest."""
        return yescard.of(kind, dict(payload), [*await self._recipients(conn, kind, payload)])

    async def _recipients(self, conn: AsyncConnection, kind: str, payload: dict[str, Any]) -> Sequence[str]:
        """Whom the act writes to or notifies: an email's draft's to and cc, or who a calendar change
        tells."""
        if kind == "email_send" and payload.get("draft_id"):
            found = await (
                await conn.execute(
                    "SELECT to_addresses, cc_addresses FROM email_drafts WHERE id = %s",
                    (uuid.UUID(payload["draft_id"]),),
                )
            ).fetchone()
            return [a for _, a in getaddresses([*found[0], *found[1]])] if found is not None else []
        if payload.get("send_updates") == "all":  # calendar kinds: who Google tells
            return [str(n) for n in payload.get("notified") or []]
        return []

    async def signed(self, conn: AsyncConnection, row: dict[str, Any]) -> dict[str, Any]:
        """What a contract 2 approval binds (CONTRACT-2 §6.3), from the row as it is now: `payload`, the act
        exactly as the server will run it (an email's recipients, subject, text and attachments' signs from
        its draft; a calendar change's stored payload without the server's bookkeeping), `recipients`
        (normalised), and their `digest`. `GET /v1/approvals/{id}` returns the first two, so the phone
        recomputes the third from what it shows."""
        kind, stored = row["kind"], dict(row["payload"])
        payload = await self._contract(conn, kind, stored)
        recipients = approval_sign.normalise_recipients([*await self._recipients(conn, kind, stored)])
        return {
            "payload": payload,
            "recipients": recipients,
            "digest": approval_sign.digest(kind, payload, recipients),
        }

    async def _contract(self, conn: AsyncConnection, kind: str, stored: dict[str, Any]) -> dict[str, Any]:
        """The act exactly as the server will run it, as the contract's `payload` gives it: the stored payload
        without the server's bookkeeping, and for an email its draft's recipients, subject, text and
        attachments' signs."""
        payload = {k: v for k, v in stored.items() if k not in rules.DIGEST_EXCLUDED}
        if kind == "email_send" and stored.get("draft_id"):
            draft = await (
                await conn.execute(
                    "SELECT to_addresses, cc_addresses, subject, body, attachments, version "
                    "FROM email_drafts WHERE id = %s",
                    (uuid.UUID(stored["draft_id"]),),
                )
            ).fetchone()
            if draft is not None:
                to, cc, subject, body, attachments, version = draft
                payload = {
                    "draft_id": stored["draft_id"],
                    "version": version,
                    "to": list(to),
                    "cc": list(cc),
                    "subject": subject,
                    "body": body,
                    "attachments": [str(a.get("sign") or "") for a in attachments or []],
                }
        return payload

    async def _provenance(self, conn: AsyncConnection, kind: str, stored: dict[str, Any]) -> dict[str, Any]:
        """Where each field of this approval came from (`pisa.domain.provenance`), and the columns that say
        it: from a plan's call, the labels its arguments carried (an email's, the draft's own marks, written
        by the call that made or last edited it); from the chat, what the turn knows. Written once, with the
        row: no path changes it."""
        from pisa.services.conversation import current_turn  # a turn's words: the conversation imports this

        contract = await self._contract(conn, kind, stored)
        call = untrusted.code_call()
        entries: dict[str, Any] = {}
        if call is not None:
            if kind == "email_send" and stored.get("draft_id"):
                found = await (
                    await conn.execute(
                        "SELECT field_provenance FROM email_drafts WHERE id = %s",
                        (uuid.UUID(stored["draft_id"]),),
                    )
                ).fetchone()
                entries = dict(found[0]) if found and found[0] else {}
                if not entries:  # a draft no plan's call marked (made in the chat): the chat's reading of it
                    entries = provenance.build(kind, contract, provenance.chat_profile(
                        kind, known={}, words=(), today=None))  # fmt: skip
            else:
                entries = provenance.build(kind, contract, provenance.code_profile(kind, call))
            if issues := provenance.problems(kind, contract, entries):
                _log.error("provenance_invalid", kind=kind, via="code", problems=len(issues))
                raise PisaError(
                    "internal", "A plan's approval carried marks the contract does not allow.", ""
                )
            return {
                "field_provenance": entries, "via": "code", "plan_id": call.plan_id,
                "after_outside": provenance.after_outside(entries, influenced=call.influenced),
            }  # fmt: skip
        turn = current_turn.get()
        reply = False
        if kind == "email_send" and stored.get("draft_id"):
            found = await (
                await conn.execute(
                    "SELECT thread_id IS NOT NULL FROM email_drafts WHERE id = %s",
                    (uuid.UUID(stored["draft_id"]),),
                )
            ).fetchone()
            reply = bool(found and found[0])
        profile = provenance.chat_profile(
            kind,
            known=untrusted.current().values(),
            words=(turn.words,) if turn is not None else (),
            today=self._owner.day(self._clock()),
            reply=reply,
        )
        entries = provenance.build(kind, contract, profile)
        if issues := provenance.problems(
            kind, contract, entries
        ):  # a bug of ours: logged, never a reason to refuse
            _log.warning("provenance_invalid", kind=kind, via="chat", problems=len(issues))
        return {
            "field_provenance": entries, "via": "chat", "plan_id": None,
            "after_outside": provenance.after_outside(entries),
        }  # fmt: skip

    async def challenge_subject(
        self, approval_id: str, interrupt_id: str, device_id: uuid.UUID
    ) -> dict[str, str]:
        """What the phone signs for this approval in contract 2.8 (`pisa-approval/3`), less the policy's
        lines,
        the nonce and the time: the row as it is now, this install and the device asking (the approval is the
        user's, not a device's: the subject binds the device that signs, CONTRACT-2 §6.2), and its class for
        the
        signing policy (`money` when it pays or changes Pisa's own code, else `send`). 404 unknown; 409 no
        longer pending; 400 not a signed one, or not this approval's interrupt."""
        if approval_sign.approval_of_interrupt(interrupt_id) != approval_id.lower():
            raise PisaError(
                "validation_failed", "The interrupt_id is not this approval's interrupt.", "Check the request"
            )
        subject = await self.k30_subject(approval_id)
        row = await self._row(_parse(approval_id))
        async with self._pool.connection() as conn:
            signed = await self.signed(conn, row)
            server = await server_id(conn)
            money = (await self._action(conn, row["kind"], row["payload"])).face_id
        return {
            "server": server,
            "device": str(device_id),
            "approval_id": subject["approval_id"],
            "interrupt_id": interrupt_id,
            "kind": row["kind"],
            "digest": signed["digest"],
            "recipients_count": str(len(signed["recipients"])),
            "class": "money" if money else "send",
        }

    async def action(self, approval_id: str) -> yescard.Action:
        """The approval's act as it is now (the spoken card's facts)."""
        row = await self._row(_parse(approval_id))
        async with self._pool.connection() as conn:
            action = await self._action(conn, row["kind"], row["payload"])
            contract = await self._contract(conn, row["kind"], dict(row["payload"]))
        outside = provenance.outside_values(row["kind"], contract, row["field_provenance"] or {})
        return dataclasses.replace(action, outside=tuple(outside))

    async def _row(self, approval_id: uuid.UUID, conn: AsyncConnection | None = None) -> dict[str, Any]:
        async def fetch(c: AsyncConnection) -> dict[str, Any] | None:
            cur = c.cursor(row_factory=dict_row)
            lock = " FOR UPDATE" if conn is not None else ""
            await cur.execute(f"SELECT {_COLUMNS} FROM approvals WHERE id = %s{lock}", (approval_id,))  # noqa: S608
            return await cur.fetchone()

        if conn is not None:
            row = await fetch(conn)
        else:
            async with self._pool.connection() as c:
                row = await fetch(c)
        if row is None:
            raise PisaError("not_found", f"There is no approval {approval_id}.", "Refresh the Approvals list")
        return row

    # --- decide -------------------------------------------------------------------------------------------

    async def decide(
        self,
        approval_id: str,
        decision: str,
        auth: str,
        *,
        in_conversation: bool = False,
        send_updates: str | None = None,
        signed: bool = False,
        talk: bool = False,
        said_at: datetime | None = None,
        spoken: bool = True,
        digest2: str | None = None,
        by: str | None = None,
        key_kind: str | None = None,
        device: uuid.UUID | None = None,
        rest: bool = False,
        contract: str | None = None,
    ) -> dict[str, Any]:
        """The user's answer. Approve runs the action now: the returned approval is `done` or `failed`.
        `spoken` False: their yes was typed in the conversation: the voice's 10 s and 120 s
        don't apply; the card's 10 minutes do.
        `in_conversation`: a spoken yes the server heard in the user's next turn, `said_at` when
        they said it: it counts within 10 s of Pisa's latest read-out of the card and 120 s of its first
        (the phone's own reply window keeps its 8 s and the server's 120 s). `send_updates`:
        "none" when the user said yes without notifying the others ("sì, senza avvisarli"). `signed`:
        the caller verified the phone's Secure Enclave signature over this approval's `approval` challenge; a
        `requires_biometric` approval is approved only so (the `auth` string is the client's word, never
        proof). `talk`: a tap on a card in a talk; like a spoken yes, it approves nothing while the phone
        is locked. `digest2`: a contract 2 resume's digest (`pisa-approval-digest/2`), checked again under the
        row lock (a change refuses it with `approval_changed`). `by`: who decided, for the contract 2 sockets
        that hold its interrupt (`pisa.approval.state`); by default the watch, else `auth`. `key_kind`: the
        signing key's kind of a signed yes (`auth` `signed`), recorded beside it (SG-1b). `device`: the device
        that decides (SG-5): an unsigned approve counts only when it holds a key of at least the kind the
        signing policy asks for the approval's class (`send`, or `money`), read in this transaction; else 403
        `signature_kind_required` with `required` and nothing runs. With no device, only at `device`. An
        approve from a device whose app negotiated a contract below the kind's (`rules.served`) is
        `not_found`; `rest`: a REST call, whose own `contract` (its `X-Pisa-Contract`, None when absent) must
        serve it too. A kind answered only on its card (`register(card_only=)`) refuses a spoken yes and a
        notification's yes (`by` "notification") with `biometric_required` and its line."""
        key = _parse(approval_id)
        if decision not in ("approve", "reject") or auth not in ("tap", "voice", "biometric", "signed"):
            raise PisaError(
                "validation_failed",
                "The decision must be approve or reject; auth tap, voice or biometric.",
                "",
            )
        if auth == "biometric" or (auth == "signed") != signed:  # only a checked signature records `signed`
            auth = "signed" if signed else "tap"
        if decision == "approve" and wrist.current() == "watch":
            # the backstop for every path: from the wrist an approval is seen and rejected,
            # approved on the phone (a relayed REST approve, a wrist "sì")
            raise PisaError(
                "validation_failed",
                "From the watch an approval can be rejected, not approved: approve it on the phone.",
                "Approve it in Pisa on the phone",
            )
        now = self._clock()
        expired = voided = changed2 = False
        async with self._pool.connection() as conn, conn.transaction():
            row = await self._row(key, conn)
            # the act as it is now; the yes binds the hash the card was made with
            action = await self._action(conn, row["kind"], row["payload"])
            if digest2 is not None and decision == "approve" and row["status"] == "pending":
                changed2 = (await self.signed(conn, row))["digest"] != digest2
            heard = yescard.voice_yes(
                said_at or now, read_out_at=row["read_out_at"], until=row["voice_until"],
                created_at=row["created_at"],
            )  # fmt: skip
            if row["status"] == "pending" and row["expires_at"] <= now:
                await conn.execute("UPDATE approvals SET status = 'expired' WHERE id = %s", (key,))
                expired = True
            elif row["status"] == "expired":
                expired = True
            elif row["status"] != "pending":
                raise PisaError(
                    "approval_decided",
                    f"This approval was already answered: it is {row['status']}.",
                    "Nothing to do; ask Pisa again for a new one",
                )
            elif (
                decision == "approve"
                and (served := self._served_to(row["kind"], device)) is None
                and ((auth != "voice" and not rest) or by == "notification")
            ):  # a tap or a notification's yes from an app not seen since the start: never let through
                _log.info("approval_refused", approval_id=approval_id, why="app not seen since the start")
                raise OwnLine(OPEN_THE_APP["en-US" if row["lang"] == "en-US" else "it-IT"], "Open pisa")
            elif decision == "approve" and not (
                served is not False and (not rest or _served_row(row, contract))
            ):
                # a card newer than the deciding device's app is none for it, as in its list (2.13)
                _log.info("approval_refused", approval_id=approval_id, why="kind newer than the app")
                raise PisaError(
                    "not_found", f"There is no approval {approval_id}.", "Refresh the Approvals list"
                )
            elif changed2:  # a contract 2 resume: what the phone saw is not what would run; nothing runs
                _log.info("approval_refused", approval_id=approval_id, why="changed after it was shown")
                raise PisaError("approval_changed", *REFUSED["approval_changed"])
            elif decision == "approve" and row["action_hash"] and action.hash != row["action_hash"]:
                # RAIL: a changed recipient, amount, time or text voids the yes: nothing runs
                await conn.execute(
                    "UPDATE approvals SET status = 'superseded', result = %s WHERE id = %s",
                    (CHANGED["en-US" if row["lang"] == "en-US" else "it-IT"], key),
                )
                voided = True
            elif decision == "approve" and auth == "voice" and PROVIDER_PROMPT in row["payload"]:
                # RAIL: Google's own approval prompt is the person's tap on its card, every time; a spoken
                # yes (heard and passed on by code) never answers it
                _log.info("approval_refused", approval_id=approval_id, why="provider prompt by voice")
                raise PisaError(
                    "biometric_required", ON_THE_PHONE["en-US" if row["lang"] == "en-US" else "it-IT"],
                    "Answer it in Pisa on the phone",
                )  # fmt: skip
            elif decision == "approve" and auth == "voice" and spoken and heard == "over":
                raise PisaError(
                    "biometric_required",  # the app keeps it waiting and says why (no new code needed)
                    "A spoken yes counts only in the 2 minutes after Pisa reads the card: approve it on the "
                    "phone.",
                    "Approve it in Pisa",
                )
            elif decision == "approve" and auth == "voice" and spoken and in_conversation and heard == "late":
                raise PisaError(  # Pisa reads the card again (`ActionsService.answer`); nothing runs
                    "validation_failed",
                    "The yes came more than 10 seconds after Pisa read the card: Pisa reads it again.",
                    "Say yes right after Pisa reads it",
                )
            elif (
                decision == "approve"
                and (auth == "voice" or talk)
                and await presence.phone_locked(conn, row["device_id"], now)
            ):  # whoever speaks to a locked phone approves nothing
                _log.info("approval_refused", approval_id=approval_id, why="phone locked")
                raise PisaError(
                    "biometric_required", locked_rules.unlock_line(row["lang"]), "Unlock the phone"
                )
            elif decision == "approve" and (row["requires_biometric"] or action.face_id) and not signed:
                raise PisaError(
                    "biometric_required",
                    "This action needs a signed yes: it moves money or changes pisa's own code."
                    if action.face_id and not row["requires_biometric"]
                    else "This action needs a signed yes: it goes to someone who isn't in the email thread.",
                    "Approve it in pisa",
                )
            elif (
                decision == "approve"
                and not signed
                and (required := await self._unsigned_below(conn, action.face_id, now)) is not None
            ):  # SG-5, PK-2: an unsigned yes counts only at `device`; a no needs none
                _log.info(
                    "approval_refused", approval_id=approval_id, why="device below policy", required=required
                )
                # the card's device opens its signing sheet now (as `sign_now`), then the 403 as before
                await self._state(key, row["device_id"], "signature_needed", "server", required=required)
                raise signing_policy.kind_required(required)
            elif (
                decision == "approve"
                and (auth == "voice" or by == "notification")
                and (line := self._card_only_line(row)) is not None
            ):  # he hasn't seen the whole card: only the card itself approves it; nothing runs
                _log.info("approval_refused", approval_id=approval_id, why="card only")
                raise OwnLine(line, "Open its card in pisa")
            else:
                status = "approved" if decision == "approve" else "rejected"
                # PK-2: what justified the yes (the verified kind, or `device` for an unsigned one, which
                # counts only at that policy) and the policy in force: the row says what it was decided under
                kind_used = key_kind if auth == "signed" else ("device" if decision == "approve" else None)
                in_force = await self._required(conn, action.face_id, now)
                await conn.execute(
                    "UPDATE approvals SET status = %s, decided_at = %s, decided_auth = %s, "
                    "decided_key_kind = %s, decided_policy = %s, decided_origin = %s WHERE id = %s",
                    # a Reject on the wrist
                    (status, now, auth, kind_used, in_force, wrist.current(), key),
                )
                if decision == "approve" and send_updates is not None and "send_updates" in row["payload"]:
                    # their own words narrow it ("sì, senza avvisarli"): the record follows them
                    row["payload"] = dict(row["payload"]) | {"send_updates": send_updates}
                    changed = await self._action(conn, row["kind"], row["payload"])
                    await conn.execute(
                        "UPDATE approvals SET payload = %s, action_hash = %s WHERE id = %s",
                        (Jsonb(row["payload"]), changed.hash, key),
                    )
        if voided:
            _log.info("approval_voided", approval_id=approval_id, kind=row["kind"])
            await self._state(key, row["device_id"], "replaced", "server")
            if digest2 is not None:
                raise PisaError("approval_changed", *REFUSED["approval_changed"])
            raise PisaError(
                "approval_expired",
                "It changed after the card was shown (a recipient, an amount, a time or the text): nothing "
                "was done.",
                "Ask Pisa again",
            )
        if expired:
            _log.info("approval_late", approval_id=approval_id, kind=row["kind"])
            if row["status"] == "pending":  # this answer found it lapsed: the sweep has not told anyone yet
                await self._state(key, row["device_id"], "expired", "server")
                await self._closed_without_running(key, row["kind"], row["payload"], "expired")
            raise PisaError(
                "approval_expired",
                f"This approval expired at {row['expires_at'].astimezone(self._owner.zone):%H:%M} "
                "(10 minutes without an answer): nothing was done.",
                "Ask Pisa again",
            )
        _log.info("approval_decided", approval_id=approval_id, kind=row["kind"], decision=decision, auth=auth)
        by = by or ("watch" if wrist.current() == "watch" else auth)
        await self._state(key, row["device_id"], "approved" if decision == "approve" else "rejected", by)
        if decision == "approve":
            await self._run(key, row)
            if auth == "voice" and in_conversation:
                return await self.done_said(key)
        else:
            await self._closed_without_running(key, row["kind"], row["payload"], "rejected")
        return await self.get(approval_id)

    async def resume(
        self,
        approval_id: str,
        payload: dict[str, Any],
        *,
        device_id: uuid.UUID,
        interrupt_id: str,
        verify: Callable[[dict[str, str], str, str, str], Awaitable[str]],
        by: str | None = None,
        rest: bool = False,
        contract: str | None = None,
    ) -> dict[str, Any]:
        """A contract 2 resume (CONTRACT-2 §6.4): the decision `payload` (`$defs/ApprovalResume`) checked in
        order against the row as it is now (decided, expired, a reject, the digest, the signature), then the
        challenge and the signature (`verify(subject, nonce, signature, key id)`, which spends the nonce,
        checks
        the signing policy and returns the key's kind, or raises `biometric_required`,
        `signature_kind_required`
        or `policy_changed`), then decided as every answer is (`decide`), recorded as `signed` with that
        kind. Returns the approval, `done`
        or `failed` when it ran. Raises `approval_decided`, `approval_expired`, `approval_changed` or
        `biometric_required` when nothing ran. `rest`, `contract`: a REST call's own contract (`decide`);
        an approve of a kind it isn't served is `not_found` before anything is checked."""
        key = _parse(approval_id)
        if approval_sign.approval_of_interrupt(interrupt_id) != str(key):
            raise PisaError(
                "not_found", f"There is no interrupt {interrupt_id[:80]!r}.", "Refresh the approvals"
            )
        row = await self._row(key)
        if rest and payload.get("decision") == "approve" and not _served_row(row, contract):
            _log.info("approval_resume_refused", approval_id=str(key), code="not_found")
            raise PisaError("not_found", f"There is no approval {approval_id}.", "Refresh the Approvals list")
        now = self._clock()
        async with self._pool.connection() as conn:
            signed = await self.signed(conn, row)
            asked = (
                await self._required(
                    conn, (await self._action(conn, row["kind"], row["payload"])).face_id, now
                )
                != "device"
            )
        status = row["status"]
        if (
            status == "superseded"
        ):  # replaced by a newer version, or voided by a change: what was seen changed
            raise PisaError("approval_changed", *REFUSED["approval_changed"])
        verdict = approval_sign.precheck(
            decided=status not in ("pending", "expired"),
            expired=status == "expired" or row["expires_at"] <= now,
            current_digest=signed["digest"],
            requires_biometric=bool(row["requires_biometric"]),
            payload=payload,
            signable=asked,
        )
        if verdict not in ("ok", "signature"):
            if verdict == "approval_expired" and status == "pending":
                await self._expire_one(key)
            _log.info("approval_resume_refused", approval_id=str(key), code=verdict)
            raise PisaError(verdict, *REFUSED[verdict])
        key_kind = None
        if verdict == "signature":
            async with self._pool.connection() as conn:
                money = (await self._action(conn, row["kind"], row["payload"])).face_id
            subject = {
                "approval_id": str(key),
                "interrupt_id": interrupt_id,
                "kind": row["kind"],
                "digest": signed["digest"],
                "recipients_count": str(len(signed["recipients"])),
                "device": str(device_id),
                "class": "money" if money else "send",
            }
            key_kind = await verify(
                subject,
                str(payload.get("nonce") or ""),
                str(payload["signature"]),
                str(payload.get("keyId") or ""),
            )
        decision = str(payload["decision"])
        auth = "signed" if verdict == "signature" else str(payload.get("auth") or "tap")
        return await self.decide(
            str(key),
            decision,
            auth,
            signed=verdict == "signature",
            key_kind=key_kind,
            digest2=signed["digest"] if decision == "approve" else None,
            by=by,
            device=device_id,
            rest=rest,
            contract=contract,
        )

    def _served_to(self, kind: str, device: uuid.UUID | None) -> bool | None:
        """The deciding device's app may be served cards of `kind` (`rules.served`), by the contract it last
        negotiated; None for a kind newer than 2.12 when the device's app hasn't connected since the process
        started (its contract unknown): a REST call is judged by its own contract, a tap or a notification's
        yes is refused (`OPEN_THE_APP`)."""
        if device is None or rules.served(kind, None):
            return True
        live = self._live()
        contract = live.contract_of(device) if isinstance(live, AppContracts) else None
        return None if contract is None else rules.served(kind, contract)

    def _card_only_line(self, row: dict[str, Any]) -> str | None:
        """Why this approval is answered only on its card (its kind's rule), or None."""
        rule = self._card_only.get(row["kind"])
        return rule(row["payload"], row["lang"] or self._owner.tag) if rule is not None else None

    async def _required(self, conn: AsyncConnection, money: bool, now: datetime) -> signing.Kind:
        """The kind the signing policy asks now for an approval's class (`money`, else `send`)."""
        policy = await signing_policy.current(conn, now, "share")
        return policy.required("money" if money else "send")

    async def _unsigned_below(self, conn: AsyncConnection, money: bool, now: datetime) -> signing.Kind | None:
        """Inside the decision's transaction: the kind the signing policy asks now for an approval's class
        (`money`, else `send`) when an unsigned yes does not meet it; None when it counts. PK-2: only at
        `device` does an unsigned yes count; above it a key held is no key proved, so a tap, a typed yes and a
        spoken yes are refused, and the app signs. No held key counts, the undo's included (A1, 0.1.16)."""
        required = await self._required(conn, money, now)
        return None if required == "device" else required

    async def _expire_one(self, key: uuid.UUID) -> None:
        async with self._pool.connection() as conn:
            found = await (
                await conn.execute(
                    "UPDATE approvals SET status = 'expired' WHERE id = %s AND status = 'pending' "
                    "RETURNING device_id, kind, payload",
                    (key,),
                )
            ).fetchone()
        if found is not None:
            await self._state(key, found[0], "expired", "server")
            await self._closed_without_running(key, found[1], found[2], "expired")

    async def _state(
        self, key: uuid.UUID, device_id: uuid.UUID | None, state: str, by: str, **more: Any
    ) -> None:
        """`pisa.approval.state` to the contract 2 sockets that may hold the approval's interrupt: it was
        decided or closed (voice, the watch, a notification, another device, expiry), so they drop it; it
        ended (`done`, `failed` with its code and whether Retry is offered, `handed_over`); or a spoken yes
        needs a signature now (`signature_needed`, with the kind it needs: the app opens the signing
        sheet)."""
        live = self._live()
        if not isinstance(live, ApprovalStates):  # no live sockets in this process
            return
        try:
            await live.approval_state(device_id, {"approval_id": str(key), "state": state, "by": by} | more)
        except Exception:  # the app's list and its own expiry still close it
            _log.exception("approval_state_failed", approval_id=str(key))

    async def _run(self, key: uuid.UUID, row: dict[str, Any]) -> None:
        execute = self._execute.get(row["kind"])
        started = time.monotonic()
        undo: dict[str, Any] | None = None
        then: Callable[[], Awaitable[None]] | None = None
        outcome: Outcome | None = None
        end: rules.EndState = "failed"
        code: rules.FailureCode | None = None
        try:
            if execute is None:
                raise PisaError(
                    "internal", f"Pisa can't run {row['kind']} actions in this process.", "Try again"
                )
            outcome = await execute(dict(row["payload"]))
            status, result, undo, then = "done", outcome.result, outcome.undo, outcome.then
            end = "done"
        except HandedOn as err:  # waits on another answer now (Google's prompt): over, nothing done yet
            status, result, end = "superseded", err.message, "handed_over"
        except HandOver as err:  # nothing done: the user finishes it in the provider's own app
            status, result, end = "failed", err.message, "handed_over"
        except PisaError as err:
            status, result = "failed", err.message
            code = rules.failure_code(err.code, isinstance(err, Unclear))
        except Exception:
            trace = uuid.uuid4().hex
            _log.exception("approval_execution_crashed", approval_id=str(key), trace_id=trace)
            # it may have happened before the crash (a sent email, then a DB error): never "not done"
            lang = "en-US" if row["lang"] == "en-US" else "it-IT"
            family = "email" if row["kind"] == "email_send" else "calendar"
            status, result = "failed", f"{INTERRUPTED[lang, family]} (trace {trace})"
            code = "outcome_unknown"
        now = self._clock()
        until = rules.undo_until(row["kind"], now) if status == "done" and undo is not None else None
        # saved first: the read-back can't lose what ran
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE approvals SET status = %s, result = %s, undo = %s, undo_until = %s, "
                "executed_at = %s, end_state = %s, failure_code = %s WHERE id = %s",
                (status, result, Jsonb(undo) if undo else None, until, now, end, code, key),
            )
        verified: str | None = None
        if status == "done" and outcome is not None:
            verified = await self._read_back(key, row, outcome)
            unconfirmed = yescard.unverified(row["kind"], row["payload"], row["lang"])
            async with self._pool.connection() as conn:  # RAIL: never "fatto" without it
                await conn.execute(
                    "UPDATE approvals SET verified = %s, result = CASE WHEN %s THEN %s ELSE result END "
                    "WHERE id = %s",
                    (verified, verified == "not_verified", unconfirmed, key),
                )
        _log.info("approval_executed", approval_id=str(key), kind=row["kind"], status=status,
                  verified=verified, ms=int((time.monotonic() - started) * 1000), code=code)  # fmt: skip
        await self._ended(key)
        if status == "done" and then is not None:
            self.later(then())  # saved first: a failure here can't make it look "not done"

    async def _ended(self, key: uuid.UUID) -> None:
        """How the approved action ended, to the sockets that hold its interrupt (`pisa.approval.state`)."""
        row = await self._row(key)
        if row["end_state"] is None:
            return
        more: dict[str, Any] = {}
        if row["end_state"] == "failed":
            more = {"failure_code": row["failure_code"], "retry": rules.retry_available(row, self._clock())}
        await self._state(key, row["device_id"], row["end_state"], "server", **more)

    async def sign_now(self, approval_id: str) -> str:
        """A spoken or typed yes to an approval that needs a signature: nothing is decided; the app opens the
        signing sheet at once (`signature_needed`, with the kind of key the signing policy asks for its class,
        `money` or `send`, now). The kind."""
        row = await self._row(_parse(approval_id))
        async with self._pool.connection() as conn:
            money = (await self._action(conn, row["kind"], row["payload"])).face_id
            policy = await signing_policy.current(conn, self._clock())
        required = policy.required("money" if money else "send")
        _log.info("approval_signature_needed", approval_id=approval_id, kind=row["kind"], required=required)
        await self._state(row["id"], row["device_id"], "signature_needed", "server", required=required)
        return required

    async def retry(self, approval_id: str) -> dict[str, Any]:
        """The one Retry of a failed action, with the yes already given: only when the failure proves nothing
        happened (`not_done`, `auth`), once, while the approval is unexpired, and while the action is still
        the one approved (its hash). An outcome nobody knows is read back instead (`settle`), never run again.
        Raises `approval_decided` (nothing to retry, or retried already) or `approval_expired`."""
        key = _parse(approval_id)
        now = self._clock()
        async with self._pool.connection() as conn, conn.transaction():
            row = await self._row(key, conn)
            if row["end_state"] == "failed" and row["failure_code"] == "outcome_unknown":
                unknown = True
            else:
                unknown = False
                if row["end_state"] != "failed" or row["failure_code"] not in rules.RETRYABLE:
                    raise PisaError(
                        "approval_decided",
                        f"This approval can't be retried: it is {row['end_state'] or row['status']}.",
                        "Nothing to do; ask pisa again for a new one",
                    )
                if row["retried_at"] is not None:
                    raise PisaError(
                        "approval_decided",
                        "This approval was retried already.",
                        "Ask pisa again for a new one",
                    )
                if row["expires_at"] <= now:
                    raise PisaError(
                        "approval_expired", "This approval expired: it can't be retried.", "Ask pisa again"
                    )
                action = await self._action(conn, row["kind"], row["payload"])
                if row["action_hash"] and action.hash != row["action_hash"]:
                    raise PisaError("approval_changed", *REFUSED["approval_changed"])
                # the yes counts under the policy now, not the one it was given under (PK-2)
                required = await self._required(conn, action.face_id, now)
                decided = await (
                    await conn.execute("SELECT decided_key_kind FROM approvals WHERE id = %s", (key,))
                ).fetchone()
                if not signing.at_least((decided[0] if decided else None) or "device", required):
                    _log.info(
                        "approval_refused",
                        approval_id=approval_id,
                        why="retry below policy",
                        required=required,
                    )
                    raise signing_policy.kind_required(required)
                await conn.execute(
                    "UPDATE approvals SET status = 'approved', retried_at = %s, end_state = NULL, "
                    "failure_code = NULL, result = NULL WHERE id = %s",
                    (now, key),
                )
        if unknown:
            return await self.settle(approval_id)
        _log.info("approval_retried", approval_id=approval_id, kind=row["kind"])
        await self._run(key, row)
        return await self.get(approval_id)

    async def settle(self, approval_id: str) -> dict[str, Any]:
        """An action whose outcome nobody knows (`outcome_unknown`), read back from the provider (the draft
        and its sent state, the event): `done` when it happened, `handed_over` when the user finishes it in
        the provider's own app, else still `failed` with what to check. Never runs it again. The approval as
        it is now."""
        key = _parse(approval_id)
        row = await self._row(key)
        settle = self._settle.get(row["kind"])
        if row["failure_code"] != "outcome_unknown" or settle is None:
            return await self._seen(row)
        lang = "en-US" if row["lang"] == "en-US" else "it-IT"
        try:
            found, said = await settle(dict(row["payload"]), lang)
        except Exception as exc:  # the read-back failed: still unknown, and the user is told as before
            _log.warning("approval_settle_failed", approval_id=approval_id, cause=exc.__class__.__name__)
            return await self._seen(row)
        _log.info("approval_settled", approval_id=approval_id, kind=row["kind"], found=found)
        async with self._pool.connection() as conn:
            if found == "done":
                await conn.execute(
                    "UPDATE approvals SET status = 'done', end_state = 'done', failure_code = NULL, "
                    "result = %s WHERE id = %s AND failure_code = 'outcome_unknown'",
                    (said, key),
                )
            elif found == "handed_over":
                await conn.execute(
                    "UPDATE approvals SET end_state = 'handed_over', failure_code = NULL, result = %s "
                    "WHERE id = %s AND failure_code = 'outcome_unknown'",
                    (said, key),
                )
            else:
                await conn.execute(
                    "UPDATE approvals SET result = %s WHERE id = %s AND failure_code = 'outcome_unknown'",
                    (said, key),
                )
        if found != "unknown":
            await self._ended(key)
        return await self.get(approval_id)

    async def _read_back(self, key: uuid.UUID, row: dict[str, Any], outcome: Outcome) -> yescard.Verified:
        """After acting, the provider's own state: `verified` only when it confirms the act (a
        kind with no read-back, or a read-back that fails, is `not_verified`)."""
        verify = self._verify.get(row["kind"])
        try:
            confirmed = verify is not None and await verify(dict(row["payload"]), outcome)
        except Exception as exc:  # the act ran; only its confirmation is missing
            _log.warning("approval_read_back_failed", approval_id=str(key), cause=exc.__class__.__name__)
            confirmed = False
        return "verified" if confirmed else "not_verified"

    # --- the card read out, the spoken yes ------------------------------------------------------------------

    async def read_out(
        self, ids: Sequence[str], *, said: str = "", renew: bool = True, at: datetime | None = None
    ) -> None:
        """Pisa read these cards out: the read-out ends when `said` has been said aloud (14 characters a
        second from now, or `at`: the talk's own moment). A spoken yes counts within 10 s of its end. `renew`:
        a fresh question from Pisa gives a spoken yes its 120 s again; `renew` False never does."""
        if not ids:
            return
        end = at or self._clock() + yescard.spoken_for(said)
        until = "%s" if renew else "coalesce(voice_until, %s)"
        async with self._pool.connection() as conn:
            await conn.execute(
                f"UPDATE approvals SET read_out_at = %s, voice_until = {until} "  # noqa: S608
                "WHERE id = ANY(%s) AND status = 'pending'",
                (end, end + yescard.VOICE_TTL, [_parse(i) for i in ids]),
            )

    def heard(self, row: dict[str, Any], said_at: datetime | None = None) -> yescard.VoiceYes:
        """A spoken yes to this pending row, said now (or at `said_at`): ok, late (Pisa reads it again), or
        over."""
        return yescard.voice_yes(
            said_at or self._clock(), read_out_at=row["read_out_at"], until=row["voice_until"],
            created_at=row["created_at"],
        )  # fmt: skip

    async def tell(self, device_id: uuid.UUID, approval: dict[str, Any]) -> None:
        """The outcome of an answer given on the phone, as an `info` notify (spoken in companion mode): what
        was done, why it failed, or that nothing will be done."""
        row = await self._row(_parse(approval["id"]))
        text = rules.outcome_sentence(approval["status"], approval["result"], row["lang"])
        if text is None:
            return
        async with self._pool.connection() as conn:
            await enqueue(
                conn, kind="info", text=text, lang=row["lang"], now=self._clock(), timezone=self._owner.tz,
                device_id=device_id, respect_quiet=False, path="approval.outcome",
            )  # fmt: skip

    # --- undo ---------------------------------------------------------------------------------------------

    def _undoable(self, row: dict[str, Any], now: datetime) -> Callable[[dict[str, Any]], Awaitable[str]]:
        """The undo of this row as it is now, or why there is none: 400 not an undoable change, 409 undone
        already, 409 `approval_expired` after its 24 hours."""
        undo = self._undo.get(row["kind"])
        if undo is None or row["status"] != "done" or row["undo"] is None:
            raise PisaError(
                "validation_failed",
                "Only a calendar change Pisa made can be undone; this one can't."
                if undo is None
                else f"This approval is {row['status']}: there is nothing to undo.",
                "Change it by asking Pisa",
            )
        if row["undone_at"] is not None:
            raise PisaError("approval_decided", "This change was already undone.", "Nothing to do")
        if row["undo_until"] is None or row["undo_until"] <= now:
            raise PisaError(
                "approval_expired",
                "The 24 hours to undo this change are over.",
                "Ask Pisa to change it back",
            )
        return undo

    async def _undo_subject(
        self, conn: AsyncConnection, row: dict[str, Any], device_id: uuid.UUID
    ) -> dict[str, str]:
        """What the phone signs to take this approval back (contract 2.10, `pisa-undo/1`), less the policy's
        lines, the nonce and the time: this install, the device asking, the undo's interrupt and the
        approval's digest, its class (`money` or `send`, as its approve) and the policy it was decided under
        (`decided`, `device` when none was recorded): an approval signed under a stricter policy is taken
        back with a key of at least that kind, so the row's constraint (0047) holds."""
        signed = await self.signed(conn, row)
        money = (await self._action(conn, row["kind"], row["payload"])).face_id
        return {
            "server": await server_id(conn),
            "device": str(device_id),
            "approval_id": str(row["id"]),
            "interrupt_id": approval_sign.undo_interrupt_id_for(str(row["id"])),
            "digest": signed["digest"],
            "class": "money" if money else "send",
            "decided": await self._decided_policy(conn, row["id"]),
        }

    async def _decided_policy(self, conn: AsyncConnection, key: uuid.UUID) -> signing.Kind:
        found = await (
            await conn.execute("SELECT decided_policy FROM approvals WHERE id = %s", (key,))
        ).fetchone()
        return "device" if found is None or found[0] is None else found[0]  # type: ignore[no-any-return]

    async def _undo_required(self, conn: AsyncConnection, row: dict[str, Any], now: datetime) -> signing.Kind:
        """The kind an undo of this row asks now: its class's under the policy in force, and at least the
        policy its yes was decided under."""
        money = (await self._action(conn, row["kind"], row["payload"])).face_id
        decided = await self._decided_policy(conn, row["id"])
        return signing.strongest([await self._required(conn, money, now), decided])

    async def undo_subject(self, approval_id: str, interrupt_id: str, device_id: uuid.UUID) -> dict[str, str]:
        """The subject of an `undo` challenge (contract 2.10) for `device_id`: 400 when the interrupt is not
        `undo-<approval_id>` or the approval can't be undone, 404 unknown, 409 undone already or its 24 hours
        over (no challenge is issued for an undo that can't run)."""
        if interrupt_id != approval_sign.undo_interrupt_id_for(approval_id.lower()):
            raise PisaError(
                "validation_failed", "The interrupt_id is not this approval's undo.", "Check the request"
            )
        row = await self._row(_parse(approval_id))
        self._undoable(row, self._clock())
        async with self._pool.connection() as conn:
            return await self._undo_subject(conn, row, device_id)

    async def undo(
        self,
        approval_id: str,
        *,
        device: uuid.UUID | None,
        signature: dict[str, Any] | None = None,
        verify: Callable[[dict[str, str], str, str, str], Awaitable[str]] | None = None,
    ) -> dict[str, Any]:
        """Restore what a calendar approval changed, within its 24 hours (once). Contract 2.10 (A1): an undo
        asks the kind the signing policy asks for its approval's class (`send` or `money`), and at least the
        policy the approval was decided under. Unsigned (no `signature`), it runs only when that is `device`
        (recorded `undone_auth` `device`); above it 403 `signature_kind_required` with `required`, whoever
        asks: a key held is no key proved. Signed (`signature`: `ApprovalUndoIn`, from `device`), checked in
        this order before anything is undone: the row as it is now (404, 400, 409 undone, 409
        `approval_expired` after the window), the digest the phone showed when sent (409 `approval_changed`),
        then `verify(subject, nonce, signature, key id)` (`PhoneKeys.verify_undo`: the nonce spent at the
        first try, the challenge in time, issued to this device for this approval's undo and digest, a key of
        this device, the policy version in force, a kind at least the one asked), then once more in the undo's
        transaction (the row, and the kind against the policy now). Recorded `signed` with the key's kind."""
        key = _parse(approval_id)
        key_kind: signing.Kind | None = None
        if signature is not None:
            if device is None or verify is None:
                raise PisaError("validation_failed", "A signed undo needs the device that signs.", "")
            row = await self._row(key)
            self._undoable(row, self._clock())
            async with self._pool.connection() as conn:
                subject = await self._undo_subject(conn, row, device)
            shown = signature.get("digest")
            if shown is not None and shown != subject["digest"]:
                _log.info("approval_undo_refused", approval_id=approval_id, why="changed after it was shown")
                raise PisaError("approval_changed", *REFUSED["approval_changed"])
            verified = await verify(
                subject, str(signature["nonce"]), str(signature["signature"]), str(signature["keyId"])
            )
            if verified not in signing.RANK:  # never: `verify` returns the kind it checked
                raise PisaError("internal", "The signing key has no kind.", "")
            key_kind = signing.KINDS[signing.rank(verified)]
        now = self._clock()
        async with self._pool.connection() as conn, conn.transaction():
            row = await self._row(key, conn)
            undo = self._undoable(row, now)
            required = await self._undo_required(conn, row, now)
            if not signing.at_least(key_kind or "device", required):
                # an unsigned undo counts only at `device`; a signature checked under a policy changed since
                _log.info(
                    "approval_undo_refused", approval_id=approval_id, required=required, signed=bool(key_kind)
                )
                raise signing_policy.kind_required(required)
            await conn.execute(
                "UPDATE approvals SET undone_at = %s, undone_auth = %s, undone_key_kind = %s WHERE id = %s",
                (now, "signed" if key_kind else "device", key_kind or "device", key),
            )
        try:
            result = await undo(dict(row["undo"]))
        except Exception as exc:
            async with self._pool.connection() as conn:  # not undone: it may be tried again in time
                await conn.execute(
                    "UPDATE approvals SET undone_at = NULL, undone_auth = NULL, undone_key_kind = NULL "
                    "WHERE id = %s",
                    (key,),
                )
            _log.warning("approval_undo_failed", approval_id=approval_id, cause=exc.__class__.__name__)
            if isinstance(exc, PisaError):
                raise
            raise PisaError(
                "internal", "Pisa couldn't undo it.", "Try again, or change it by asking Pisa"
            ) from None
        async with self._pool.connection() as conn:
            await conn.execute("UPDATE approvals SET result = %s WHERE id = %s", (result, key))
        _log.info("approval_undone", approval_id=approval_id, kind=row["kind"], signed=bool(key_kind))
        return await self.get(approval_id)

    # --- every minute -------------------------------------------------------------------------------------

    async def lapsing(self) -> int:
        """A proposal asked of a device and still waiting LAPSE_NOTICE_BEFORE_S before its end is
        said once more (`speak: approval_lapsing`: by Pisa's voice in a talk, or a talk Pisa asks to open;
        else a notice). Once per approval."""
        now = self._clock()
        until = now + timedelta(seconds=rules.LAPSE_NOTICE_BEFORE_S)
        async with self._pool.connection() as conn, conn.transaction():
            rows = await (
                await conn.execute(
                    "UPDATE approvals SET lapse_noticed_at = %s WHERE status = 'pending' "
                    "AND device_id IS NOT NULL AND lapse_noticed_at IS NULL AND expires_at > %s "
                    "AND expires_at <= %s "
                    "RETURNING summary, lang, device_id",
                    (now, now, until),
                )
            ).fetchall()
            for summary, lang, device_id in rows:
                await enqueue(
                    conn, kind="info", text=rules.lapsing(summary, lang), lang=lang, now=now,
                    timezone=self._owner.tz, device_id=device_id, speak="approval_lapsing",
                    path="approval.lapsing",
                )  # fmt: skip
        return len(rows)

    async def expire(self) -> int:
        """Unanswered for 10 minutes: expired. Approved but never finished (the process stopped while it
        ran): failed, saying so: the user checks the calendar or the email."""
        now = self._clock()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE approvals SET status = 'expired' WHERE status = 'pending' AND expires_at <= %s "
                "RETURNING id, device_id, kind, payload",
                (now,),
            )
            lapsed = await cur.fetchall()
            stuck = await conn.execute(
                "UPDATE approvals SET status = 'failed', executed_at = %s, end_state = 'failed', "
                "failure_code = 'outcome_unknown', "
                "result = CASE WHEN lang = 'en-US' AND kind = 'email_send' THEN %s "
                "WHEN lang = 'en-US' THEN %s WHEN kind = 'email_send' THEN %s ELSE %s END "
                "WHERE status = 'approved' AND decided_at < %s",
                (
                    now,
                    INTERRUPTED["en-US", "email"],
                    INTERRUPTED["en-US", "calendar"],
                    INTERRUPTED["it-IT", "email"],
                    INTERRUPTED["it-IT", "calendar"],
                    now - rules.EXPIRES_AFTER,
                ),
            )
        if lapsed or stuck.rowcount:
            _log.info("approvals_expired", count=len(lapsed), interrupted=stuck.rowcount)
        for key, device_id, kind, payload in lapsed:
            await self._state(key, device_id, "expired", "server")
            await self._closed_without_running(key, kind, payload, "expired")
        return len(lapsed)

    # --- delivery -----------------------------------------------------------------------------------------

    async def redeliver(self, approval_id: uuid.UUID) -> str | None:
        """An approval the gate held, pushed again at the next breakpoint while it
        is still pending (its expiry unchanged); None when it is no longer pending."""
        row = await self._row(approval_id)
        if row["status"] != "pending":
            return None
        return await self._deliver(row)

    async def _deliver(self, row: dict[str, Any], *, asked: bool = False) -> str:
        async with self._pool.connection() as conn:
            signed = await self.signed(conn, row)
            server = await server_id(conn)
        outgoing = OutgoingApproval(
            str(row["id"]), row["kind"], row["summary"], list(row["details"]), row["requires_biometric"],
            row["expires_at"].isoformat(),
            min(row["undo_minutes"], rules.WIRE_UNDO_MINUTES_MAX) if row["undo_minutes"] else None,
            digest=signed["digest"], recipients_count=len(signed["recipients"]), server=server,
            lang=row["lang"] or "en-US",
        )  # fmt: skip
        async with self._pool.connection() as conn:
            link = (await draft_links(conn, [row])).get(str(row["id"]))
        if link is not None:
            outgoing = dataclasses.replace(outgoing, draft_ref=link[0], gmail_url=link[1])
        live = self._live()
        used: list[str] = []
        async with self._pool.connection() as conn:
            # the approval's push goes through the one gate. Their own words' (the yes
            # they are waiting for) go at once; Pisa's own proposal held in a busy block stays in the app's
            # list (its lapse, if it lapses there, is the neglect report's)
            # made in a turn in reply to their request (`asked`) is their words' too
            name = "approval.asked" if asked or row.get("origin") == "words" else "approval.request"
            verdict = await guardian.gate(
                conn, guardian_rules.Item(outgoing.id, guardian_rules.PATHS[name], row["expires_at"]),
                f"approval:{outgoing.id}", self._clock(), self._owner,
            )  # fmt: skip
            silent = verdict.silent
            if not verdict.released and verdict.decision == "digest":
                # the digest carries notices only, so an
                # approval never waits for it (it would lapse unpushed): shown now, silently
                silent = True
            elif not verdict.released:
                _log.info("approval_held", approval_id=outgoing.id, decision=verdict.decision)
                return "held"
            devices = await (
                await conn.execute(
                    "SELECT d.id, d.apns_token, d.apns_environment, p.app = 'background', "
                    "coalesce(p.companion = 'on' AND p.earbuds = 'connected', false), r.device_id IS NOT "
                    "NULL FROM devices d LEFT JOIN device_presence p ON p.device_id = d.id LEFT JOIN "
                    "device_push_relay r ON r.device_id = d.id WHERE d.revoked_at IS NULL AND (%s::uuid IS "
                    "NULL OR d.id = %s::uuid) ORDER BY d.created_at",
                    (row["device_id"], row["device_id"]),
                )
            ).fetchall()
            sender: PushSender | None = None
            for device_id, token, environment, backgrounded, companion, relay in devices:
                if live is not None and await live.approval(device_id, outgoing):
                    used.append("ws")
                    self._unasked.said(device_id)
                    if companion:  # the phone reads it out now: a spoken yes is timed from that
                        end = self._clock() + yescard.spoken_for(outgoing.summary)
                        await conn.execute(
                            "UPDATE approvals SET read_out_at = %s, voice_until = %s WHERE id = %s "
                            "AND status = 'pending'",
                            (end, end + yescard.VOICE_TTL, row["id"]),
                        )
                    if not backgrounded or companion:
                        continue
                contract = live.contract_of(device_id) if isinstance(live, AppContracts) else None
                if not rules.served(outgoing.kind, contract):  # a card newer than this device's app (2.13)
                    continue
                category = "APPROVAL_BIOMETRIC" if outgoing.requires_biometric else "APPROVAL"
                interruption = "passive" if silent else wrist.APPROVAL_LEVEL
                body = rules.push_body(outgoing.summary, outgoing.details)
                if relay:  # sealed to the device's key: the relay sees no text (CONTRACT-2 §9)
                    outcome = await self._push.send_relay_notice(
                        conn, device_id, approval_notice(outgoing, body),
                        apns={"category": category, "threadId": "approval", "interruption": interruption},
                        collapse_id=outgoing.id,
                    )  # fmt: skip
                    if outcome is not None and outcome.status == "sent":
                        used.append("apns")
                        self._unasked.said(device_id)
                    elif outcome is not None and outcome.status == "failed":
                        _log.warning("push_failed", device_id=str(device_id), cause=outcome.message)
                    continue
                if not token:
                    continue
                sender = sender or await self._push.sender(conn)
                if sender is None:
                    _log.warning("push_not_configured", approval_id=outgoing.id)
                    continue
                # the lock screen shows what the yes does; a signature can't be given from a
                # notification action, so a biometric one only opens the app (or rejects).
                outcome = await sender.send(
                    token, environment, title="Pisa",
                    body=body,
                    thread_id="approval",
                    data={"kind": "approval", "approval_id": outgoing.id, "approval_kind": outgoing.kind,
                          # the kind and how many their yes would notify, never who or what
                          "wrist": wrist.approval_wrist(
                              outgoing.kind, wrist.notified(outgoing.kind, dict(row["payload"])), row["lang"]
                          )},
                    push_id=outgoing.id,  # also the apns-collapse-id: a re-send replaces it
                    category=category,
                    # 10 minutes to answer: time-sensitive; their "never" (or a digest's) passive
                    interruption=interruption,
                )  # fmt: skip
                if outcome.status == "sent":
                    used.append("apns")
                    self._unasked.said(device_id)
                elif outcome.status == "token_invalid":
                    await drop_token(conn, device_id)
                else:
                    _log.warning("push_failed", device_id=str(device_id), cause=outcome.message)
        via = "ws" if "ws" in used else "apns" if "apns" in used else "none"
        _log.info("approval_delivered", approval_id=outgoing.id, via=via)
        return via


async def draft_links(conn: AsyncConnection, rows: list[dict[str, Any]]) -> dict[str, tuple[str, str | None]]:
    """The draft each email approval is for, by approval id: (the draft's id, where it opens in Gmail).
    Only an `email_send` whose draft is still kept has one; the others are absent."""
    wanted: dict[str, uuid.UUID] = {}
    for row in rows:
        draft_id = (row["payload"] or {}).get("draft_id") if row["kind"] == "email_send" else None
        if draft_id:
            try:
                wanted[str(row["id"])] = uuid.UUID(str(draft_id))
            except ValueError:
                continue
    if not wanted:
        return {}
    found = await (
        await conn.execute(
            "SELECT id, gmail_url FROM email_drafts WHERE id = ANY(%s)", (list(set(wanted.values())),)
        )
    ).fetchall()
    urls = {draft_id: url for draft_id, url in found}
    return {
        approval_id: (str(draft_id), urls[draft_id] or None)
        for approval_id, draft_id in wanted.items()
        if draft_id in urls
    }


def approval_notice(outgoing: OutgoingApproval, body: str) -> dict[str, Any]:
    """An approval's push as a `pisa.notice` for the relay's sealed blob: an alert that opens the approval
    (`refs`), with the lock screen's line and Pisa's generic one."""
    lang = outgoing.lang or "en-US"
    return {
        "noticeId": outgoing.id.lower(),
        "kind": "alert",
        "priority": "urgent",
        "lang": lang,
        "text": body[:1000] or "-",
        "refs": [f"approval:{outgoing.id.lower()}"],
        "privacy": "people" if outgoing.kind.startswith("email") else "none",  # who it writes to
        "genericText": notice_rules.generic_text("approval", lang),
    }


def _parse(approval_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(approval_id)
    except ValueError:
        raise PisaError(
            "not_found", f"There is no approval {approval_id[:40]!r}.", "Refresh the Approvals list"
        ) from None


def _said_why(why: dict[str, Any] | None, kind: str, lang: str) -> dict[str, Any] | None:
    """An approval's "perché": the move's purpose in their language, else Pisa's line for its kind."""
    if why is None:
        return None
    line = "calendar" if kind.startswith("calendar_") else "email" if kind.startswith("email_") else "other"
    return why | {"purpose": purpose_said(why["purpose"], line, lang)}
