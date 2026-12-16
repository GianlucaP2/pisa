"""The batched calendar approval: a space's new events on ONE card, one yes for them all (spaces design §4).

E1 reviews this module with the approvals. Everything of the batch is here; the approvals service runs it as
any other kind (`calendar_create_batch`), with its digest, its expiry, its one yes and its Retry.

- **The card** (`create_events(space_id, events)`): 1 to `MAX_EVENTS` events, each with the fields of
  `create_event` (title, start, end or duration, place, calendar) and the space's `item_id`, each checked as
  `create_event` checks one (`ActionsService.event_draft`). The payload is the canonical list of the N
  drafts, in order, each the exact Google body its create will send (`drafts`), with the space's id: the
  approval's digest covers every one, so one signature covers them all. Nothing is written before the yes.
  Each event's line shows its place, calendar (when it isn't his main one), title and time, the title cut
  first when the line is too long; the lines naming outside text keep their room, and the events past the
  rest are counted on the last event line.
- **The whole card**: more than `SPOKEN_MAX` events, or a card made after outside text (`after_outside`), is
  approved only on the card itself: a spoken yes or a notification's yes is refused (`CARD_ONLY`), the card
  waits.
- **The space**: the space must exist and each event's `item_id` be an item of its schedule blocks, else
  `validation_failed` (400).
- **Offered from 2.13**: `create_events` is offered only to a turn whose own device speaks contract 2.13 or
  later (`Presenter.speaks`, in the turn); the card is never listed, read, sent nor pushed to a client below
  2.13.
- **The floor**: the card is an approval of class `send`, the class of `create_event`'s own card (the
  approval class's floor): the signing policy asks the same kind of key for both, and never a lower one
  (`OP_FLOORS` names no device op of a calendar write). It never acts on words alone: always a card.
- **A changed draft voids the card**: the yes is bound to the digest stored with the card, so a draft changed
  under it voids the yes and nothing runs; a change to the space's drafts after the card was shown
  (`draft_changed`), or a new card for the same space, supersedes it. A new card is needed, never a partial
  yes.
- **After the yes**: each event is created in order, with its own idempotency key (its Google id, chosen
  here: a create retried after a lost answer finds it, never makes a second one). Each result is reported as
  it comes, `report(space_id, item_id, "created" | "failed", event_id)`, which the space's schedule block
  takes (`SpaceService.event_reported`). A failure doesn't undo the others and is said; if every one failed,
  the card fails with Retry.
- **An unclear create is unclear, never "failed"** (as `create_event`'s own): an insert with no clear answer
  whose read-back by its id fails too may have happened. Its own approval is kept, `failed` with
  `outcome_unknown` and its pisa id (`ApprovalsService.done_part(unknown=True)`), the space is told nothing
  and it is said as unclear. A later card for the same space item with the same act (calendar and body)
  keeps that id and reads the event back by it first: found, it is not made again; a changed draft gets a new
  id, and the unclear one stays unclear. A card whose events are all unclear or failed, one unclear at
  least, ends `outcome_unknown`; so does one whose run broke after some creates. Either is read back
  (`settle`), never run again: each event found gets its own approval and Undo.
- **Undo is per event**: each event created is its own `calendar_create` approval, done under the card's
  yes, with its own Undo (`ApprovalsService.done_part`, the existing undo record). The card itself has none
  and advertises none (no `undo_minutes`); an undone event reads `undone` on the card.
- Logs carry ids and counts only, never a title, a time or a place.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from psycopg_pool import AsyncConnectionPool

from pisa.brain.untrusted import carried_lines, carried_now, current
from pisa.connectors.google.errors import ConnectorError
from pisa.domain import actions as rules
from pisa.domain import approvals as approval_rules
from pisa.domain import decisions, provenance, results, yescard
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.logging import get_logger
from pisa.ports.actions import CalendarWriter
from pisa.services.actions import OUTSIDE_TAG, ActionsService
from pisa.services.approvals import ApprovalsService, Outcome, Settled, Unclear
from pisa.services.conversation import turn_device

KIND: approval_rules.Kind = "calendar_create_batch"
MAX_EVENTS = 12
SPACE_ID_MAX = 100
ITEM_ID_MAX = 100
DETAIL_LINES = approval_rules.DETAILS_MAX_LINES  # the card's details: past them, one line says how many more
# what the space is told; an unclear event, nothing (its item unchanged)
Status = Literal["created", "failed"]
# `refused`: Google clearly refused it (a 4xx); `failed`: not there, with no clear refusal (a 5xx, none
# read back)
Made = Literal["created", "refused", "failed", "unclear"]
Report = Callable[[str, str, Status, str | None], Awaitable[None]]  # (space_id, item_id, status, event_id)
# the space as stored: its head and its blocks (`SpaceService.stored`; raises `not_found` when there is none)
Stored = Callable[[str], Awaitable[tuple[dict[str, Any], list[Any]]]]
_log = get_logger("pisa.calendar_batch")

# the refusals of a space or an item that isn't there (model-read)
NO_SPACE = "I can't find this space; it may have been deleted. Open Spaces to see yours."
NO_ITEM = "I can't find these items in the space; they may have been removed: {items}."
# a voice yes or a notification yes counts for at most this many events, none read from outside text; past
# it, or after outside text, only the card approves (he sees every event there)
SPOKEN_MAX = 7
CARD_ONLY = {
    "it-IT": "Questi eventi si approvano solo dalla scheda: aprila in pisa. Non ho fatto niente.",
    "en-US": "These events are approved only on their card: open it in pisa. Nothing was done.",
}
# the card, the result and the refusals
_WORDS = {
    "it-IT": {
        "ask_one": "Aggiungo 1 evento al calendario?",
        "ask": "Aggiungo {n} eventi al calendario?",
        "line": "«{title}»: {when}",
        "more": "e altri {n}",
        "all_one": "Aggiunto 1 evento al calendario.",
        "all": "Aggiunti {n} eventi al calendario.",
        "some": "Aggiunti {n} eventi su {of} al calendario.",
        "some_one": "Aggiunto 1 evento su {of} al calendario.",
        "missed": "Non aggiunto: {titles}.",
        "none": "Nessun evento aggiunto: Google li ha rifiutati.",
        "none_unclear": "Nessun evento aggiunto al calendario. Controlla prima di riprovare, così non li "
        "aggiungo due volte.",
        "changed": "Gli eventi sono cambiati dopo questa scheda: non ho fatto niente.",
        "unclear_one": "Non sono sicuro che «{title}» sia stato aggiunto al calendario. Controlla prima di "
        "riprovare, così non lo aggiungo due volte.",
        "unclear": "Non sono sicuro che questi siano stati aggiunti al calendario: {titles}. Controlla prima "
        "di riprovare, così non li aggiungo due volte.",
    },
    "en-US": {
        "ask_one": "Add 1 event to the calendar?",
        "ask": "Add {n} events to the calendar?",
        "line": "«{title}»: {when}",
        "more": "and {n} more",
        "all_one": "Added 1 event to the calendar.",
        "all": "Added {n} events to the calendar.",
        "some": "Added {n} of {of} events to the calendar.",
        "some_one": "Added 1 of {of} events to the calendar.",
        "missed": "Not added: {titles}.",
        "none": "No event added: Google refused them.",
        "none_unclear": "No event was added to your calendar. Check before trying again, so I don't add them "
        "twice.",
        "changed": "The events changed after this card: nothing was done.",
        "unclear_one": "I'm not sure “{title}” was added to your calendar. Check before trying again, so I "
        "don't add it twice.",
        "unclear": "I'm not sure these were added to your calendar: {titles}. Check before trying again, so "
        "I don't add them twice.",
    },
}


def _w(lang: str, key: str, **values: Any) -> str:
    return _WORDS["en-US" if lang == "en-US" else "it-IT"][key].format(**values)


def _line(checked: dict[str, Any], lang: str, tz: str) -> str:
    """An event's line on the card: its place, its calendar when it isn't his main one, then its title and
    time. A line past the card's limit cuts the title alone: the place, the calendar and the time stay."""
    when = rules.when_text(checked["begin"], checked["end"], lang, tz)
    head = []
    if checked["place"]:
        head.append(f"{rules.word(lang, 'where')}: {checked['place']}")
    if not checked["main"]:
        head.append(f"{rules.word(lang, 'calendar')}: {checked['calendar_name']}")
    lead = " ".join("; ".join([*head, ""]).split()) + " " if head else ""
    title = " ".join(str(checked["title"]).split())
    room = approval_rules.DETAIL_MAX - len(lead) - len(_w(lang, "line", title="", when=when))
    if len(title) > room:
        title = approval_rules.fit(title, max(room, 1))
    return lead + _w(lang, "line", title=title, when=when)


def card_only(payload: dict[str, Any], lang: str) -> str | None:
    """The refusal of a voice or a notification yes to this card, or None when one counts."""
    if len(payload.get("drafts") or []) > SPOKEN_MAX or payload.get("after_outside"):
        return CARD_ONLY["en-US" if lang == "en-US" else "it-IT"]
    return None


def _act(draft: dict[str, Any]) -> dict[str, Any]:
    """An event's act (its calendar and its Google body, without its own ids): the same act keeps its id."""
    return approval_rules.act_of({"calendar_id": draft.get("calendar_id"), "body": draft.get("body")})


def _tag(approval_id: uuid.UUID) -> dict[str, str]:
    """The private properties every event pisa creates carries: its own approval's id (as `create_event`)."""
    return {"pisa": "1", "pisa_action": str(approval_id)}


def _said(
    drafts: list[dict[str, Any]], created: list[str], lang: str, unclear: list[str] | None = None
) -> str:
    n, of, unclear = len(created), len(drafts), unclear or []
    if n == of:
        return _w(lang, "all_one" if n == 1 else "all", n=n)
    parts = [_w(lang, "some_one" if n == 1 else "some", n=n, of=of)] if n else []
    if missed := [f"«{d['title']}»" for d in drafts if d["item_id"] not in created + unclear]:
        parts.append(_w(lang, "missed", titles=", ".join(missed)))
    if unsure := [d["title"] for d in drafts if d["item_id"] in unclear]:
        quoted = ", ".join(f"“{t}”" if lang == "en-US" else f"«{t}»" for t in unsure)
        one = len(unsure) == 1
        parts.append(_w(lang, "unclear_one" if one else "unclear", title=unsure[0], titles=quoted))
    return " ".join(parts)


class CalendarBatch:
    """`report`: where each event's outcome goes (the space's schedule block); None reports nothing."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        approvals: ApprovalsService,
        actions: ActionsService,
        *,
        owner: Owner,
        calendar: Callable[[], CalendarWriter],
        after_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._pool = pool
        self._approvals = approvals
        self._actions = actions
        self._owner = owner
        self._calendar = calendar
        self._after_change = after_change
        self.report: Report | None = None  # the runtime sets it: the space's own (`SpaceService`)
        self.stored: Stored | None = None  # the runtime sets it: the space as stored (`SpaceService`)
        approvals.register(
            KIND, self._run, verify=self._read_back, settle=self._settle, detail=self._events,
            card_only=card_only,
        )  # fmt: skip

    # --- the card -----------------------------------------------------------------------------------------

    async def create_events(self, space_id: str, events: list[dict[str, Any]]) -> str:
        """One card for the space's new events (the module's docstring): a `needs_yes` result, never done."""
        if not isinstance(space_id, str) or not space_id.strip() or len(space_id) > SPACE_ID_MAX:
            raise PisaError("validation_failed", "The space's id is missing.", "Name the space")
        if not 1 <= len(events) <= MAX_EVENTS:
            raise PisaError(
                "validation_failed", f"One card holds 1 to {MAX_EVENTS} events, not {len(events)}.",
                "Split them into cards of at most 12",
            )  # fmt: skip
        items = [str(e.get("item_id") or "").strip() for e in events]
        if any(not i or len(i) > ITEM_ID_MAX for i in items) or len(set(items)) != len(items):
            raise PisaError("validation_failed", "Each event needs its own item_id from the space.", "")
        lang = await self._owner.lang(self._pool)
        await self._in_schedule(space_id.strip(), items)
        unclear = await self._unclear(space_id.strip(), items)
        outside = bool(current().outside() or carried_now())
        card_id = uuid.uuid4()
        drafts: list[dict[str, Any]] = []
        lines: list[str] = []
        for item_id, event in zip(items, events, strict=True):
            try:
                checked = await self._actions.event_draft(
                    str(event.get("title") or ""), str(event.get("start") or ""), event.get("end"),
                    event.get("duration_min"), event.get("place"), event.get("calendar"),
                )  # fmt: skip
            except PisaError as err:  # which event: the model fixes that one (its message is a sentence)
                which = f"{item_id}: {err.message}"
                raise PisaError(err.code, which, err.action) from None
            tz = self._owner.tz
            body: dict[str, Any] = {
                "summary": checked["title"],
                "start": {"dateTime": checked["begin"].isoformat(), "timeZone": tz},
                "end": {"dateTime": checked["end"].isoformat(), "timeZone": tz},
            }
            if checked["place"]:
                body["location"] = checked["place"]
            # the event's own approval, and its Google id: its idempotency key; an earlier card's unclear one
            # for the same item keeps its id only for the same act (read back by it first: never made twice);
            # a changed one gets a new id, and the unclear one stays unclear
            earlier = unclear.get(item_id)
            same = earlier is not None and _act(earlier[1]) == _act(
                {"calendar_id": checked["calendar_id"], "body": body}
            )
            own = earlier[0] if same and earlier is not None else uuid.uuid4()
            body = {
                "id": own.hex,
                **body,
                "extendedProperties": {"private": _tag(own) | ({OUTSIDE_TAG: "1"} if outside else {})},
            }
            drafts.append({
                "item_id": item_id, "approval_id": str(own), "calendar_id": checked["calendar_id"],
                "title": checked["title"], "when": rules.at_text(checked["begin"], lang, tz), "body": body,
            })  # fmt: skip
            lines.append(_line(checked, lang, tz))
        # the lines naming outside text (`approvals.create` adds them) keep their room; the events fill the
        # rest, the last line counting those left out
        room = max(1, DETAIL_LINES - len(carried_lines(lang)))
        if len(lines) > room:
            lines = [*lines[: room - 1], _w(lang, "more", n=len(lines) - room + 1)]
        payload: dict[str, Any] = {
            "space_id": space_id.strip(), "lang": lang, "send_updates": "none", "approval_id": str(card_id),
            "drafts": drafts,
        }  # fmt: skip
        if outside:
            payload["after_outside"] = True
        await self.draft_changed(space_id.strip())  # an earlier card for this space is never answered now
        ask = _w(lang, "ask_one" if len(drafts) == 1 else "ask", n=len(drafts))
        view = await self._approvals.create(
            KIND, ask, lines, payload, device_id=turn_device(), lang=lang, approval_id=card_id,
            origin="held" if outside else "proposal", asked=True,
        )  # fmt: skip
        _log.info("calendar_batch_asked", approval_id=view["id"], events=len(drafts))
        decisions.note_if_collecting(
            "propose", "create_events", decisions.provenance(said=False, outside=outside), ref=view["id"]
        )
        ident = results.short(view["id"])
        if view["status"] != "pending":
            return results.error(
                f"{ident} {view['status']}: {view['result'] or ''}", "Say so once; ask nothing."
            )
        return results.needs_yes(
            ident, f"{ident} proposed, NOT done: {ask}", ask=ask, biometric=view["requires_biometric"],
            reason="new events in the calendar: one card for them all",
        )  # fmt: skip

    async def _in_schedule(self, space_id: str, items: list[str]) -> None:
        """The space exists and each item is one of its schedule blocks' items, else `validation_failed`."""
        if self.stored is None:
            raise PisaError("validation_failed", NO_SPACE, "")
        try:
            _, blocks = await self.stored(space_id)
        except PisaError as err:
            if err.code != "not_found":
                raise
            raise PisaError("validation_failed", NO_SPACE, "Name one of his spaces") from None
        known = {
            str(i.get("item_id"))
            for b in blocks if b.body.get("type") == "schedule"
            for i in b.body.get("items") or [] if isinstance(i, dict)
        }  # fmt: skip
        if unknown := [i for i in items if i not in known]:
            raise PisaError(
                "validation_failed", NO_ITEM.format(items=", ".join(unknown)), "Use the space's item_ids"
            )

    async def _unclear(self, space_id: str, items: list[str]) -> dict[str, tuple[uuid.UUID, dict[str, Any]]]:
        """Each item's event an earlier card of this space left unclear (its own approval, `outcome_unknown`),
        by item: its id, which the new card keeps for the same act, and its payload."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT DISTINCT ON (c.payload->>'item_id') c.payload->>'item_id', c.id, c.payload "
                    "FROM approvals c "
                    "JOIN approvals p ON p.id::text = c.payload->>'batch' WHERE c.kind = 'calendar_create' "
                    "AND c.status = 'failed' AND c.failure_code = 'outcome_unknown' AND p.kind = %s "
                    "AND p.payload->>'space_id' = %s AND c.payload->>'item_id' = ANY(%s) "
                    "ORDER BY c.payload->>'item_id', c.executed_at DESC",
                    (KIND, space_id, items),
                )
            ).fetchall()
        return {str(item): (own, payload) for item, own, payload in rows}

    async def draft_changed(self, space_id: str) -> int:
        """The space's drafts changed after its card was shown: the card still waiting is voided (`replaced`);
        how many were."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id, lang FROM approvals WHERE kind = %s AND status = 'pending' "
                    "AND payload->>'space_id' = %s",
                    (KIND, space_id),
                )
            ).fetchall()
        for approval_id, lang in rows:
            await self._approvals.supersede(str(approval_id), _w(lang, "changed"))
        if rows:
            _log.info("calendar_batch_voided", voided=len(rows))
        return len(rows)

    # --- after the yes --------------------------------------------------------------------------------------

    async def _create(self, draft: dict[str, Any], again: bool) -> tuple[Made, dict[str, Any] | None]:
        """The event as Google made it (`created`), `refused` when Google clearly refused it, `failed` when it
        isn't there with no clear refusal, `unclear` when nobody knows. A failed answer is read back by the
        event's id: Google may have made it (a lost answer, a create run again); `again`, an earlier card left
        it unclear: read back by its id first."""
        writer, body = self._calendar(), draft["body"]
        if again:
            try:
                live = await writer.event(draft["calendar_id"], body["id"])
            except ConnectorError as exc:
                _log.info("calendar_batch_read_back_failed", status=exc.status)
                return "unclear", None
            if live is not None and live.get("status") != "cancelled":
                return "created", live
        try:
            return "created", await writer.insert(draft["calendar_id"], body, "none")
        except ConnectorError as exc:
            _log.info("calendar_batch_insert_failed", status=exc.status)
            # a clear refusal (4xx but 409, auth) made nothing; no answer, a 5xx or a 409 may have
            clear = exc.auth or (exc.status is not None and exc.status < 500 and exc.status != 409)
            try:
                live = await writer.event(draft["calendar_id"], body["id"])
            except ConnectorError:
                return ("refused" if clear else "unclear"), None
        if live is not None and live.get("status") != "cancelled":
            return "created", live
        return ("refused" if clear else "failed"), None

    async def _run(self, payload: dict[str, Any]) -> Outcome:
        card_id, lang, drafts = uuid.UUID(payload["approval_id"]), payload["lang"], payload["drafts"]
        space_id = payload["space_id"]
        marks = await self._marks(card_id)
        rows = await self._rows([uuid.UUID(d["approval_id"]) for d in drafts])
        created: list[str] = []
        unclear: list[str] = []
        made: list[dict[str, str]] = []
        refused = 0
        for n, draft in enumerate(drafts):
            mark = marks[n] if n < len(marks) else None
            status, event = await self._create(draft, rows.get(draft["approval_id"]) == "unclear")
            if status == "created" and event is not None:
                event_id = str(event.get("id") or draft["body"]["id"])
                await self._record(card_id, draft, event, event_id, lang, mark)
                created.append(draft["item_id"])
                made.append(
                    {"calendar_id": draft["calendar_id"], "event_id": event_id, "item_id": draft["item_id"]}
                )
                await self._tell(space_id, draft["item_id"], "created", event_id)
            elif status == "unclear":
                await self._record(card_id, draft, {}, draft["body"]["id"], lang, mark, unknown=True)
                unclear.append(draft["item_id"])
            else:
                refused += status == "refused"
                await self._tell(space_id, draft["item_id"], "failed", None)
        _log.info(
            "calendar_batch_ran", approval_id=str(card_id), created=len(created), unclear=len(unclear),
            of=len(drafts),
        )  # fmt: skip
        if not created and unclear:  # it may have happened: read back (`settle`), never run again
            raise Unclear(_said(drafts, created, lang, unclear))
        if not created:  # nothing happened: the card fails, and its Retry runs it again with the same yes
            # "Google refused them" only when each was a clear refusal: a 5xx with nothing read back isn't one
            raise PisaError(
                "provider_error", _w(lang, "none" if refused == len(drafts) else "none_unclear"), ""
            )
        said = _said(drafts, created, lang, unclear)
        return Outcome(said, None, then=self._after_change, receipt={"made": made})

    async def _settle(self, payload: dict[str, Any], lang: str) -> Settled:
        """A card nobody knows the outcome of (its run broke after some creates, or every event unclear),
        read back event by event, never made again: each one found gets its own approval with its Undo (one
        done already stays as it is); one not found was not made; one that can't be read stays unclear."""
        card_id, drafts, space_id = uuid.UUID(payload["approval_id"]), payload["drafts"], payload["space_id"]
        writer = self._calendar()
        marks = await self._marks(card_id)
        rows = await self._rows([uuid.UUID(d["approval_id"]) for d in drafts])
        created: list[str] = []
        unclear: list[str] = []
        for n, draft in enumerate(drafts):
            if rows.get(draft["approval_id"]) in ("created", "undone"):
                created.append(draft["item_id"])
                continue
            try:
                live = await writer.event(draft["calendar_id"], draft["body"]["id"])
            except ConnectorError as exc:
                _log.info("calendar_batch_read_back_failed", status=exc.status)
                await self._record(card_id, draft, {}, draft["body"]["id"], lang, None, unknown=True)
                unclear.append(draft["item_id"])
                continue
            if live is None or live.get("status") == "cancelled":
                await self._tell(space_id, draft["item_id"], "failed", None)
                continue
            event_id = str(live.get("id") or draft["body"]["id"])
            await self._record(card_id, draft, live, event_id, lang, marks[n] if n < len(marks) else None)
            created.append(draft["item_id"])
            await self._tell(space_id, draft["item_id"], "created", event_id)
        _log.info(
            "calendar_batch_settled", approval_id=str(card_id), created=len(created), unclear=len(unclear)
        )
        if created:
            return "done", _said(drafts, created, lang, unclear)
        return "unknown", _said(drafts, created, lang, unclear)

    async def _rows(self, own: list[uuid.UUID]) -> dict[str, Made | Literal["undone"]]:
        """Each event's own approval as it stands, by id: created, undone, or unclear; absent: none."""
        async with self._pool.connection() as conn:
            found = await (
                await conn.execute(
                    "SELECT id, status, failure_code, undone_at IS NOT NULL FROM approvals "
                    "WHERE id = ANY(%s) AND kind = 'calendar_create'",
                    (own,),
                )
            ).fetchall()
        out: dict[str, Made | Literal["undone"]] = {}
        for approval_id, status, code, undone in found:
            if status == "done":
                out[str(approval_id)] = "undone" if undone else "created"
            elif code == "outcome_unknown":
                out[str(approval_id)] = "unclear"
        return out

    async def _tell(self, space_id: str, item_id: str, status: Status, event_id: str | None) -> None:
        if self.report is None:
            return
        try:
            await self.report(space_id, item_id, status, event_id)
        except Exception:  # the events stand; only the space's copy of the outcome is late
            _log.exception("calendar_batch_report_failed")

    async def _marks(self, card_id: uuid.UUID) -> list[dict[str, Any]]:
        """The card's mark for each event (its `drafts` items), which each event's own approval keeps."""
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute("SELECT field_provenance FROM approvals WHERE id = %s", (card_id,))
            ).fetchone()
        entry = ((row[0] if row else None) or {}).get("drafts") or {}
        return list(entry.get("items") or [])

    async def _record(
        self, card_id: uuid.UUID, draft: dict[str, Any], event: dict[str, Any], event_id: str, lang: str,
        mark: dict[str, Any] | None, *, unknown: bool = False,
    ) -> None:  # fmt: skip
        """The event's own approval: done under the card's yes, with its own Undo; `unknown`, kept unclear
        (`outcome_unknown`, no Undo) under its pisa id."""
        own = uuid.UUID(draft["approval_id"])
        payload = {
            "calendar_id": draft["calendar_id"], "body": draft["body"], "title": draft["title"], "lang": lang,
            "when": draft["when"], "send_updates": "none", "approval_id": str(own), "batch": str(card_id),
            "item_id": draft["item_id"],
        }  # fmt: skip
        undo = {"op": "delete", "calendar_id": draft["calendar_id"], "event_id": event_id,
                "title": draft["title"], "lang": lang, "send_updates": "none",
                "updated": event.get("updated"), "etag": event.get("etag")}  # fmt: skip
        title, when = draft["title"], draft["when"]
        own_mark = mark or provenance.mark("pisa")
        marks = provenance.build(
            "calendar_create", payload,
            lambda path, _: provenance.plain(provenance.mark("records") if path.cls == "C" else own_mark),
        )  # fmt: skip
        result = rules.word(lang, "maybe_calendar" if unknown else "created", title=title, when=when)
        await self._approvals.done_part(
            card_id, own, "calendar_create", rules.word(lang, "create", title=title, when=when), [], payload,
            result=result, undo=undo, field_provenance=marks, unknown=unknown,
        )  # fmt: skip

    async def _read_back(self, payload: dict[str, Any], outcome: Outcome) -> bool:
        """Every event made is in the calendar as its draft said (each one's own read-back)."""
        writer = self._calendar()
        drafts = {d["item_id"]: d for d in payload["drafts"]}
        made = (outcome.receipt or {}).get("made") or []
        for one in made:
            draft = drafts[one["item_id"]]
            live = await writer.event(one["calendar_id"], one["event_id"])
            if not yescard.calendar_confirms("calendar_create", {"body": draft["body"]}, live):
                return False
        return bool(made)

    # --- the card's events, as the app shows them ----------------------------------------------------------

    async def _events(self, row: dict[str, Any]) -> dict[str, Any]:
        """`events`: each draft in order, with its outcome once the card ran: `created` (with its own
        approval, which Undo takes, and the event's id), `undone` (taken back by its Undo), `unclear` (with
        its own approval, read back by its id) or `failed`; null before."""
        drafts = list(row["payload"].get("drafts") or [])
        own = [uuid.UUID(d["approval_id"]) for d in drafts]
        rows = await self._rows(own)
        async with self._pool.connection() as conn:
            found = await (
                await conn.execute(
                    "SELECT id, undo->>'event_id' FROM approvals WHERE id = ANY(%s) "
                    "AND kind = 'calendar_create' AND status = 'done'",
                    (own,),
                )
            ).fetchall()
        made = {str(i): e for i, e in found}
        ran = row["status"] in ("done", "failed")
        out = []
        for draft in drafts:
            status = rows.get(draft["approval_id"]) or ("failed" if ran else None)
            kept = status in ("created", "undone", "unclear")
            out.append({
                "item_id": draft["item_id"], "title": draft["title"], "status": status,
                "event_id": made.get(draft["approval_id"]),
                "approval_id": draft["approval_id"] if kept else None,
            })  # fmt: skip
        return {"events": out}
