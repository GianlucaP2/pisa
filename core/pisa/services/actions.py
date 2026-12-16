"""Pisa's actions outside Pisa: calendar changes and email replies.

- **Pisa acts**: a calendar change whose values are in the user's own words this turn, on their own event
  with nobody else to notify, in a turn that read no outside text, is done at once (`act`, origin `words`)
  with Undo for 24 hours, and the device gets `action_done`. Otherwise one yes (`proposal` names who is
  notified; `held` came from outside text or isn't in the user's words), which code hears in their next turn
  (`answer`) or the phone gives. Never a second question after it.

- **Calendar**: `create_event`, `move_event` (keeps the length), `cancel_event`, in the user's own Google
  calendars. The live event is read first: an event the user doesn't organise is refused with that reason,
  an all-day one isn't moved, and the approval names who Google will notify (`sendUpdates` = all when there
  are other attendees). The executor checks the event didn't change since the proposal; after it, the calendar
  is synced again and the day re-planned. Undo (10 minutes): delete what was created, put a moved event back,
  restore a cancelled one.
- **Email**: `draft_reply` saves a Gmail draft in the thread (nothing leaves: no approval) and returns the
  text to read back; `edit_draft` changes the text or the recipients; `send_draft` asks for the approval.
  Recipients come from the thread; one the user names who isn't in it is an outsider (a signed yes). An
  address found only in an email's text is refused: the content of an email never chooses who Pisa writes to.
- Without the Google permission (calendar.events, gmail.compose), each tool says what is missing.
- Logs carry ids and kinds only: never titles, addresses or an email's text.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.utils import formataddr
from typing import Any, NoReturn

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.brain.untrusted import carried_lines, carried_now, code_call, current, data_block
from pisa.connectors.google import oauth
from pisa.connectors.google.drafts_mcp import DRAFTS_URL
from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.mcp import ApprovalRequired, GooglePrompt, PersonAnswer
from pisa.domain import actions as rules
from pisa.domain import decisions, provenance, quarantine, results, wrist, yescard, zone
from pisa.domain.approvals import (
    EXPIRES_AFTER,
    GOOGLE_ASKS,
    TOOL_OF,
    UNANSWERED_KEPT,
    outcome_sentence,
    outward,
)
from pisa.domain.errors import PisaError
from pisa.domain.mail import NEVER_TO_MODEL_LABELS
from pisa.domain.owner import Owner
from pisa.domain.tasks import (
    CLEAR_MARGIN,
    MATCH_THRESHOLD,
    in_small_hours,
    is_short_yes,
    match_score,
    parse_when,
    title_key,
)
from pisa.logging import get_logger
from pisa.ports.actions import CalendarWriter, DraftMail, HeldDraft
from pisa.services import foreign
from pisa.services.approvals import (
    PROVIDER_PROMPT,
    ApprovalsService,
    HandedOn,
    HandOver,
    Outcome,
    Settled,
    Unclear,
)
from pisa.services.conversation import TurnState, current_turn, turn_device
from pisa.services.google import GoogleService
from pisa.services.notifications import enqueue

DEFAULT_EVENT_MIN = 60
EVENT_MAX = timedelta(hours=24)
FIND_EVENTS_DAYS = 14  # move/cancel look at the next two weeks (and what started in the last 12 hours)
FIND_EMAIL_DAYS = 30
CORRECTED = "corrected-proposal"  # the mark a re-made proposal held after outside text carries
WAITING = "NOT sent, waiting for their yes."  # a draft is never "done" before their yes
MAIL_KINDS = frozenset({"email", "email-results"})  # outside text that can ask them for a change
_log = get_logger("pisa.actions")
# Google's own approval prompt for a send (over its MCP server), and the draft opened in Gmail when the send
# can't go through Pisa: the prompt can't be shown, the user says no to it, or it lapses
HANDOFF = {
    "it-IT": "La bozza è nella tua Gmail: aprila e premi Invia.",
    "en-US": "The draft is in your Gmail. Open it and press Send.",
}
DECLINED = {
    "it-IT": "Non inviata: hai detto di no alla richiesta di Google. La bozza resta nella tua Gmail: "
    "aprila e premi Invia, se vuoi.",
    "en-US": "Not sent: you declined Google's request. The draft stays in your Gmail: open it and press Send "
    "if you want to.",
}
LAPSED = {
    "it-IT": "Non inviata: la richiesta di Google è scaduta senza risposta. La bozza resta nella tua Gmail: "
    "aprila e premi Invia, se vuoi.",
    "en-US": "Not sent: Google's request lapsed without an answer. The draft stays in your Gmail: open it "
    "and press Send if you want to.",
}
CANT_SHOW = {  # {url}: where the draft opens in Gmail
    "it-IT": "Non inviata: Pisa non può mostrarti qui la richiesta di Google. La bozza è nella tua Gmail "
    "({url}): aprila e premi Invia.",
    "en-US": "Not sent: Pisa can't show you Google's request here. The draft is in your Gmail ({url}): open "
    "it and press Send.",
}
UNCHECKED = {  # {url}: where the draft opens in Gmail; the read-back before the send failed (no new ask)
    "it-IT": "Non inviata: Pisa non ha potuto verificare che la bozza in Gmail sia quella che hai approvato. "
    "Apri la bozza in Gmail ({url}), controllala e premi Invia.",
    "en-US": "Not sent: Pisa couldn't confirm that the draft in Gmail is the one you approved. Open the "
    "draft in Gmail ({url}), check it and press Send.",
}
READ_AGAIN_S = 1.0  # a read-back that came back without the draft is read once more, after this
GOOGLE_TITLE = {  # when Google's prompt has no title of its own
    "it-IT": "Google chiede: consenti a Pisa di inviare questa email?",
    "en-US": "Google asks: allow Pisa to send this email?",
}
GOOGLE_CHOICES = {
    "it-IT": "Approva: consenti una volta, l'email parte. Rifiuta: non consentire, resta una bozza in Gmail.",
    "en-US": "Approve: allow once, the email goes. Reject: don't allow, it stays a draft in Gmail.",
}
# "annulla" right after Pisa added a task: only a task that new, untouched since (an older one, or one
# changed since, is never taken for "the last change": delete_task names it)
UNDO_TASK_WITHIN = timedelta(minutes=15)


# why a spoken yes left a space's events waiting (model-read)
CARD_ONLY_REASON = "only its card on the phone approves these events: the user sees every one there"


def _waiting(view: dict[str, Any], question: str | None = None, reason: str = "") -> str:
    """One question, the approval's card, then the user's yes acts (on the phone, or said in their next
    message): a `needs_yes` result with the reason and the card's question, never a silent hold."""
    ident, ask = results.short(view["id"]), question or view["summary"]
    why = reason or ("it sends an email: its card on the phone is the one question"
                     if view["kind"] == "email_send" else "it needs the user's yes")  # fmt: skip
    return results.needs_yes(
        ident, f"{ident} proposed, NOT done: {ask}", reason=why, ask=ask, biometric=view["requires_biometric"]
    )


def _state_of(view: dict[str, Any]) -> str:
    """An action asked again, as its approval is now (its latch): still waiting (the card is the question),
    or how it ended (done; failed, with the card's Retry or not; handed over). Never a new question."""
    ident, result = results.short(view["id"]), str(view.get("result") or "")
    if view["status"] == "pending":
        return _waiting(view)
    if view.get("end_state") == "done" or view["status"] == "done":
        return _done(view)
    if view.get("end_state") == "handed_over":
        return results.error(f"{ident} handed over: {result}", f"Say exactly: {result} Ask nothing.")
    if view.get("end_state") == "failed":
        retry = " Its card on the phone offers Retry, with the yes already given." if view.get(
            "retry_available") else ""  # fmt: skip
        return results.error(
            f"{ident} failed: {result}",
            f"Not done: {result} Say it once, in one sentence.{retry} Ask nothing: never a new question "
            "about it.",
        )
    if view["status"] == "approved":  # their yes was given: it runs now
        return results.error(
            f"{ident} approved, running", "It is being done now: ask nothing, say nothing of it."
        )
    return results.error(f"{ident} {view['status']}: nothing was done", "Say so once; ask nothing.")


def _done(view: dict[str, Any], said: str | None = None, stored: dict[str, Any] | None = None) -> str:
    """The user's words were the decision: it is done; Undo for 24 hours. The result carries
    its receipt and the object as stored, read back after the write."""
    ident = results.short(view["id"])
    if view["result"] in GOOGLE_ASKS.values():  # handed on to Google's own prompt, on its card: not sent yet
        return results.error(f"{ident} NOT sent yet: {view['result']}", f"Say exactly: {view['result']}")
    if view["status"] != "done":
        reason = view["result"] or "it failed"
        return results.error(f"{ident} failed: {reason}", f"Not done: {reason}. Say why.")
    if view.get("verified") == "not_verified":  # the provider didn't confirm it: no "fatto"
        return results.done(  # its Undo and the object stay known
            ident,
            f"{ident} NOT verified: {view['result']}",
            stored=stored,
            undo=bool(view["undo_until"]),
            verified=False,
        )
    return results.done(
        ident, f"{ident} done: {said or view['result']}", stored=stored, undo=bool(view["undo_until"])
    )


def _outcome(view: dict[str, Any]) -> str:
    """The decision log's outcome: a done act the read-back didn't confirm is `unverified`, so
    Pisa's later turns never stand a claim on it."""
    return (
        "unverified"
        if view["status"] == "done" and view.get("verified") == "not_verified"
        else view["status"]
    )


def _sentence(result: str, lang: str) -> str:
    """What Pisa says from a result by code (a correction answered without the model): the change made, with
    its Undo, or the one question."""
    try:
        out = json.loads(result)
    except ValueError:
        return result
    if out.get("status") == results.NEEDS_YES:
        return str(out["ask"])
    said = str(out.get("receipt", "")).split(": ", 1)[-1]
    if out.get("status") == results.DONE and out.get("undo"):
        said = f"{said} {rules.word(lang, 'undo_hint')}"
    return said


class ActionsService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        google: GoogleService,
        approvals: ApprovalsService,
        *,
        owner: Owner,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        after_calendar_change: Callable[[], Awaitable[None]] | None = None,
        calendar: Callable[[], CalendarWriter] | None = None,
        mail: Callable[[], DraftMail] | None = None,
        apply_option: Callable[[str, str, str], Awaitable[Any]] | None = None,
        undo_option: Callable[[str], Awaitable[Any]] | None = None,
        autonomy: Callable[..., Awaitable[str]] | None = None,
    ) -> None:
        self._pool = pool
        self._google = google
        self._approvals = approvals
        self._owner = owner
        self._clock = clock
        self.after_calendar_change = after_calendar_change  # sync the calendar, re-plan
        # an option of Pisa's applied after the user's yes to it, and
        # Pisa's plan put back when that change is undone.
        self.apply_option = apply_option
        self.undo_option = undo_option
        # the user's level for a kind → ask | tell | silent
        self.autonomy = autonomy
        # the writers by `PISA_GOOGLE_TRANSPORT` (over MCP a send goes through Google's own prompt)
        self._calendar = calendar or google.calendar_writer
        self._mail = mail or google.drafts
        # each kind's read-back asks the provider whether the act is really there
        # an outcome nobody knows is read back the same way, never run again (`settle`)
        approvals.register("calendar_create", self._do_create, self._undo, self._read_calendar,
                           settle=self._settle_calendar)  # fmt: skip
        approvals.register("calendar_move", self._do_move, self._undo, self._read_calendar,
                           settle=self._settle_calendar)  # fmt: skip
        approvals.register("calendar_cancel", self._do_cancel, self._undo, self._read_cancel,
                           settle=self._settle_calendar)  # fmt: skip
        approvals.register("email_send", self._do_send, verify=self._read_sent, closed=self._send_closed,
                           settle=self._settle_send)  # fmt: skip

    def _small_hours(self) -> bool:
        """Before 05:00: the user's "domani" is today's date."""
        return in_small_hours(self._owner.local(self._clock()))

    def _local(self, text: str) -> datetime:
        moment = datetime.fromisoformat(text)
        return moment if moment.tzinfo else moment.replace(tzinfo=self._owner.zone)

    def _at(self, text: str, what: str) -> datetime:
        """A moment from the user's words: "domani alle 10", "venerdì 21:00", "2026-10-23T10:00"."""
        when, kind = parse_when(
            rules.with_minutes(text), self._owner.day(self._clock()), small_hours=self._small_hours()
        )
        if when is None or kind != "datetime":
            raise PisaError("validation_failed", f'The {what} needs a time too ("domani alle 10").', "")
        return self._local(when)

    # --- calendar: propose --------------------------------------------------------------------------------

    async def create_event(
        self,
        title: str,
        start: str,
        end: str | None = None,
        duration_min: int | None = None,
        place: str | None = None,
        calendar: str | None = None,
        owner_said: str | None = None,
        replaces: str | None = None,
        *,
        grounded_by: str | None = None,
        repeat: rules.Repeat | None = None,
        until: str | None = None,
    ) -> str:
        """`repeat`: every week on its weekday, or every weekday, through Google Calendar's
        RRULE, to `until` (a day) or with no end; a series always waits for their yes.
        `replaces`: the id of the proposal still waiting that this one corrects, even under
        another title ("Call Marco" for "Call con Marco"): it is withdrawn, never left for a later yes.
        `grounded_by` (code only, never the model's): their word on what Pisa prepared ("sì, fatto" after the
        booking Pisa asked about), checked by the handoff tool: that word is the one yes."""
        await self._google.require(oauth.SCOPE_CALENDAR_EVENTS)
        title = rules.clean(title)[:200]
        if not title:
            raise PisaError("validation_failed", "The event needs a title.", "")
        # the place as the title is, one line with no
        # control or format characters, so it can never forge a line of a prompt that lists it
        place = (rules.clean(" ".join(place.split()))[:300] or None) if place else None
        turn = current_turn.get()
        if replaces and turn is not None and turn.corrects and turn.named_events:
            # "no aspetta, intendevo sabato" right after Pisa made the event: the
            # replacement is that event moved, never a second one beside it
            found = await self._find_event(title, None, since=self._clock() - timedelta(hours=12))
            if not isinstance(found, str) and found[1] in turn.named_events:
                return await self.move_event(title, start, known=(found[0], found[1]), owner_said=owner_said)
        begin = self._at(start, "start")
        if end:
            finish = self._end(begin, end)
        else:
            finish = begin + timedelta(minutes=duration_min or DEFAULT_EVENT_MIN)
        if not timedelta(0) < finish - begin <= EVENT_MAX:
            raise PisaError("validation_failed", "The event must end after it starts, within 24 hours.", "")
        if finish <= self._clock():
            # one in progress is real ("resto a casa dalle 12 alle 16", said at 12:37);
            # one already over is a wrong day or time
            raise PisaError("validation_failed", "That start is in the past.", "Say a later time")
        last = None
        if until:  # a day, never a time: its end of day
            clock = until if re.search(r"\d{1,2}[:.]\d{2}", until) else f"{until} 23:59"
            last = self._at(clock, "end of the series").astimezone(self._owner.zone)
        if repeat is not None and repeat not in rules.REPEATS:
            raise PisaError(
                "validation_failed", f"A series repeats weekly or on weekdays, not {repeat!r}.", ""
            )
        try:
            series = rules.rrule(repeat, begin.astimezone(self._owner.zone), last) if repeat else None
        except ValueError as err:
            raise PisaError(
                "validation_failed", f"Not a series: {err}.", "Say another start or end day"
            ) from None
        named = await self._calendar_named(calendar)
        if isinstance(named, str):
            return results.error(f"not done: {named}", named)
        calendar_id, calendar_name = named
        lang = await self._owner.lang(self._pool)
        # The event's id derives from the approval's: a create retried after a lost answer finds it (409).
        approval_id = uuid.uuid4()
        body: dict[str, Any] = {
            "id": approval_id.hex,
            "summary": title,
            "start": {"dateTime": begin.isoformat(), "timeZone": self._owner.tz},
            "end": {"dateTime": finish.isoformat(), "timeZone": self._owner.tz},
            "extendedProperties": {"private": _tag(approval_id)},
        }
        if place:
            body["location"] = place
        repeat_said = ""
        if repeat is not None and series is not None:
            body["recurrence"] = [series]
            repeat_said = rules.repeat_words(repeat, begin.astimezone(self._owner.zone), lang, last)
        details = [
            f"{rules.word(lang, 'calendar')}: {calendar_name}",
            f"{rules.word(lang, 'when')}: {rules.when_text(begin, finish, lang, self._owner.tz)}",
            *([f"{rules.word(lang, 'where')}: {rules.clean(place)}"] if place else []),
            *([f"{rules.word(lang, 'repeats')}: {repeat_said}"] if repeat_said else []),
            rules.notified_line([], lang),
        ]
        at_said = rules.at_text(begin, lang, self._owner.tz) + (f", {repeat_said}" if repeat_said else "")
        summary = rules.word(lang, "create", title=title, when=at_said)
        payload = {"calendar_id": calendar_id, "body": body, "title": title, "lang": lang,
                   "when": rules.at_text(begin, lang, self._owner.tz), "send_updates": "none"}  # fmt: skip
        if repeat_said:
            payload["repeat_said"] = repeat_said
        # a correction of a proposal still waiting ("per oggi", "alle 5 invece") re-makes it: the
        # old question is withdrawn, never left to be answered; its user's words may ground the new one.
        earlier, outside = await self._replace_pending("calendar_create", title, replaces)
        today = self._owner.day(self._clock())
        mode, why = self._mode(
            "calendar_create", begin, today, attendees=False, title=title, end=finish,
            quote=owner_said, earlier=earlier, place=place, end_said=bool(end),
        )  # fmt: skip
        left_out = ""
        if mode == "held" and place and not outside:
            # their own command is done with their own words;
            # the place only the email gave is never written without their yes: it is left out
            bare, bare_why = self._mode(
                "calendar_create", begin, today, attendees=False, title=title, end=finish,
                quote=owner_said, earlier=earlier, place=None, end_said=bool(end),
            )  # fmt: skip
            # never when the place reaches the event through its title ("Ritiro pacco
            # Bottega Verde"): a word of the left-out place in the title keeps the hold
            place_words = {w for w in re.findall(r"\w{3,}", place.casefold()) if not w.isdigit()}
            in_title = place_words & set(re.findall(r"\w{3,}", title.casefold()))
            if bare != "held" and not in_title:
                mode, why, left_out = bare, bare_why, rules.clean(place)
                body.pop("location", None)
                where = f"{rules.word(lang, 'where')}: "
                details = [d for d in details if not d.startswith(where)]
        # an earlier turn's email still in the talk counts too (read_outside)
        if grounded_by and mode == "held" and not current().outside() and not outside:
            mode, why = (
                "words",
                "",
            )  # their yes to Pisa's own question about what they did (this turn read nothing)
        if outside:
            # a proposal held because outside text was read stays held when it is re-made, and
            # so does every correction of it after
            payload["after_outside"] = True
            if mode != "held":
                mode, why = "held", "it corrects a proposal made after outside text: the user's yes decides"
        if repeat_said and mode != "held":
            # a series writes many days at once: it always waits for their yes, like any write held
            mode, why = "held", "a series of events: the user's yes decides"
        said = self._spoken(begin, lang) + (f", {repeat_said}" if repeat_said else "")
        result = await self._propose_or_act(
            mode, "calendar_create", summary, details, payload, lang, approval_id=approval_id,
            ask=rules.word(lang, "create", title=title, when=said),
            did=rules.word(lang, "did_create", title=title, when=said), reason=why,
        )  # fmt: skip
        if left_out:
            result += (
                f" Written WITHOUT the place {left_out!r}: only the earlier email gave it, and pisa never "
                "writes an email's words without their yes. Never say the event has that place."
            )
        return result

    async def event_draft(
        self,
        title: str,
        start: str,
        end: str | None = None,
        duration_min: int | None = None,
        place: str | None = None,
        calendar: str | None = None,
    ) -> dict[str, Any]:
        """One new event checked as `create_event` checks it, for a card that holds several
        (`pisa.services.calendar_batch`): its calendar (id, name, whether it is his main one), clean title and
        place, start and end. PisaError when it is not one (no title, no time, past, over 24 hours, a calendar
        not theirs)."""
        await self._google.require(oauth.SCOPE_CALENDAR_EVENTS)
        title = rules.clean(title)[:200]
        if not title:
            raise PisaError("validation_failed", "The event needs a title.", "")
        place = (rules.clean(" ".join(place.split()))[:300] or None) if place else None
        begin = self._at(start, "start")
        length = timedelta(minutes=duration_min or DEFAULT_EVENT_MIN)
        finish = self._end(begin, end) if end else begin + length
        if not timedelta(0) < finish - begin <= EVENT_MAX:
            raise PisaError("validation_failed", "The event must end after it starts, within 24 hours.", "")
        if finish <= self._clock():
            raise PisaError("validation_failed", "That start is in the past.", "Say a later time")
        named = await self._calendar_named(calendar)
        if isinstance(named, str):
            raise PisaError("validation_failed", named, "")
        main = named[0] == "primary" or named[0] == await self._google.account_email()
        return {"calendar_id": named[0], "calendar_name": named[1], "main": main, "title": title,
                "place": place, "begin": begin, "end": finish}  # fmt: skip

    def _end(self, begin: datetime, end: str) -> datetime:
        """An end time: "11:30" (the start's day), or a day and a time."""
        text = end.strip()
        if len(text) <= 5 and (":" in text or "." in text):
            hours, minutes = text.replace(".", ":").split(":")
            local = begin.astimezone(self._owner.zone)
            return local.replace(hour=int(hours), minute=int(minutes), second=0, microsecond=0)
        return self._at(text, "end")

    async def _calendar_named(self, name: str | None) -> tuple[str, str] | str:
        """(id, name) of the calendar the user named, the primary one by default; or why not. Pisa writes only
        to calendars the user owns (accessRole owner), never to Pisa's own plan calendar."""
        account = await self._google.account_email()
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute("SELECT id, name, access_role FROM calendars ORDER BY name")
            ).fetchall()
        if not name:
            primary = next((n for i, n, _ in rows if i == account), None)
            return "primary", primary or account or "primary"
        scored = sorted(((match_score(name, n), i, n, role) for i, n, role in rows), reverse=True)
        if not scored or scored[0][0] < MATCH_THRESHOLD:
            known = ", ".join(n for _, n, role in rows if role == "owner") or "none synced yet"
            raise PisaError("validation_failed", f"No calendar is called {name!r} (calendars: {known}).", "")
        _, calendar_id, calendar_name, role = scored[0]
        if role != "owner":
            return _not_owned(calendar_name)
        return calendar_id, calendar_name

    async def move_event(
        self,
        event: str,
        start: str,
        day: str | None = None,
        *,
        known: tuple[str, str] | None = None,
        owner_said: str | None = None,
    ) -> str:
        """`known`: (calendar id, event id) of the event Pisa already holds (a correction of its own move)."""
        await self._google.require(oauth.SCOPE_CALENDAR_EVENTS)
        found = (
            await self._known_event(*known)
            if known
            else await self._find_event(event, day, since=self._clock() - timedelta(hours=12))
        )
        if isinstance(found, str):
            # the user's "spostala" may be about a proposal still waiting: it is re-made at the
            # new time (one yes if still needed), never "No event matches".
            proposal = None if known else await self._proposal_named(event)
            if proposal is not None:
                return await self._remake(proposal, start, owner_said)
            return results.error(f"not done: {found}", found)
        calendar_id, event_id, calendar_name = found
        live = await self._owned_event(calendar_id, event_id)
        if isinstance(live, str):
            return results.error(f"not done: {live}", live)
        if "dateTime" not in (live.get("start") or {}):
            said = "That is an all-day event: pisa moves only events with a time. Nothing was asked."
            return results.error(f"not done: {said}", said)
        old_start = self._local(live["start"]["dateTime"])
        old_end = self._local(live["end"]["dateTime"])
        begin = self._at(start, "new start")
        if begin < self._clock():
            raise PisaError("validation_failed", "That start is in the past.", "Say a later time")
        finish = begin + (old_end - old_start)
        lang = await self._owner.lang(self._pool)
        title = rules.clean(str(live.get("summary") or "?"))
        notified = rules.attendees_to_notify(live)
        tz = self._owner.zone
        change = f"{rules.at_text(old_start, lang, self._owner.tz)} → {begin.astimezone(tz):%H:%M}"
        if begin.astimezone(tz).date() != old_start.astimezone(tz).date():
            change = f"{rules.at_text(old_start, lang, tz.key)} → {rules.at_text(begin, lang, tz.key)}"
        details = [
            f"{rules.word(lang, 'calendar')}: {calendar_name}",
            f"{title}: {change} ({rules.word(lang, 'same')})",
            *(
                [f"{rules.word(lang, 'where')}: {rules.clean(live['location'])}"]
                if live.get("location")
                else []
            ),
            rules.notified_line(notified, lang),
        ]
        summary = rules.word(lang, "move", title=title, when=rules.at_text(begin, lang, self._owner.tz))
        approval_id = uuid.uuid4()
        payload = {
            "calendar_id": calendar_id, "event_id": event_id, "title": title, "lang": lang,
            "start": {"dateTime": begin.isoformat(), "timeZone": self._owner.tz},
            "end": {"dateTime": finish.isoformat(), "timeZone": self._owner.tz},
            "before": {"start": live["start"], "end": live["end"]}, "updated": live.get("updated"),
            "etag": live.get("etag"), "when": rules.at_text(begin, lang, self._owner.tz),
            "old_when": rules.at_text(old_start, lang, self._owner.tz),
            "send_updates": "all" if notified else "none", "notified": notified,
        }  # fmt: skip
        mode, why = self._mode(
            "calendar_move", begin, old_start.astimezone(tz).date(), attendees=bool(notified), title=title,
            event_id=event_id, old_start=old_start, quote=owner_said,
        )  # fmt: skip
        said = self._spoken(begin, lang)
        return await self._propose_or_act(
            mode, "calendar_move", summary, details, payload, lang,
            approval_id=approval_id, notified=notified, ask=rules.word(lang, "move", title=title, when=said),
            did=rules.word(lang, "did_move", title=title, when=said), reason=why,
        )  # fmt: skip

    async def move_on_yes(
        self,
        calendar_id: str,
        event_id: str,
        start: datetime,
        auth: str,
        was: datetime | None = None,
        *,
        device: uuid.UUID | None = None,
    ) -> tuple[bool, str]:
        """The Ghost Run's fix, after the user's one yes to it (a proposal of Pisa's takes
        one yes, then Pisa acts): their own event, with nobody invited, moves to `start` (same length), stored
        as approved (origin `proposal`), run now, with its 24 h Undo. (moved, what to say): an event that
        changed since (`was`: its start when Pisa proposed it; people invited; no time) is never moved.
        """
        await self._google.require(oauth.SCOPE_CALENDAR_EVENTS)
        live = await self._owned_event(calendar_id, event_id)
        if isinstance(live, str):
            return False, live
        if "dateTime" not in (live.get("start") or {}) or rules.attendees_to_notify(live):
            return (
                False,
                "Not moved: the event changed since Pisa proposed it (it has people invited, or no time).",
            )
        old_start = self._local(live["start"]["dateTime"])
        old_end = self._local(live["end"]["dateTime"])
        if was is not None and old_start != was:
            return False, "Not moved: the event was moved since Pisa proposed it."
        if start < self._clock():
            return False, "Not moved: that time has passed."
        finish = start + (old_end - old_start)
        lang = await self._owner.lang(self._pool)
        title = rules.clean(str(live.get("summary") or "?"))
        tz = self._owner.zone
        details = [f"{title}: {rules.at_text(old_start, lang, tz.key)} → {start.astimezone(tz):%H:%M}",
                   rules.notified_line([], lang)]  # fmt: skip
        said = rules.word(lang, "did_move", title=title, when=self._spoken(start, lang))
        approval_id = uuid.uuid4()
        payload = {
            "calendar_id": calendar_id, "event_id": event_id, "title": title, "lang": lang,
            "start": {"dateTime": start.isoformat(), "timeZone": self._owner.tz},
            "end": {"dateTime": finish.isoformat(), "timeZone": self._owner.tz},
            "before": {"start": live["start"], "end": live["end"]}, "updated": live.get("updated"),
            "etag": live.get("etag"), "when": rules.at_text(start, lang, self._owner.tz),
            "old_when": rules.at_text(old_start, lang, tz.key), "send_updates": "none", "notified": [],
            "approval_id": str(approval_id), "said": said,
        }  # fmt: skip
        summary = rules.word(lang, "move", title=title, when=rules.at_text(start, lang, self._owner.tz))
        view = await self._approvals.act(
            "calendar_move", summary, details, payload, device_id=device, lang=lang,
            approval_id=approval_id, origin="proposal", auth="tap" if auth == "tap" else "voice",
        )  # fmt: skip
        decisions.note_if_collecting(
            "act", _TOOLS["calendar_move"], "pisa_proposal", ref=view["id"], outcome=_outcome(view)
        )
        if view["status"] == "pending":  # above `device` act() makes a card: it waits for their signed yes
            return False, rules.word(lang, "move_waits_card", title=title)
        return (True, said) if view["status"] == "done" else (False, str(view.get("result") or "Not moved."))

    async def cancel_event(self, event: str, day: str | None = None, owner_said: str | None = None) -> str:
        await self._google.require(oauth.SCOPE_CALENDAR_EVENTS)
        found = await self._find_event(event, day, since=self._clock())  # an event that ended stays
        if isinstance(found, str):
            # cancelling a proposal still waiting withdraws its question: nothing was created.
            proposal = await self._proposal_named(event)
            if proposal is not None:
                await self._approvals.supersede(str(proposal["id"]))
                ident = results.short(proposal["id"])
                return results.done(
                    ident, f"{ident} withdrawn: the proposal «{proposal['payload'].get('title')}» was never "
                    "created; nothing is in the calendar",
                )  # fmt: skip
            return results.error(f"not done: {found}", found)
        calendar_id, event_id, calendar_name = found
        live = await self._owned_event(calendar_id, event_id)
        if isinstance(live, str):
            return results.error(f"not done: {live}", live)
        lang = await self._owner.lang(self._pool)
        title = rules.clean(str(live.get("summary") or "?"))
        notified = rules.attendees_to_notify(live)
        start = live.get("start") or {}
        begin = (
            self._local(start["dateTime"]) if "dateTime" in start else self._local(f"{start['date']}T00:00")
        )
        details = [
            f"{rules.word(lang, 'calendar')}: {calendar_name}",
            f"{rules.word(lang, 'when')}: {rules.at_text(begin, lang, self._owner.tz)}",
            *(
                [f"{rules.word(lang, 'where')}: {rules.clean(live['location'])}"]
                if live.get("location")
                else []
            ),
            rules.notified_line(notified, lang),
        ]
        summary = rules.word(lang, "cancel", title=title, when=rules.at_text(begin, lang, self._owner.tz))
        payload = {"calendar_id": calendar_id, "event_id": event_id, "title": title, "lang": lang,
                   "updated": live.get("updated"), "etag": live.get("etag"),
                   "send_updates": "all" if notified else "none", "notified": notified}  # fmt: skip
        mode, why = self._mode(
            "calendar_cancel", None, None, attendees=bool(notified), title=title, event_id=event_id,
            quote=owner_said,
        )  # fmt: skip
        return await self._propose_or_act(
            mode, "calendar_cancel", summary, details, payload, lang, notified=notified,
            ask=rules.word(lang, "ask_cancel", title=title, when=self._spoken(begin, lang)),
            did=rules.word(lang, "did_cancel", title=title), reason=why,
        )  # fmt: skip

    # --- an option the user chose moves the real event too ------------------------------------

    async def write_through(
        self,
        event_id: str,
        start: datetime,
        end: datetime,
        auth: str,
        *,
        invited: int = 0,
        option_id: str | None = None,
        check: dict[str, str] | None = None,
    ) -> tuple[str | None, str | None]:
        """The option the user chose moves «event» in Pisa's plan: the Google event moves with it when it is
        the user's own (organised by them, in a calendar they own, not Pisa's plan calendar, with a time).
        Choosing it is the one yes (origin `proposal`; its Undo with the plan's) when no one else hears of it.
        One yes first: a choice by voice after outside text, or not in the user's words ("la seconda"), and
        any invited people, even when the option named how many (`invited`, "e avviso 2 invitati"): Google
        would email them, so its card decides (SG-6). (The approval's id or None when nothing goes to Google,
        what the user should hear about the calendar or None.)

        `check` (the option: options_id, option_id), before anything is applied: when
        the move needs a yes, the whole option waits for it (one approval carrying the option: plan and
        calendar together on the yes, one Undo); otherwise (None, None) and nothing is done. `auth`
        "approved": the user's yes to such an option, so nothing more is asked; "approved_option": another
        event of that option, whose people that yes didn't name (they take their own yes)."""
        try:
            await self._google.require(oauth.SCOPE_CALENDAR_EVENTS)
        except PisaError:
            return None, None  # no calendar permission: the move stays in Pisa's plan
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT e.calendar_id, c.name, c.access_role FROM calendar_events e JOIN calendars c "
                    "ON c.id = e.calendar_id WHERE e.id = %s AND e.status <> 'cancelled' AND NOT e.all_day",
                    (event_id,),
                )
            ).fetchone()
        if row is None or row[2] != "owner":
            return None, None
        calendar_id, calendar_name = row[0], row[1]
        try:
            live = await self._owned_event(calendar_id, event_id)
        except PisaError as err:
            return None, f"The calendar event was not moved ({err.message}); only Pisa's plan changed."
        if isinstance(live, str) or "dateTime" not in (live.get("start") or {}):
            return None, None
        old_start, old_end = self._local(live["start"]["dateTime"]), self._local(live["end"]["dateTime"])
        if old_start == start and old_end == end:
            return None, None
        lang = await self._owner.lang(self._pool)
        tz = self._owner.zone
        title = rules.clean(str(live.get("summary") or "?"))
        notified = rules.attendees_to_notify(live)
        when = rules.at_text(start, lang, self._owner.tz)
        details = [
            f"{rules.word(lang, 'calendar')}: {calendar_name}",
            f"{title}: {rules.at_text(old_start, lang, self._owner.tz)} → {start.astimezone(tz):%H:%M}",
            rules.notified_line(notified, lang),
        ]
        approval_id = uuid.uuid4()
        payload = {
            "calendar_id": calendar_id, "event_id": event_id, "title": title, "lang": lang,
            "start": {"dateTime": start.astimezone(tz).isoformat(), "timeZone": self._owner.tz},
            "end": {"dateTime": end.astimezone(tz).isoformat(), "timeZone": self._owner.tz},
            "before": {"start": live["start"], "end": live["end"]}, "updated": live.get("updated"),
            "etag": live.get("etag"), "when": when, "old_when": rules.at_text(old_start, lang, tz.key),
            "send_updates": "all" if notified else "none", "notified": notified,
            "approval_id": str(approval_id), "plan": True,
        }  # fmt: skip
        summary = rules.word(lang, "move", title=title, when=when)
        device, turn = turn_device(), current_turn.get()
        # RAIL: a choice after outside text takes one yes (the idea may not be Pisa's own); so do
        # people the option didn't name. Otherwise the option is Pisa's own proposal
        # on the user's own things: Pisa applies it with Undo, even on a vague "va bene"; the user's yes
        # ("approved") is it too.
        offered = {"option_id": option_id, "options_id": (check or {}).get("options_id")}
        named = turn is not None and rules.grounded_change(
            "apply_option", offered, turn.words, self._owner.day(self._clock())
        )
        # RAIL: Pisa's own proposal is applied on vague words only when Pisa offered these
        # options in this turn or the device's previous one (from its own tools); options seen only in the
        # day's context, next to invite titles, take one yes.
        own = (
            turn is not None
            and check is not None
            and str(check.get("options_id")) in (set(turn.offered) | set(turn.named_options))
        )
        held = auth not in ("tap", "approved", "approved_option") and (
            bool(current().outside()) or turn is None or not (named or own or check is None)
        )
        # RAIL: other people are notified only when the user said or tapped the
        # option that named them; never on vague words, and never by a yes to another event's question.
        # RAIL (SG-6): other people notified is an act to them: one card, whoever chose the option and how.
        needs = held or bool(notified)
        # Provenance: the user chose Pisa's option (pisa_proposal), or Pisa applied its own on vaguer words.
        said = (
            decisions.provenance(said=False, outside=bool(current().outside()))
            if named or auth in ("tap", "approved")
            else decisions.provenance(said=False, outside=bool(current().outside()), unprompted=True)
        )
        why = _RAIL["held" if held else ""]
        if check is not None:
            if not needs:
                return None, None
            question = rules.with_notified(summary, notified, lang) if notified else summary
            view = await self._approvals.create(
                "calendar_move", question, details, payload | {"option": check}, device_id=device, lang=lang,
                approval_id=approval_id, origin="held" if held else "proposal", asked=True,
            )  # fmt: skip
            if turn is not None:
                turn.approvals.append(view["id"])
            decisions.note_if_collecting("propose", "apply_option", said, ref=view["id"], rail=why)
            return view["id"], (
                "Nothing changed yet: the option (Pisa's plan and the calendar together) waits for one yes: "
                f"ask exactly «{question}»"
            )
        if needs:
            question = rules.with_notified(summary, notified, lang) if notified else summary
            view = await self._approvals.create(
                "calendar_move", question, details, payload, device_id=device, lang=lang,
                approval_id=approval_id, origin="held" if held else "proposal", asked=True,
            )  # fmt: skip
            if turn is not None:
                turn.approvals.append(view["id"])
            decisions.note_if_collecting("act", "apply_option", said, outcome="done")  # the plan part
            decisions.note_if_collecting("propose", "apply_option", said, ref=view["id"], rail=why)
            return view["id"], (
                f"Pisa's plan changed; the calendar event waits for one yes: ask exactly «{question}»"
            )
        view = await self._approvals.act(
            "calendar_move", summary, details, payload, device_id=device, lang=lang, approval_id=approval_id,
            origin="proposal", auth="tap" if auth == "tap" else "voice",
        )  # fmt: skip
        if view["status"] == "pending":  # PK-3: above `device` it waits as a card, signed on the phone
            if turn is not None:
                turn.approvals.append(view["id"])
            decisions.note_if_collecting("propose", "apply_option", said, ref=view["id"], rail=why)
            return view["id"], (
                f"Pisa's plan changed; the calendar event waits for one yes: ask exactly «{summary}»"
            )
        decisions.note_if_collecting("act", "apply_option", said, ref=view["id"], outcome=_outcome(view))
        if view["status"] != "done":  # a 412 or Google down: the plan moved, the calendar didn't (said)
            return view[
                "id"
            ], f"The calendar event was not moved ({view['result']}); only Pisa's plan changed."
        return view["id"], None

    async def undo_through(self, approval_id: str, device: uuid.UUID | None) -> str | None:
        """Undo the Google side of an option the user undid on `device`: done, waiting (its question is
        withdrawn), or why not; None when there was nothing to undo."""
        row = await self._approvals.get(approval_id)
        if row["status"] == "pending":
            await self._approvals.decide(approval_id, "reject", "tap")
            return None
        if row["status"] != "done" or not row["undo_until"]:
            return None
        try:
            view = await self._approvals.undo(approval_id, device=device)
        except PisaError as err:
            if err.code == "signature_kind_required":  # SG-7, A1: an unsigned undo is below the send floor
                return rules.word(await self._owner.lang(self._pool), "face_id")
            return err.message
        return view["result"]

    # --- the user's yes, heard by code, and their undo -----------------------------------------------------

    async def answer(
        self,
        device_id: uuid.UUID,
        words: str,
        lang: str,
        asked: list[str],
        acted: list[str] | None = None,
        proposed: list[str] | None = None,
        spoken: bool = True,
    ) -> str | None:
        """The user's own words in their next turn, as code reads them (no model call: nothing Pisa read, and
        nothing Pisa said, can approve anything). `asked`: the approvals waiting for this device's yes (every
        one of the conversation's). One yes, then act:
        - exactly one waits: a short yes runs it ("sì, senza avvisarli" notifying no one; "mandala" when it is
          an email), a short no rejects it;
        - more than one waits: none is resolved; their cards answer;
        - the one waiting needs a signature (money, Pisa's code, an email outside the thread): nothing is
          decided, the app opens the signing sheet at once (a word never stands in for a signature);
        - a spoken yes outside its window (10 s after the card, 120 s in all), or by voice to an email whose
          text wasn't read out whole: the card on the phone decides; Pisa never asks again.
        `spoken` False: a typed answer (the voice's windows don't apply, the card's 10 minutes do). A marked
        "no, alle 9" corrects the time Pisa echoed. What Pisa says; None when the words aren't an answer (the
        model goes on)."""
        if rules.is_tap(words):
            return None  # RAIL: a tap on Pisa's choice never answers an approval, whatever its label says
        if (fixed := rules.corrected_time(words)) is not None:
            return await self._corrected(device_id, words, lang, asked, acted or [], fixed)
        if not asked:
            return None
        quietly = rules.says_quietly(words)
        yes = is_short_yes(words) or (quietly and is_short_yes(words.split(",")[0]))
        no = not yes and rules.is_short_no(words)
        send = not yes and not no and rules.says_send(words)
        if not yes and not no and not send:
            return None
        pending = await self._approvals.pending_for(device_id, asked)
        if not pending:
            return None
        if len(pending) > 1:  # several cards wait: each is answered on its own card, none by one word
            _log.info("approval_yes_several", device_id=str(device_id), count=len(pending))
            return rules.word(lang, "cards", n=str(len(pending)))
        row = pending[0]
        if send and row["kind"] != "email_send":
            return None  # "mandala" answers an email's card only
        if no:
            await self._approvals.decide(str(row["id"]), "reject", "voice", in_conversation=True)
            return rules.word(lang, "kept")
        # seen and rejected on the wrist, approved on the phone
        if wrist.current() == "watch":
            return yescard.on_the_phone(lang)
        if row["requires_biometric"] or row["tier"] == 2:  # a signed yes: the signing sheet opens at once
            await self._approvals.sign_now(str(row["id"]))
            return rules.word(lang, "face_id")
        heard = self._approvals.heard(row) if spoken else "ok"
        if heard != "ok":  # past a spoken yes's window: the card decides, never a second question
            return yescard.on_the_phone(lang) if heard == "over" else yescard.late(lang)
        if spoken and row["kind"] == "email_send" and not row["payload"].get("heard"):
            # by voice, an email goes only once its whole text was read out, never one with outside text
            return yescard.unheard(lang, card_only=row["payload"].get("voice") is False)
        try:
            view = await self._approvals.decide(
                str(row["id"]), "approve", "voice", in_conversation=True,
                send_updates="none" if quietly else None, spoken=spoken, device=device_id,
            )  # fmt: skip
        except PisaError as err:
            if err.code == "signature_kind_required":  # SG-5: this device's keys are below the policy's
                return rules.word(lang, "face_id")  # the refusal opened the card's signing sheet
            return err.message
        sentence = outcome_sentence(view["status"], view["result"], row["lang"]) or ""
        if view["status"] == "done" and view["verified"] != "not_verified":  # read back
            sentence = self._said_done(row["payload"].get("said") or sentence, view, lang)
        return sentence.strip() or None

    async def answer_proposal(self, approval: str, yes: bool, owner_said: str) -> str:
        """The user's answer to one of the proposals Pisa asked in their previous turn, in words code
        doesn't decide alone ("sì, solo il primo", "no al secondo"): the model names it, code checks that the
        user's words this turn say it (a yes or a no, no question) and that no outside text was read."""
        turn, device = current_turn.get(), turn_device()
        if turn is None or device is None:
            return results.error("answer_proposal: no conversation", "Only the user's words answer it.")
        if current().outside():  # RAIL: nothing Pisa read can approve anything
            return results.error(
                "answer_proposal: refused after outside text",
                "Nothing decided: the card on the phone answers it. Say so once; ask nothing.",
            )
        if not turn.owner_yes:  # RAIL: only the user's own turn answers, never Pisa's own words heard back
            return results.error(
                "answer_proposal: not the user's own words",
                "Nothing decided: the card on the phone answers it. Ask nothing.",
            )
        if len(waiting := await self._approvals.waiting_ids(device)) > 1:  # each on its own card
            return results.error(
                f"answer_proposal: {len(waiting)} cards wait",
                "Nothing decided: with several waiting, each is answered on its own card on the phone. "
                "Say so once; ask nothing.",
            )
        ident = approval.replace("-", "")[:8]
        ids = [i for i in turn.asked_before if results.short(i) == ident]
        rows = await self._approvals.pending_for(device, ids) if ids else []
        if not rows:
            return results.error(
                f"answer_proposal: {ident} isn't waiting", "No such proposal waits from pisa's last question."
            )
        if not rules.answers_proposal(owner_said, turn.text, yes):
            return results.error(
                f"answer_proposal: {ident} not answered",
                "owner_said must be the user's own words this turn saying yes (or no) to it: ask them.",
            )
        row = rows[0]
        order = [i for i in turn.asked_order if i in turn.asked_before] or sorted(turn.asked_before)
        asked_rows = await self._approvals.pending_for(device, order) if order else []
        by_id = {str(r["id"]): str(r["payload"].get("title") or r["summary"]) for r in asked_rows}
        titles = [by_id.get(i, "") for i in order]
        index = order.index(str(row["id"])) if str(row["id"]) in order else -1
        if index < 0 or not rules.means_proposal(turn.words, titles, index):
            return results.error(
                f"answer_proposal: {ident} isn't the one they mean",
                "Their words pick another proposal (by its order or its name), or none: ask them which.",
            )
        if row["kind"] == "email_send":  # a send has its own one yes (the read-back), never this
            return results.error(
                f"answer_proposal: {ident} is an email",
                "An email is sent only by the user's yes to its card.",
            )
        if not yes:
            await self._approvals.decide(str(row["id"]), "reject", "voice", in_conversation=True)
            return results.done(ident, f"{ident} declined: nothing changed")
        if row["requires_biometric"]:
            view = await self._approvals.get(str(row["id"]))
            return _waiting(view, view["summary"], "it needs a signed yes in pisa: it's on the phone")
        if wrist.current() == "watch":  # approved on the phone, never from the wrist
            view = await self._approvals.get(str(row["id"]))
            return _waiting(view, yescard.on_the_phone(row["lang"] or self._owner.tag),
                            "from the watch an approval is approved on the phone")  # fmt: skip
        try:
            view = await self._approvals.decide(
                str(row["id"]), "approve", "voice", in_conversation=True, said_at=turn.heard_at,
                spoken=turn.spoken, device=device,
            )  # fmt: skip
        except PisaError as err:
            if row["kind"] == "calendar_create_batch" and err.code == "biometric_required":
                view = await self._approvals.get(str(row["id"]))  # many events, or after outside text
                return _waiting(view, err.message, CARD_ONLY_REASON)
            if err.code != "signature_kind_required":  # SG-5: this device's keys are below the policy's
                raise
            view = await self._approvals.get(str(row["id"]))
            return _waiting(view, view["summary"], "it needs a signed yes in pisa: it's on the phone")
        if view["status"] == "done" and view["verified"] != "not_verified":  # read back
            turn.acted.append(view["id"])
            turn.done.append(view["result"] or view["summary"])
        # the event as Google has it after the approved act, not the proposal's words
        stored = await self._stored_after(row["kind"], row["payload"]) if view["status"] == "done" else None
        return _done(view, row["payload"].get("said"), stored)

    async def _corrected(
        self,
        device_id: uuid.UUID,
        words: str,
        lang: str,
        asked: list[str],
        acted: list[str],
        at: tuple[int, int],
    ) -> str | None:
        """ "No, alle 9" after Pisa echoed a time (a question it asked, or a change it made): the same event,
        at that time on the same day. A pending question is withdrawn; a change made is redone at the new time
        (its Undo restores the first). What Pisa says; None when there is no time to correct."""
        rows = await self._approvals.pending_for(device_id, asked)
        if not rows and acted:  # a change Pisa just made: only within the minutes a question would last
            recent = self._clock() - EXPIRES_AFTER
            rows = [
                r
                for r in [await self._approvals.row(a) for a in acted[-1:]]
                if r["status"] == "done" and r["executed_at"] is not None and r["executed_at"] > recent
            ]
        rows = [r for r in rows if r["kind"] in ("calendar_move", "calendar_create")]
        if len(rows) != 1:
            return None
        row, tz = rows[0], self._owner.zone
        payload = row["payload"]
        if payload.get("after_outside"):  # the re-made proposal keeps the flag
            current().read_past([CORRECTED])
        proposed = (
            payload["start"]["dateTime"]
            if row["kind"] == "calendar_move"
            else payload["body"]["start"]["dateTime"]
        )
        day = datetime.fromisoformat(proposed).astimezone(tz).date()
        start = f"{day.isoformat()}T{at[0]:02d}:{at[1]:02d}"
        if row["status"] == "pending":
            await self._approvals.decide(str(row["id"]), "reject", "voice", in_conversation=True)
        turn = current_turn.get() or TurnState(uuid.uuid4(), words)
        # The item and its day are Pisa's echo, the time is theirs: as a command, for `owner_said`'s check.
        verb = "sposta" if row["kind"] == "calendar_move" or row["status"] == "done" else "metti"
        command = f"{verb} {payload['title']} {day.isoformat()} alle {at[0]:02d}:{at[1]:02d}"
        said_as, turn.text = turn.text, command
        try:
            if row["kind"] == "calendar_move":
                known = (payload["calendar_id"], payload["event_id"])
                result = await self.move_event(payload["title"], start, day.isoformat(), known=known)
            elif row["status"] == "done":  # the event Pisa just made moves: never a second one
                known = (payload["calendar_id"], payload["body"]["id"])
                result = await self.move_event(payload["title"], start, day.isoformat(), known=known)
            else:
                minutes = int((datetime.fromisoformat(payload["body"]["end"]["dateTime"])
                               - datetime.fromisoformat(proposed)).total_seconds() // 60)  # fmt: skip
                body = payload["body"]
                result = await self.create_event(
                    payload["title"], start, None, minutes, body.get("location"), None
                )
        except PisaError as err:
            return err.message
        finally:
            turn.text = said_as
        return _sentence(result, lang)

    async def undo_last_change(self) -> str:
        """The user said to undo Pisa's last change ("rimettilo com'era", "annulla"): within its 24 hours.
        A calendar change is put back; a task Pisa added by voice after it, minutes ago and untouched since
        ("Aggiungi un'attività…", then "Annulla"), is the last change, and goes as delete_task removes one
        (restorable for 24 h)."""
        turn = current_turn.get()
        if turn is None or not rules.says_undo(turn.text):
            return "Not undone: the user didn't ask to undo anything in this message."
        device = turn_device()
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT id::text, kind, payload, executed_at FROM approvals WHERE status = 'done' "
                    "AND undo_until > %s AND undone_at IS NULL "
                    "AND (%s::uuid IS NULL OR device_id = %s::uuid) "
                    "ORDER BY executed_at DESC LIMIT 1",
                    (self._clock(), device, device),
                )
            ).fetchone()
            task = await self._undo_added_task(conn, device, after=row[3] if row is not None else None)
        if task is not None:
            return task
        if row is None:
            return rules.word(await self._owner.lang(self._pool), "nothing_to_undo")
        try:
            view = await self._approvals.undo(row[0], device=device)
        except PisaError as err:
            if err.code == "signature_kind_required":  # SG-7, A1: an unsigned undo is below the send floor
                return f"Not undone: {rules.word(await self._owner.lang(self._pool), 'face_id')}"
            return f"Not undone: {err.message}"
        # what the calendar holds after the undo (back at its time, or gone)
        stored = await self._stored_after(row[1], row[2])
        return results.done(
            results.short(row[0]), f"{results.short(row[0])} undone: {view['result']}", stored=stored
        )

    async def _undo_added_task(
        self, conn: AsyncConnection, device: uuid.UUID | None, *, after: datetime | None
    ) -> str | None:
        """The task Pisa added by voice on this device in the last 15 minutes, open and untouched, newer
        than the last undoable calendar change (`after`: its time), deleted as delete_task deletes one
        (restorable for 24 h); None when there is none (the calendar change, if any, is the last one)."""
        now = self._clock()
        since = max(now - UNDO_TASK_WITHIN, after) if after is not None else now - UNDO_TASK_WITHIN
        found = await (
            await conn.execute(
                "UPDATE tasks SET status = 'deleted', deleted_at = %s, updated_at = %s WHERE id = ("
                "SELECT id FROM tasks WHERE source_kind = 'voice' AND status = 'open' AND created_at > %s "
                "AND updated_at = created_at "
                "AND (%s::text IS NULL OR source_ref = %s::text) ORDER BY created_at DESC LIMIT 1) "
                "RETURNING id::text, title",
                (now, now, since, *([f"device:{device}"] * 2 if device else [None, None])),
            )
        ).fetchone()
        if found is None:
            return None
        _log.info("task_soft_deleted", task_id=found[0], by="undo_last_change")
        said = data_block("tasks", f"Deleted: {found[1]} (restore_task brings it back for 24 hours).",
                          what="the user's tasks; titles may come from email").render()  # fmt: skip
        return results.within(
            said, results.done(None, f"task deleted: «{found[1][:120]}» (restore_task for 24 h)")
        )

    # --- act on the user's words, or ask once --------------------------------------------------------------

    def _mode(
        self,
        kind: str,
        start: datetime | None,
        default_day: Any,
        *,
        attendees: bool,
        title: str | None = None,
        event_id: str | None = None,
        end: datetime | None = None,
        old_start: datetime | None = None,
        quote: str | None = None,
        earlier: str | None = None,
        place: str | None = None,
        end_said: bool = False,
    ) -> tuple[rules.Origin, str]:
        turn = current_turn.get()
        tz = self._owner.zone
        if turn is not None and event_id:
            turn.events.append(event_id)  # what Pisa's tool touched: named in this device's next turn
        if earlier is None and turn is not None and turn.corrects:
            earlier = turn.corrects  # their correction of Pisa's own change of the turn before
        outside = bool(current().outside())
        if (
            outside
            and turn is not None
            and not current().outside_now()
            and (past := current().outside_past())
            and CORRECTED not in past  # a re-made proposal held after outside text keeps its hold
            and rules.asks_it(turn.words)
            and title
            and (rules.names_item(title, turn.words) or any(rules.names_item(title, w) for w in turn.earlier))
            # a place, or an end they didn't say, from the earlier email keeps the hold
            and (not place or rules.names_item(place, turn.words))
            and (not end_said or end is None or self._end_in(end, turn.words))
        ):
            # for the calendar too. Outside text an EARLIER turn read never holds a change their own command
            # this turn carries (the verb and the values in their words, checked below as for any change),
            # when this turn read nothing outside and the item's name is theirs, this turn or earlier in the
            # talk. Outside text this turn, or a title only the email gave, keeps the hold.
            outside = False
        return rules.grounding(
            kind,
            turn.words if turn is not None else "",  # an unanswered turn's words count
            read_outside=outside,
            attendees=attendees,
            start=start.astimezone(tz).replace(tzinfo=None) if start is not None else None,
            default_day=default_day,
            today=self._owner.day(self._clock()),
            title=title,
            named=bool(turn is not None and event_id and event_id in turn.named_events),
            end=end.astimezone(tz).replace(tzinfo=None) if end is not None else None,
            old_start=old_start.astimezone(tz).replace(tzinfo=None) if old_start is not None else None,
            small_hours=self._small_hours(),
            quote=quote,
            earlier=earlier,
        )

    def _end_in(self, end: datetime, words: str) -> bool:
        """The end's time is in their words."""
        local = end.astimezone(self._owner.zone)
        return rules.says_time_in({"when": f"x {local:%H:%M}"}, words)

    async def _propose_or_act(
        self,
        mode: rules.Origin,
        kind: Any,
        summary: str,
        details: list[str],
        payload: dict[str, Any],
        lang: str,
        *,
        approval_id: uuid.UUID | None = None,
        notified: list[str] | None = None,
        ask: str | None = None,
        did: str | None = None,
        reason: str = "",
    ) -> str:
        """`ask`: the one question as Pisa says it (times as people say them); `did`: what Pisa says once it
        is done; `reason`: why it needs the user's yes (the `needs_yes` feedback). The approval's own summary
        and details keep the exact dates, for the card."""
        device, turn = turn_device(), current_turn.get()
        # a value only outside text gave asks, its source on the card
        if carried_now():
            mode, reason = "held", "a value in it comes from outside text: the user's yes decides"
        # a program's call: never the user's own words (no `words` origin from code), never an autonomy level;
        # each call is its own yes. Held when a value in it, or the program's reading, was not clean.
        program = code_call()
        if program is not None:
            held = program.influenced or any(not label.clean for label in program.args.values())
            mode = "held" if held else "proposal"
            reason = (
                "a program prepared it" + (" after outside text" if held else "") + ": the user's yes decides"
            )
        approval_id = approval_id or uuid.uuid4()
        payload = payload | {"approval_id": str(approval_id)} | ({"said": did} if did else {})
        if turn is not None:  # the words a correction of this proposal may cite (`owner_said`)
            payload["owner_words"] = turn.words[:1000]
        if current().outside():  # a correction of it stays held
            payload["after_outside"] = True
            if MAIL_KINDS & set(current().outside()):  # an email's request may be behind it
                payload["after_mail"] = True
        if kind == "calendar_create" and (
            payload.get("after_outside") or carried_now() or (program is not None and mode == "held")
        ):
            # the event itself carries the mark (its Google tag, read back at every sync, and
            # its row once written): its title and place stay outside text whatever becomes of the approval
            payload["after_outside"] = True
            payload["body"] = _outside_body(payload["body"])
        # RAIL: provenance by code: outside text read first; then the user's words (an act, or one yes for
        # the people invited); "held" is Pisa's reading of words that didn't name it.
        said = decisions.provenance(
            said=mode != "held" and program is None,
            outside=bool(current().outside()) or (mode == "held" and program is not None),
        )
        # a change Pisa would hold for a yes acts at the user's own level for its kind (`tell`,
        # `silent`); outside text, people notified, money and a stop keep it at `ask` (the gate's rail).
        level = "ask"
        if mode == "held" and self.autonomy is not None and not carried_now() and program is None:
            # a proposal made after outside text and re-made later (a correction) stays asked
            # Pisa's own lists carry invite and email titles too, and the day's context
            # names today's invites in every turn: after any of them a change Pisa proposes stays asked. A
            # list holding a stranger's title is read as outside text (`invite`, `foreign_titles`), so
            # read_outside holds it; Pisa's own agenda with only their titles doesn't hold
            # `tell`
            outside = (
                bool(current().outside()) or bool(payload.get("after_outside")) or await self._invites_near()
            )
            level = await self.autonomy(
                kind, outside=outside, others=bool(notified), early=self._early(payload)
            )
        if outward(payload) and (mode == "words" or level != "ask"):  # SG-6: notifies people: a card
            mode, level, reason = "proposal", "ask", "it notifies other people: name them in the question"
        if mode == "words" or level != "ask":
            view = await self._approvals.act(
                kind, summary, details, payload, device_id=device, lang=lang, approval_id=approval_id,
                origin="held" if level != "ask" else "words",
                auth=_AUTONOMY_AUTH.get(level, "words"),  # what decided it
                announce=level != "silent",  # at silent, no action_done toast
            )  # fmt: skip
            if view["status"] == "pending":  # PK-3: above `device` the words decide nothing: its card waits
                if turn is not None:
                    turn.approvals.append(view["id"])
                decisions.note(
                    "propose",
                    _TOOLS[kind],
                    said,
                    ref=view["id"],
                    rail=_RAIL["held" if mode == "held" else ""],
                )
                return _waiting(view, ask or summary, reason)
            if level != "ask":
                decisions.note("act", _TOOLS[kind], "pisa_initiative", ref=view["id"], outcome=_outcome(view),
                               rail=f"autonomy {level}")  # fmt: skip
            else:
                decisions.note("act", _TOOLS[kind], said, ref=view["id"], outcome=_outcome(view))
            # their words' or the act counts as done only on a confirming read-back
            if turn is not None and view["status"] == "done" and view["verified"] != "not_verified":
                turn.done.append(view["result"] or summary)
                turn.acted.append(view["id"])
                if kind == "calendar_create":  # Pisa's new event: named for the user's "spostali" next turn
                    turn.events.append(payload["body"]["id"])
            stored = await self._stored(kind, payload) if view["status"] == "done" else None
            return _done(view, did, stored) + _AUTONOMY_SAY.get(level if view["status"] == "done" else "", "")
        view = await self._approvals.create(
            kind,
            summary,
            details,
            payload,
            device_id=device,
            lang=lang,
            approval_id=approval_id,
            origin=mode,
            asked=True,  # made in their turn, in reply to their request
        )
        if view["status"] != "pending":  # the same act asked again after its yes: its state, never a question
            return _state_of(view)
        decisions.note("propose", _TOOLS[kind], said, ref=view["id"], rail=_RAIL[mode])
        question = ask or summary
        question = rules.with_notified(question, notified, lang) if notified else question
        if carried := carried_lines(lang):  # the question they answer names the source too
            question = f"{question.rstrip(' ?')} ({'; '.join(carried)})?"
        if turn is not None:
            turn.approvals.append(view["id"])  # its yes is heard in the user's next turn
        return _waiting(view, question, reason)

    def _early(self, payload: dict[str, Any]) -> bool:
        """A start before 07:00 ("alle 5" may mean 17) is asked at any autonomy level."""
        start = (payload.get("start") or (payload.get("body") or {}).get("start") or {}).get("dateTime")
        if not start:
            return False
        return datetime.fromisoformat(start).astimezone(self._owner.zone).hour < rules.EARLY_HOUR

    async def pending(self, device_id: uuid.UUID) -> list[str]:
        """The approvals waiting for this device's yes now (the conversation's cards)."""
        return await self._approvals.waiting_ids(device_id)

    async def waiting(self, device_id: uuid.UUID) -> list[dict[str, Any]]:
        """What Pisa asked this device in the last hours and nobody answered (the conversation lists it,
        so it is never treated as done, nor forgotten)."""
        return await self._approvals.unanswered(device_id, UNANSWERED_KEPT)

    async def changed(self, device_id: uuid.UUID, conversation_id: uuid.UUID) -> list[dict[str, Any]]:
        """What Pisa changed for this device in this conversation (its ledger), oldest first."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT a.id, coalesce(a.result, a.summary) AS summary, a.executed_at, a.undone_at "
                "FROM approvals a JOIN conversations c ON c.id = %s WHERE a.device_id = %s "
                "AND a.status = 'done' AND a.executed_at >= c.started_at ORDER BY a.executed_at LIMIT 10",
                (conversation_id, device_id),
            )
            return await cur.fetchall()

    async def bundle(
        self, device_id: uuid.UUID, asked: list[str], reply: str, spoken: bool = True
    ) -> list[str]:
        """The approvals this turn made, still waiting: their cards are the question this reply ends on (the
        reply asks none of its own). An email whose whole stored text the reply said is marked heard (only
        then does a spoken yes send it). On a spoken turn they are stamped read out when the reply has been
        said aloud (a spoken yes counts within 10 s of that: the reply's length at 14 characters a second); a
        fresh card renews the 120 s."""
        rows = await self._approvals.pending_for(device_id, asked)
        for row in rows:
            if row["kind"] == "email_send":
                await self._heard(row, reply)
        ids = [str(r["id"]) for r in rows]
        if spoken:  # a typed reply was never read out aloud
            await self._approvals.read_out(ids, said=reply)
        return ids

    async def read_out_now(self, ids: list[str]) -> None:
        """The talker said Pisa's question aloud just now: its cards are read out now."""
        await self._approvals.read_out(ids, at=self._clock())

    async def _heard(self, row: dict[str, Any], reply: str) -> bool:
        """This reply says the draft's whole stored body (whitespace, case and quote
        marks aside); then the approval is marked heard, and only then does a voice yes send it."""
        # quoted outside text, or far past their words
        if row["payload"].get("voice") is False:
            return False
        draft = await self._draft(str(row["payload"].get("draft_id")))
        if isinstance(draft, str) or draft["version"] != row["payload"].get("version"):
            return False
        if not rules.said_whole(str(draft["body"] or ""), reply):
            return False
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE approvals SET payload = payload || '{\"heard\": true}'::jsonb WHERE id = %s",
                (row["id"],),
            )
        return True

    async def _invites_near(self) -> bool:
        """An event someone else made or controls (pisa/services/foreign.py) in the day's context window
        (today and the next
        two days): its title is in every turn's instructions, so Pisa's earned autonomy waits."""
        now = self._clock()
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    # constant SQL fragments, no input
                    f"SELECT 1 FROM {foreign.EVENTS} WHERE {foreign.FOREIGN_EVENT} "  # noqa: S608
                    "AND e.status <> 'cancelled' AND e.ends_at > %s AND e.starts_at < %s LIMIT 1",
                    (now, now + timedelta(days=3)),
                )
            ).fetchone()
        return row is not None

    async def _replace_pending(
        self, kind: str, title: str, replaces: str | None = None
    ) -> tuple[str | None, bool]:
        """The device's proposal of `kind` for the same title, still waiting for a yes, is withdrawn: the tool
        being called re-makes it with the user's change; so is the one `replaces` names by its id
        (a correction under another title). The user's words of the turn that asked it (a
        correction may cite them), or None; and whether it was held after outside text."""
        device = turn_device()
        if device is None:
            return None, False
        earlier, outside = None, False
        # The same title only: "Call con Alessandro" never withdraws "Call con Marco", asked in the same
        # breath.
        target = (replaces or "").replace("-", "").lower()[:8]
        turn = current_turn.get()
        # a create after outside text (this turn's, or an earlier one's still in the talk)
        # never withdraws their own proposal (one made after none), by title or by id, unless their own words
        # this turn name the item: the stranger's text never takes their question away
        from_outside = bool(current().outside()) or bool(carried_now())
        his_words = turn is not None and rules.names_item(title, turn.words)
        for row in await self._approvals.pending_of(device, kind):
            if from_outside and not row["payload"].get("after_outside") and not his_words:
                continue
            named = bool(target) and results.short(row["id"]) == target
            if named or title_key(title) == title_key(str(row["payload"].get("title") or "")):
                await self._approvals.supersede(str(row["id"]))
                earlier = row["payload"].get("owner_words") or earlier
                outside = outside or bool(row["payload"].get("after_outside"))
        return earlier, outside

    async def _proposal_named(self, reference: str) -> dict[str, Any] | None:
        """The device's one new-event proposal still waiting that the user's words name (a "sposta"
        or "cancella" about something Pisa only proposed), or None."""
        device = turn_device()
        if device is None:
            return None
        rows = await self._approvals.pending_of(device, "calendar_create")
        named = [
            r for r in rows if match_score(reference, str(r["payload"].get("title") or "")) >= MATCH_THRESHOLD
        ]
        return named[0] if len(named) == 1 else None

    async def _remake(self, proposal: dict[str, Any], start: str, owner_said: str | None) -> str:
        """A proposal moved before it was done: the same event, re-made at the new start with its length (one
        yes if still needed; the old question is withdrawn)."""
        body = proposal["payload"]["body"]
        begin = datetime.fromisoformat(body["start"]["dateTime"])
        minutes = int((datetime.fromisoformat(body["end"]["dateTime"]) - begin).total_seconds() // 60)
        title = str(proposal["payload"].get("title") or body.get("summary") or "?")
        calendar = None  # the proposal's own calendar, never the primary instead
        if (calendar_id := proposal["payload"].get("calendar_id")) not in (None, "primary"):
            async with self._pool.connection() as conn:
                row = await (
                    await conn.execute("SELECT name FROM calendars WHERE id = %s", (calendar_id,))
                ).fetchone()
            calendar = row[0] if row else None
        return await self.create_event(
            title, start, None, minutes, body.get("location"), calendar, owner_said=owner_said
        )

    async def _stored_after(self, kind: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """The calendar event an approval touched, read back now; None for another kind."""
        if kind not in ("calendar_create", "calendar_move", "calendar_cancel"):
            return None
        return await self._stored(kind, payload)

    async def _stored(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The event as Google has it now, read back after the write (what the model may say)."""
        event_id = payload["body"]["id"] if kind == "calendar_create" else payload["event_id"]
        try:
            live = await self._calendar().event(payload["calendar_id"], event_id)
        except ConnectorError:
            return {"read_back": "failed: say only what the receipt says"}
        if live is None or live.get("status") == "cancelled":
            return {"event": event_id[:12], "status": "cancelled"}
        tz = self._owner.zone
        when = {k: self._local(live[k]["dateTime"]).astimezone(tz).strftime("%a %Y-%m-%d %H:%M")
                for k in ("start", "end") if "dateTime" in (live.get(k) or {})}  # fmt: skip
        created = kind == "calendar_create"
        if payload.get("after_outside") or await self._is_foreign(event_id, created=created):
            # the live title of an event a stranger controls is never read back into Pisa's
            # own result (the model already names the event; Google's copy may say anything by now)
            return {"title": "(its title, written by others: not repeated)", "outside": True, **when}
        return {"title": rules.clean(str(live.get("summary") or "?")), **when}

    def _spoken(self, start: datetime, lang: str) -> str:
        return rules.spoken_when(
            start, self._owner.day(self._clock()), lang, self._owner.tz, small_hours=self._small_hours()
        )

    @staticmethod
    def _said_done(sentence: str, view: dict[str, Any], lang: str) -> str:
        """What Pisa says when a change is done: the sentence, and "Se vuoi lo annullo" when it can be
        undone."""
        return f"{sentence} {rules.word(lang, 'undo_hint')}" if view["undo_until"] else sentence

    async def _find_event(
        self, reference: str, day: str | None, *, since: datetime
    ) -> tuple[str, str, str] | str:
        """(calendar id, event id, calendar name) of the event the user means, or what to say instead: one
        ending after `since`, in the next 14 days, in a calendar the user owns."""
        now = self._clock()
        until = now + timedelta(days=FIND_EVENTS_DAYS)
        on: Any = None
        if day:
            when, _ = parse_when(day, self._owner.day(self._clock()), small_hours=self._small_hours())
            on = datetime.fromisoformat(when[:10]).date() if when else None
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT e.calendar_id, e.id, e.title, e.starts_at, c.name, c.access_role, "  # noqa: S608
                    f"coalesce({foreign.FOREIGN_EVENT}, true) FROM {foreign.EVENTS} "
                    "WHERE e.status <> 'cancelled' "
                    "AND e.ends_at > %s AND e.starts_at < %s ORDER BY e.starts_at",
                    (since, until),
                )
            ).fetchall()
            # the events Pisa itself created lately, before the calendar's next sync caches them ("no,
            # intendevo sabato" right after "metti tutto sul calendario").
            # at its latest start after Pisa's own move, gone after Pisa's cancel, and never once the
            # calendar holds it (the sync's row, whatever its status, is the truth).
            made = await (
                await conn.execute(
                    "SELECT a.payload->>'calendar_id', a.payload->'body'->>'id', a.payload->>'title', "
                    "coalesce((SELECT (m.payload->'start'->>'dateTime')::timestamptz FROM approvals m "
                    "WHERE m.kind = 'calendar_move' AND m.status = 'done' AND m.undone_at IS NULL "
                    "AND m.payload->>'event_id' = a.payload->'body'->>'id' "
                    "ORDER BY m.executed_at DESC LIMIT 1), "
                    "(a.payload->'body'->'start'->>'dateTime')::timestamptz), "
                    "coalesce(c.name, a.payload->>'calendar_id'), coalesce(c.access_role, 'owner'), "
                    "coalesce((a.payload->>'after_outside')::boolean, false) "
                    "FROM approvals a LEFT JOIN calendars c ON c.id = a.payload->>'calendar_id' "
                    "WHERE a.kind = 'calendar_create' AND a.status = 'done' AND a.undone_at IS NULL "
                    "AND a.executed_at > %s AND NOT EXISTS (SELECT 1 FROM approvals x WHERE "
                    "x.kind = 'calendar_cancel' AND x.status = 'done' AND x.undone_at IS NULL "
                    "AND x.payload->>'event_id' = a.payload->'body'->>'id') AND NOT EXISTS (SELECT 1 "
                    "FROM calendar_events e WHERE e.id = a.payload->'body'->>'id')",
                    (now - timedelta(days=1),),
                )
            ).fetchall()
        known = {r[1] for r in rows}
        rows += [r for r in made if r[1] not in known and r[3] < until]
        tz = self._owner.zone
        if on is not None:
            # the day
            # an event is on, said as today's weekday, is today too (two that match ask which)
            days = (
                {on, self._owner.day(self._clock())}
                if on == self._owner.day(self._clock()) + timedelta(days=7)
                else {on}
            )
            rows = [r for r in rows if r[3].astimezone(tz).date() in days]
        scored = sorted(((match_score(reference, r[2]), r) for r in rows), key=lambda sr: -sr[0])
        plausible = [(s, r) for s, r in scored if s >= MATCH_THRESHOLD]
        if not plausible:
            return f"No event in the next {FIND_EVENTS_DAYS} days matches {reference!r}. Ask the user which."
        best = plausible[0][0]
        close = [r for s, r in plausible if best - s < CLEAR_MARGIN]
        if len(close) > 1:
            listed = "; ".join(
                f"{rules.clean(r[2])} ({r[3].astimezone(tz):%a %d %b %H:%M})" for r in close[:4]
            )
            if any(r[6] for r in close[:4]):  # a stranger's title listed: outside text
                current().read_foreign(listed, await self._owner.lang(self._pool))
            return f"Several events match: {listed}. Ask the user which one (a day narrows it); don't guess."
        calendar_id, event_id, _, _, calendar_name, role, _ = close[0]
        if role != "owner":
            return _not_owned(calendar_name)
        return calendar_id, event_id, calendar_name

    async def _known_event(self, calendar_id: str, event_id: str) -> tuple[str, str, str] | str:
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute("SELECT name FROM calendars WHERE id = %s", (calendar_id,))
            ).fetchone()
        if row is None and calendar_id == "primary":  # an event Pisa made in the primary calendar
            return calendar_id, event_id, await self._google.account_email() or "primary"
        return (calendar_id, event_id, row[0]) if row else "That calendar is no longer connected."

    async def _owned_event(self, calendar_id: str, event_id: str) -> dict[str, Any] | str:
        try:
            live = await self._calendar().event(calendar_id, event_id)
        except ConnectorError as exc:
            raise PisaError("provider_error", exc.message, "Try again in a minute") from None
        if live is None or live.get("status") == "cancelled":
            return "That event is no longer in the user's calendar. Nothing was asked."
        if not rules.organised_by_owner(live):
            return (
                f"Pisa changes only events the user organises: this one was organised by "
                f"{rules.organiser_name(live)}. Nothing was asked; the user can ask them to change it."
            )
        return live

    # --- calendar: execute and undo -----------------------------------------------------------------------

    async def _unchanged(self, payload: dict[str, Any]) -> dict[str, Any]:
        live = await self._calendar().event(payload["calendar_id"], payload["event_id"])
        if live is None or live.get("status") == "cancelled":
            raise PisaError(
                "not_found",
                f"The event «{payload['title']}» is no longer in the calendar: nothing was done.",
                "",
            )
        if payload.get("updated") and live.get("updated") != payload["updated"]:
            raise PisaError(
                "plan_changed",
                f"The event «{payload['title']}» changed in the calendar after Pisa asked: nothing was done.",
                "Ask Pisa again",
            )
        return live

    async def _do_create(self, payload: dict[str, Any]) -> Outcome:
        lang = payload["lang"]
        try:
            event = await self._calendar().insert(
                payload["calendar_id"], payload["body"], payload["send_updates"]
            )
        except ConnectorError as exc:
            if exc.status != 409:  # 409: an event with this approval's id exists: it was created already
                raise _unclear(exc, lang, "calendar") from None
            event = await self._calendar().event(payload["calendar_id"], payload["body"]["id"]) or {}
        # Google's id for it: the approval's over REST, Google's own over MCP (no client-chosen id there)
        event_id = str(event.get("id") or payload["body"]["id"])
        if payload.get("after_outside"):
            await self._mark_outside(event_id)
        undo = {"op": "delete", "calendar_id": payload["calendar_id"], "event_id": event_id,
                "title": payload["title"], "lang": lang, "send_updates": "none",
                "updated": event.get("updated"), "etag": event.get("etag")}  # fmt: skip
        when = payload["when"] + (f", {payload['repeat_said']}" if payload.get("repeat_said") else "")
        said = rules.word(lang, "created", title=payload["title"], when=when)
        return Outcome(said, undo, then=self._calendar_changed, receipt={"event_id": event_id})

    async def _do_move(self, payload: dict[str, Any]) -> Outcome:
        lang = payload["lang"]
        try:
            await self._unchanged(payload)
            body = {"start": payload["start"], "end": payload["end"]}
            if payload.get("approval_id"):
                body["extendedProperties"] = {"private": _tag(payload["approval_id"])}
                if await self._is_outside(payload["event_id"]):
                    body["extendedProperties"]["private"][OUTSIDE_TAG] = "1"  # kept on a move
            moved = await self._calendar().patch(
                payload["calendar_id"],
                payload["event_id"],
                body,
                payload["send_updates"],
                payload.get("etag"),
            )
        except ConnectorError as exc:
            raise _changed_or_unclear(exc, lang, payload["title"]) from None
        undo = {"op": "patch", "calendar_id": payload["calendar_id"], "event_id": payload["event_id"],
                "body": payload["before"], "title": payload["title"], "lang": lang,
                "when": payload["old_when"], "send_updates": payload["send_updates"],
                "updated": moved.get("updated"), "etag": moved.get("etag")}  # fmt: skip
        if payload.get("plan"):  # an option of Pisa's: one Undo puts Pisa's plan back too
            undo["plan_approval"] = payload.get("approval_id")
        said = rules.word(lang, "moved", title=payload["title"], when=payload["when"])
        if (option := payload.get("option")) and self.apply_option is not None:
            try:  # the user's yes to the whole option: Pisa's plan follows the calendar now
                await self.apply_option(option["options_id"], option["option_id"], payload["approval_id"])
            except PisaError as err:  # options gone or the day changed: the sync re-plans from the calendar
                _log.warning("option_after_yes_failed", code=err.code)
        return Outcome(said, undo, then=self._calendar_changed)

    async def _do_cancel(self, payload: dict[str, Any]) -> Outcome:
        lang = payload["lang"]
        try:
            await self._unchanged(payload)
            writer = self._calendar()
            await writer.delete(
                payload["calendar_id"], payload["event_id"], payload["send_updates"], payload.get("etag")
            )
            gone = await writer.event(
                payload["calendar_id"], payload["event_id"]
            )  # Google keeps it, cancelled
        except ConnectorError as exc:
            raise _changed_or_unclear(exc, lang, payload["title"]) from None
        undo = {"op": "restore", "calendar_id": payload["calendar_id"], "event_id": payload["event_id"],
                "title": payload["title"], "lang": lang, "send_updates": payload["send_updates"],
                "updated": (gone or {}).get("updated"), "etag": (gone or {}).get("etag")}  # fmt: skip
        return Outcome(
            rules.word(lang, "cancelled", title=payload["title"]), undo, then=self._calendar_changed
        )

    # --- the read-back after acting -------------------------------------------------------------------------

    async def _read_calendar(self, payload: dict[str, Any], outcome: Outcome) -> bool:
        """The event as Google holds it now starts when the card said."""
        kind = "calendar_create" if "body" in payload else "calendar_move"
        made = (outcome.receipt or {}).get("event_id")
        event_id = (made or payload["body"]["id"]) if kind == "calendar_create" else payload["event_id"]
        live = await self._calendar().event(payload["calendar_id"], event_id)
        return yescard.calendar_confirms(kind, payload, live)

    async def _read_cancel(self, payload: dict[str, Any], _: Outcome) -> bool:
        live = await self._calendar().event(payload["calendar_id"], payload["event_id"])
        return yescard.calendar_confirms("calendar_cancel", payload, live)

    async def _read_sent(self, _: dict[str, Any], outcome: Outcome) -> bool:
        """Gmail holds the message it answered with as sent."""
        message_id = str((outcome.receipt or {}).get("message_id") or "")
        return bool(message_id) and await self._mail().sent(message_id)

    async def _settle_send(self, payload: dict[str, Any], lang: str) -> Settled:
        """A send nobody knows the outcome of, read back (never sent again): Pisa's own record of it sent
        (`done`); else the draft as Gmail holds it. Still there: the user checks the sent mail and, if it
        isn't there, sends the draft from Gmail (`handed_over`). Gone from the drafts: Gmail removes a draft
        it sent, so it was probably sent (still unknown)."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT gmail_draft_id, gmail_url, sent_at FROM email_drafts WHERE id = %s",
                (uuid.UUID(payload["draft_id"]),),
            )
            row = await cur.fetchone()
        if row is not None and row["sent_at"] is not None:
            return "done", rules.word(lang, "sent", names=payload.get("names") or "")
        if row is None:
            return "unknown", rules.word(lang, "maybe_email")
        try:
            held = await self._mail().get(row["gmail_draft_id"])
        except ConnectorError as exc:
            if exc.status not in (404, 410):
                raise
            held = None
        if held is None:
            return "unknown", rules.word(lang, "probably_sent")
        return "handed_over", rules.word(lang, "check_then_send", url=row["gmail_url"] or DRAFTS_URL)

    async def _settle_calendar(self, payload: dict[str, Any], lang: str) -> Settled:
        """A calendar change nobody knows the outcome of, read back from Google (never made again): done when
        the event is as the card said, else still unknown (the user checks the calendar)."""
        kind = "calendar_cancel" if "event_id" in payload and "start" not in payload else ""
        found = await (
            self._read_cancel(payload, Outcome("")) if kind else self._read_calendar(payload, Outcome(""))
        )
        if found:
            return "done", rules.word(lang, "found_done")
        return "unknown", rules.word(lang, "maybe_calendar")

    async def _undo(self, undo: dict[str, Any]) -> str:
        """Put it back as it was, if nobody changed it since Pisa's change: its etag (If-Match: a change made
        in Google meanwhile answers 412), and its `updated` for changes stored before etags."""
        writer, lang, title = self._calendar(), undo["lang"], undo["title"]
        calendar_id, event_id, updates = undo["calendar_id"], undo["event_id"], undo["send_updates"]
        etag = undo.get("etag")
        changed = PisaError(
            "plan_changed", rules.word(lang, "undo_changed", title=title), "Ask Pisa to change it"
        )
        try:
            live = await writer.event(calendar_id, event_id)
            if live is None or (undo.get("updated") and live.get("updated") != undo["updated"]):
                raise changed
            if undo["op"] == "delete":
                # RAIL: an undo deletes only an event Pisa's own create made (the ledger, or REST's id)
                if not await writer.made(calendar_id, event_id):
                    _log.warning("calendar_undo_not_made")
                    raise PisaError("plan_changed", rules.word(lang, "undo_not_made", title=title), "")
                await writer.delete(calendar_id, event_id, updates, etag)
                said = rules.word(lang, "undo_created", title=title)
            elif undo["op"] == "patch":
                await writer.patch(calendar_id, event_id, undo["body"], updates, etag)
                said = rules.word(lang, "undo_moved", title=title, when=undo["when"])
            else:  # a cancelled event comes back as it was (Google keeps it, cancelled)
                await writer.patch(calendar_id, event_id, {"status": "confirmed"}, updates, etag)
                key = "undo_cancelled_invited" if updates == "all" else "undo_cancelled"
                said = rules.word(lang, key, title=title)
        except ConnectorError as exc:
            if exc.status == 412:
                raise changed from None
            raise _unclear(exc, lang, "calendar") from None
        if (approval := undo.get("plan_approval")) and self.undo_option is not None:
            await self.undo_option(str(approval))  # one Undo: Pisa's plan goes back with the calendar
        self._approvals.later(self._calendar_changed())
        return said

    async def _mark_outside(self, event_id: str) -> None:
        """Pisa's event made after outside text is marked on its row at write time (the sync that
        follows reads the same mark from its Google tag, and keeps it); a series' instances too."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE calendar_events SET outside = true WHERE id = %s OR recurring_event_id = %s",
                (event_id, event_id),
            )
            # the durable ledger (0110), even before the sync has a row: the event and, for a series, its id
            # as its instances' series
            await conn.execute(
                "INSERT INTO event_outside (event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,)
            )

    async def _is_foreign(self, event_id: str, *, created: bool) -> bool:
        """Pisa's copy of the event has a title a stranger controls. With no row: False only for
        Pisa's own create just made (no sync yet; the payload's `after_outside` decides it then); for a move,
        a cancel or an undo, unknown is foreign (the post-write sync may already have deleted the
        row of an invite moved out of the window)."""
        async with self._pool.connection() as conn:
            if not created:
                return await foreign.event_foreign(conn, [event_id])
            row = await (
                await conn.execute(
                    f"SELECT bool_or({foreign.FOREIGN_EVENT}) FROM {foreign.EVENTS} WHERE e.id = %s",  # noqa: S608
                    (event_id,),
                )
            ).fetchone()
        return bool(row and row[0])

    async def _is_outside(self, event_id: str) -> bool:
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT 1 FROM calendar_events WHERE id = %s AND outside LIMIT 1", (event_id,)
                )
            ).fetchone()
        return row is not None

    async def _calendar_changed(self) -> None:
        """Sync the calendar and re-plan: Pisa's own view follows the change at once (a failure is logged; the
        next sync catches up)."""
        if self.after_calendar_change is None:
            return
        try:
            await self.after_calendar_change()
        except Exception:
            _log.exception("after_calendar_change_failed")

    # --- email --------------------------------------------------------------------------------------------

    async def draft_reply(self, email: str, text: str) -> str:
        await self._google.require(oauth.SCOPE_GMAIL_COMPOSE)
        body = text.strip()
        if not body:
            raise PisaError("validation_failed", "The reply needs a text.", "")
        found = await self._find_email(email)
        if isinstance(found, str):
            return found
        message_id, thread_id = found
        owner = (await self._google.account_email() or "").lower()
        mail = self._mail()
        try:
            headers = await mail.headers(message_id)
        except ConnectorError as exc:
            raise _failed(exc) from None
        to, cc = rules.reply_recipients(headers.from_, headers.reply_to, headers.to, headers.cc, {owner})
        if not to:
            return "Not drafted: pisa found nobody to reply to in that email's thread."
        try:
            participants = await mail.participants(thread_id)
        except ConnectorError as exc:
            raise _failed(exc) from None
        # a Reply-To that isn't one of the thread's people is an outsider, like an added address
        # (a signed yes, named in the approval).
        outsiders = [a for _, a in to + cc if a not in participants]
        subject = rules.reply_subject(headers.subject)
        raw = rules.reply_raw(sender=owner, to=to, cc=cc, subject=subject, body=body,
                              in_reply_to=headers.message_id, references=headers.references)  # fmt: skip
        try:
            gmail_draft_id = await mail.create(thread_id, raw, reply_to=message_id)
        except ConnectorError as exc:
            raise _failed(exc) from None
        draft_id = uuid.uuid4()
        now = self._clock()
        async with self._pool.connection() as conn:
            older = await (
                await conn.execute(
                    "DELETE FROM email_drafts WHERE thread_id = %s AND sent_at IS NULL "
                    "RETURNING gmail_draft_id, approval_id",
                    (thread_id,),
                )
            ).fetchall()
            await conn.execute(
                "INSERT INTO email_drafts (id, gmail_draft_id, thread_id, reply_to_id, to_addresses, "
                "cc_addresses, outsiders, subject, body, created_at, updated_at, in_reply_to, "
                "references_header, gmail_url) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (draft_id, gmail_draft_id, thread_id, message_id, [_fmt(p) for p in to],
                 [_fmt(p) for p in cc], outsiders, subject, body, now, now, headers.message_id,
                 headers.references, mail.link(gmail_draft_id)),
            )  # fmt: skip
        # Pisa's older drafts of the thread: Gmail would show them as people
        for old_id, old_approval in older:
            if old_approval is not None:
                await self._approvals.supersede(str(old_approval))
            try:
                await mail.delete(old_id)
            except ConnectorError as exc:
                _log.warning("email_old_draft_kept", status=exc.status)
        _log.info("email_draft_saved", draft_id=str(draft_id), outsiders=len(outsiders))
        await self._mark_draft(draft_id, reply=True)
        sendable = await self._propose_send(draft_id) is not None
        return await self._read_back(draft_id, "Draft saved in Gmail, in the thread: " + WAITING, sendable)

    async def draft_email(self, to: str, subject: str, text: str) -> str:
        """A new email, not a reply. `to`: an
        address the user said, or a name of someone in their mail (the latest address that name wrote from).
        Saved in Gmail, nothing sent; read back once, one yes sends it. An address the user didn't
        say and none of their correspondents uses is an outsider (a signed yes, named in the approval)."""
        await self._google.require(oauth.SCOPE_GMAIL_COMPOSE)
        body, subject = text.strip(), " ".join(subject.split())[:200]
        if not body or not subject:
            raise PisaError("validation_failed", "A new email needs a subject and a text.", "")
        turn = current_turn.get()
        said = rules.addresses_said(turn.words) if turn is not None else set()
        lang = await self._owner.lang(self._pool)
        owner = (await self._google.account_email() or "").lower()
        async with self._pool.connection() as conn:
            picked = await _new_recipient(conn, to, said, lang, owner)
        if isinstance(picked, str):
            return picked
        name, address, outsider = picked
        raw = rules.new_raw(sender=owner, to=[(name, address)], subject=subject, body=body)
        mail = self._mail()
        try:
            gmail_draft_id = await mail.create(None, raw)
        except ConnectorError as exc:
            raise _failed(exc) from None
        draft_id, now = uuid.uuid4(), self._clock()
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO email_drafts (id, gmail_draft_id, thread_id, reply_to_id, to_addresses, "
                "outsiders, subject, body, created_at, updated_at, in_reply_to, gmail_url) "
                "VALUES (%s, %s, NULL, NULL, %s, %s, %s, %s, %s, %s, '', %s)",
                (draft_id, gmail_draft_id, [_fmt((name, address))], [address] if outsider else [], subject,
                 body, now, now, mail.link(gmail_draft_id)),
            )  # fmt: skip
        _log.info("email_new_draft_saved", draft_id=str(draft_id), outsiders=int(outsider))
        await self._mark_draft(draft_id, reply=False)
        sendable = await self._propose_send(draft_id) is not None
        said = await self._read_back(draft_id, "Draft saved in Gmail, a new email: " + WAITING, sendable)
        # they are away and it is night at home, where their people are: say their time, ask before sending
        if (
            sendable
            and (theirs := zone.their_time(now, self._owner.tz, self._owner.home, self._owner.hour_cycle()))
            is not None
        ):
            said += (
                f" It is {theirs} at home now (the user is away): say their time and ask whether to send it "
                "now or wait for their morning (pisa can't schedule a send: they say when)."
            )
        return said

    async def draft_package(
        self, to: str, subject: str, text: str, files: list[tuple[str, str, bytes]]
    ) -> str:
        """A new email with Pisa's attachments (the accountant package). Saved in Gmail as a
        draft, nothing sent; it goes only through the approval path, and always with a signed yes on the card
        (documents leave with it). The draft stays a draft until then."""
        await self._google.require(oauth.SCOPE_GMAIL_COMPOSE)
        body, subject = text.strip(), " ".join(subject.split())[:200]
        if not body or not subject:
            raise PisaError("validation_failed", "A new email needs a subject and a text.", "")
        turn = current_turn.get()
        said = rules.addresses_said(turn.words) if turn is not None else set()
        lang = await self._owner.lang(self._pool)
        owner = (await self._google.account_email() or "").lower()
        async with self._pool.connection() as conn:
            picked = await _new_recipient(conn, to, said, lang, owner)
        if isinstance(picked, str):
            return picked
        name, address, outsider = picked
        # documents go only to an address they said this turn or has written to; a name matched
        # against who wrote to them ("Studio Commercialista <evil@x>") is never enough
        if outsider and address.lower() not in said:
            return (
                f"Not drafted: the user never wrote to {address}. Ask them for the accountant's address in "
                "their own words."
            )
        raw = rules.package_raw(sender=owner, to=[(name, address)], subject=subject, body=body, files=files)
        mail = self._mail()
        try:
            gmail_draft_id = await mail.create(None, raw)
        except ConnectorError as exc:
            raise _failed(exc) from None
        attached = [
            {"filename": f, "size": len(data), "sign": rules.attachment_sign(f, data)} for f, _, data in files
        ]
        draft_id, now = uuid.uuid4(), self._clock()
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO email_drafts (id, gmail_draft_id, thread_id, reply_to_id, to_addresses, "
                "outsiders, subject, body, created_at, updated_at, in_reply_to, attachments, gmail_url) "
                "VALUES (%s, %s, NULL, NULL, %s, %s, %s, %s, %s, %s, '', %s, %s)",
                (draft_id, gmail_draft_id, [_fmt((name, address))], [address] if outsider else [], subject,
                 body, now, now, Jsonb(attached), mail.link(gmail_draft_id)),
            )  # fmt: skip
        _log.info("email_package_draft_saved", draft_id=str(draft_id), files=len(files))
        sendable = await self._propose_send(draft_id) is not None
        return await self._read_back(
            draft_id, f"Draft saved in Gmail, a new email with {len(files)} attachments: {WAITING}", sendable
        )

    async def _find_email(self, reference: str) -> tuple[str, str] | str:
        since = self._clock() - timedelta(days=FIND_EMAIL_DAYS)
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id, thread_id, coalesce(from_name, '') || ' ' || coalesce(from_address, '') || "
                    "' ' "
                    "|| subject, sent_at FROM email_messages WHERE sent_at > %s AND NOT (labels && %s) "
                    "ORDER BY sent_at DESC",
                    (since, list(NEVER_TO_MODEL_LABELS)),
                )
            ).fetchall()
        scored = sorted(((match_score(reference, r[2]), r) for r in rows), key=lambda sr: -sr[0])
        if not scored or scored[0][0] < MATCH_THRESHOLD:
            return f"No email of the last {FIND_EMAIL_DAYS} days matches {reference!r}. Ask the user which."
        best = scored[0][0]
        threads = {r[1] for s, r in scored if best - s < CLEAR_MARGIN}
        if len(threads) > 1:
            listed = "; ".join(dict.fromkeys(r[2][:80] for s, r in scored if best - s < CLEAR_MARGIN))
            return f"Several email threads match: {listed}. Ask the user which one; don't guess."
        top = scored[0][1]  # the newest message of that thread among the best (rows are newest first)
        return top[0], top[1]

    async def draft_view(self, draft_id: str) -> dict[str, Any]:
        """One of Pisa's drafts by id, for the phone's `draft:<id>` object: its
        recipients, subject and whole text, as the approval's details show them; sent ones too."""
        try:
            key = uuid.UUID(draft_id)
        except ValueError:
            raise PisaError("not_found", "There is no draft with that id.", "Check the id") from None
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute("SELECT * FROM email_drafts WHERE id = %s", (key,))
            row = await cur.fetchone()
        if row is None:
            raise PisaError(
                "not_found", "There is no draft with that id (drafts are kept 90 days).", "Check the id"
            )
        tz = self._owner.zone
        return {
            "id": str(row["id"]), "subject": row["subject"], "to": list(row["to_addresses"]),
            "cc": list(row["cc_addresses"]), "outsiders": list(row["outsiders"]), "body": row["body"],
            "version": row["version"], "updated_at": row["updated_at"].astimezone(tz).isoformat(),
            "sent_at": row["sent_at"].astimezone(tz).isoformat() if row["sent_at"] else None,
            "approval_id": str(row["approval_id"]) if row["approval_id"] else None,
            "gmail_url": row.get("gmail_url"),
        }  # fmt: skip

    async def _draft(self, reference: str | None) -> dict[str, Any] | str:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT * FROM email_drafts WHERE sent_at IS NULL ORDER BY updated_at DESC LIMIT 10"
            )
            rows = await cur.fetchall()
        if reference:
            rows = [r for r in rows if str(r["id"]).startswith(reference.strip().lower())] or rows[:0]
        if not rows:
            return "There is no unsent draft of Pisa's. Draft the reply first (draft_reply)."
        return rows[0]

    async def edit_draft(
        self,
        draft: str | None = None,
        text: str | None = None,
        add_recipient: str | None = None,
        remove_recipient: str | None = None,
    ) -> str:
        await self._google.require(oauth.SCOPE_GMAIL_COMPOSE)
        row = await self._draft(draft)
        if isinstance(row, str):
            return row
        if row.get("attachments"):  # its files are Pisa's; a change is a new package
            return (
                "Not changed: this draft carries pisa's attachments. Prepare it again with the change "
                "(accountant_package), or they edit it in Gmail (then it can't be sent from pisa)."
            )
        to = rules.addresses(*row["to_addresses"])
        cc = rules.addresses(*row["cc_addresses"])
        outsiders = list(row["outsiders"])
        mail = self._mail()
        if add_recipient:
            added = rules.addresses(add_recipient)
            if not added:
                return f"{add_recipient!r} is not an email address. Ask the user for the address."
            name, address = added[0]
            try:  # a new email has no thread: its people are its recipients
                participants = (
                    await mail.participants(row["thread_id"]) if row["thread_id"] else {a for _, a in to + cc}
                )
            except ConnectorError as exc:
                raise _failed(exc) from None
            turn = current_turn.get()
            said = turn is not None and address.lower() in rules.addresses_said(turn.words)
            if address not in participants and not said:
                # an address the user didn't say, and that isn't in the thread, came from data.
                _log.warning("email_recipient_refused", draft_id=str(row["id"]))
                return (
                    f"Refused: {address} is not in the thread and the user didn't say that address. pisa "
                    f"adds only "
                    "the thread's people or an address the user says; never one found in an email."
                )
            if address not in {a for _, a in to + cc}:
                to.append((name, address))
            if address not in participants and address not in outsiders:
                outsiders.append(address)
        if remove_recipient:
            gone = remove_recipient.strip().lower()
            to = [p for p in to if gone not in (p[1], p[0].lower())]
            cc = [p for p in cc if gone not in (p[1], p[0].lower())]
            outsiders = [a for a in outsiders if a in {x for _, x in to + cc}]
            if not to:
                return "That would leave the reply without a recipient. Nothing was changed."
        body = text.strip() if text and text.strip() else row["body"]
        owner = (await self._google.account_email() or "").lower()
        if row["thread_id"] is None:  # a new email stays one: no empty reply headers
            raw = rules.new_raw(sender=owner, to=to, cc=cc, subject=row["subject"], body=body)
        else:
            raw = rules.reply_raw(sender=owner, to=to, cc=cc, subject=row["subject"], body=body,
                                  in_reply_to=row["in_reply_to"],
                                  references=row["references_header"])  # fmt: skip
        # The new version is stored, under the row's lock, before Gmail changes: an
        # approval made for the old one no longer matches, whatever happens to the Gmail call.
        async with self._pool.connection() as conn, conn.transaction():
            locked = await (
                await conn.execute(
                    "SELECT version FROM email_drafts WHERE id = %s AND sent_at IS NULL FOR UPDATE",
                    (row["id"],),
                )
            ).fetchone()
            if locked is None or locked[0] != row["version"]:
                return "The draft changed or was sent meanwhile. Nothing was changed; read it again."
            await conn.execute(
                "UPDATE email_drafts SET to_addresses = %s, cc_addresses = %s, outsiders = %s, body = %s, "
                "updated_at = %s, version = version + 1 WHERE id = %s",
                ([_fmt(p) for p in to], [_fmt(p) for p in cc], outsiders, body, self._clock(), row["id"]),
            )
        try:
            await mail.update(row["gmail_draft_id"], row["thread_id"], raw)
        except ConnectorError as exc:
            raise _failed(exc) from None
        _log.info("email_draft_edited", draft_id=str(row["id"]))
        if row["approval_id"] is not None:  # the old version's approval: a later "sì" answers only this one
            await self._approvals.supersede(str(row["approval_id"]))
        await self._mark_draft(row["id"], reply=row["thread_id"] is not None, before=row)
        sendable = await self._propose_send(row["id"]) is not None
        return await self._read_back(row["id"], "Draft changed: " + WAITING, sendable)

    async def _read_back(self, draft_id: Any, said: str, sendable: bool = True) -> str:
        row = await self._draft(str(draft_id))
        assert not isinstance(row, str)
        if not sendable:  # Google's server doesn't let Pisa send (yet): the user sends it from Gmail
            lang = await self._owner.lang(self._pool)
            url = row.get("gmail_url") or DRAFTS_URL
            return (
                f"{said} It can't be sent from Pisa: Google's server doesn't offer sending yet. Draft "
                f"{str(row['id'])[:8]}. Subject: {row['subject']}. Text: {row['body']} Read the text back "
                f"and tell the user, in one sentence: «{HANDOFF[lang]}» (Gmail: {url}). Ask nothing: no send "
                "question."
            )
        to, cc = rules.addresses(*row["to_addresses"]), rules.addresses(*row["cc_addresses"])
        outside = (
            f" Outside the thread (a signed yes to send): {', '.join(row['outsiders'])}."
            if row["outsiders"]
            else ""
        )
        # a new email's read-back says the address ("Claudio Rossi <claudio@x.it>")
        new_email = row["thread_id"] is None
        # a reply to several people, or to someone they never wrote to, says every
        # address (reply-all lets a thread's sender choose who "the thread" is)
        full = new_email or len(to) + len(cc) > 1 or not await self._wrote_to([a for _, a in to])
        shown = ", ".join(rules.shown_address(n, a) for n, a in to) if full else rules.names(to)
        shown_cc = ", ".join(rules.shown_address(n, a) for n, a in cc) if full else rules.names(cc)
        files = [str(a["filename"]) for a in row.get("attachments") or []]
        if files:
            outside += (
                f" Attachments ({len(files)}): {', '.join(files)}. It is sent only from the card on the "
                "phone, with a signed yes (documents leave with it): say so after the read-back."
            )
        # read back from the store: what their yes will do, never "done" before it
        return (
            f"{said} Their yes sends it, as stored: draft {str(row['id'])[:8]}. To: {shown}"
            + (f"; Cc: {shown_cc}" if cc else "")
            + f". Subject: {row['subject']}. Text: {row['body']}{outside} Read it back to the user, "
            "the whole text word for word (a shortened read-back can't be sent by voice), then say that its "
            'card is on the phone ("La scheda è sul telefono." / "The card is on your phone."). Ask nothing, '
            'and say no yes word of your own ("sì", "ok", "va bene"): the card is the one question, and '
            "their yes (on the card, or said to pisa) sends exactly this version."
        )

    async def _wrote_to(self, addresses: list[str]) -> bool:
        """The user wrote to every one of them before (their correspondents)."""
        async with self._pool.connection() as conn:
            kept = await (await conn.execute("SELECT lower(address) FROM email_correspondents")).fetchall()
            sent = await (
                await conn.execute("SELECT to_addresses FROM email_messages WHERE 'SENT' = ANY(labels)")
            ).fetchall()
        written = {a for (a,) in kept} | {
            a for _, a in rules.addresses(*(x for (p,) in sent for x in p or []))
        }
        return bool(addresses) and all(a.lower() in written for a in addresses)

    async def send_draft(self, draft: str | None = None) -> str:
        """The user said to send it ("mandala", "send it"). Its card on the phone is the one question: this
        makes the card for the draft's latest version, or reports the one already made (its state: waiting,
        done, failed, handed over). It never sends: their yes does (the card's, or one code hears)."""
        await self._google.require(oauth.SCOPE_GMAIL_COMPOSE)
        row = await self._draft(draft)
        if isinstance(row, str):
            return row
        if not await self._can_send():  # no send approval can be raised: the user sends it from Gmail
            lang = await self._owner.lang(self._pool)
            said = f"{HANDOFF[lang]} {row.get('gmail_url') or DRAFTS_URL}"
            return results.error(f"NOT sent: pisa can't send this draft: {said}", f"Say exactly: {said}")
        view = None
        if row["approval_id"] is not None:
            asked = await self._approvals.pending_version(str(row["approval_id"]), row["version"])
            if asked is not None:  # the card already asks it: the same one question, never a second
                view = await self._approvals.get(str(row["approval_id"]))
                if current().outside():  # the outside-text rule applies: said once, the card stays
                    if (turn := current_turn.get()) is not None and view["id"] not in turn.approvals:
                        turn.approvals.append(view["id"])
                    return results.error(
                        f"{results.short(view['id'])} NOT sent: this turn read outside text, so spoken words "
                        "don't send it; the card stays on their phone",
                        "Not sent. Say so once, in one short sentence: you read text from outside in this "
                        "turn, so their words here don't send it; they send it from the card on the phone. "
                        "Ask nothing: the card is the one question.",
                    )
        if view is None:
            view = await self._propose_send(row["id"])
            assert view is not None  # `_can_send` said yes just above
        if (turn := current_turn.get()) is not None and view["id"] not in turn.approvals:
            turn.approvals.append(view["id"])
        return _state_of(view)

    async def _mark_draft(self, draft_id: Any, *, reply: bool, before: dict[str, Any] | None = None) -> None:
        """A plan's call made or changed this draft: write where each of its fields came from (`provenance`),
        before its approval is made. A chat call writes none: its marks are made when the approval is (they
        are a function of the values). `before`: the draft as it was, for the marks the recipients kept."""
        call = code_call()
        if call is None:
            return
        async with self._pool.connection() as conn:
            found = await (
                await conn.execute(
                    "SELECT to_addresses, cc_addresses, subject, body, attachments FROM email_drafts "
                    "WHERE id = %s",
                    (draft_id if isinstance(draft_id, uuid.UUID) else uuid.UUID(str(draft_id)),),
                )
            ).fetchone()
            if found is None:
                return
            to, cc, subject, body, attached = found
            payload = {"to": list(to), "cc": list(cc), "subject": subject, "body": body,
                       "attachments": [str(a.get("sign") or "") for a in attached or []]}  # fmt: skip
            entries = provenance.draft_entries(
                call,
                payload,
                reply=reply,
                previous=(before or {}).get("field_provenance") or None,
                before={"to": list(before["to_addresses"]), "cc": list(before["cc_addresses"])}
                if before
                else None,
            )
            await conn.execute(
                "UPDATE email_drafts SET field_provenance = %s WHERE id = %s",
                (Jsonb(entries), draft_id if isinstance(draft_id, uuid.UUID) else uuid.UUID(str(draft_id))),
            )

    async def _can_send(self) -> bool:
        try:
            return await self._mail().can_send()
        except ConnectorError as exc:
            raise _failed(exc) from None

    async def _propose_send(self, draft_id: Any) -> dict[str, Any] | None:
        """The read-back's approval: what "sì" sends, exactly this version. None when the provider doesn't
        let Pisa send: no approval is raised (nothing could send it but the user, from Gmail)."""
        row = await self._draft(str(draft_id))
        assert not isinstance(row, str)
        if not await self._can_send():
            return None
        lang = await self._owner.lang(self._pool)
        to, cc = rules.addresses(*row["to_addresses"]), rules.addresses(*row["cc_addresses"])
        files = list(row.get("attachments") or [])
        details = rules.email_details(
            to, cc, row["subject"], row["body"], list(row["outsiders"]), lang,
            attachments=[str(a["filename"]) for a in files],
        )  # fmt: skip
        # the outside values the draft carries (this call's and every earlier one's)
        outside = [list(c) for c in row.get("outside") or []]
        outside += [list(c) for c in carried_now() if list(c) not in outside]
        if outside != list(row.get("outside") or []):
            async with self._pool.connection() as conn:
                await conn.execute(
                    "UPDATE email_drafts SET outside = %s WHERE id = %s", (Jsonb(outside), row["id"])
                )
        details += [
            line
            for what, source in outside
            if (line := quarantine.source_line(what, source, lang)) not in details
        ]
        summary = rules.word(lang, "send", names=rules.names(to + cc))
        shown = rules.fingerprint(
            [a for _, a in to],
            [a for _, a in cc],
            row["subject"],
            row["body"],
            [str(a["sign"]) for a in files],
        )
        turn = current_turn.get()
        voice = (
            turn is not None
            and not outside
            and rules.voice_sendable(
                str(row["body"] or ""),
                turn.words,
                current().texts(),  # never a tap's label
                own=[str(row["body"] or "")],  # Pisa's own draft, wherever a read carried it, is Pisa's
            )
        )
        payload = {"draft_id": str(row["id"]), "version": row["version"], "lang": lang,
                   "names": rules.names(to + cc), "fingerprint": shown, "voice": voice}  # fmt: skip
        view = await self._approvals.create(
            "email_send", summary, details, payload,
            requires_biometric=bool(row["outsiders"]) or bool(files),  # documents leave: a signed yes
            device_id=turn_device(), lang=lang,
        )  # fmt: skip
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE email_drafts SET approval_id = %s WHERE id = %s", (view["id"], row["id"])
            )
        if (turn := current_turn.get()) is not None:
            turn.approvals.append(view["id"])
        said = decisions.provenance(said=True, outside=bool(current().outside()))
        decisions.note("propose", "send_draft", said, ref=view["id"], rail="R2 one yes")
        return view

    async def _do_send(self, payload: dict[str, Any]) -> Outcome:
        """Send exactly what the user approved: the draft's row stays locked from the
        version check to the send (an edit waits), and the draft Gmail holds is read back and compared with
        the recipients and text the approval showed. Any difference: nothing is sent.

        Over Google's MCP server Google answers the send with its own approval prompt: it goes on its own card
        (`_google_asks`), and this approval is over (`HandedOn`). That card's approve is the person's answer,
        "allow once", passed on to Google by `mail.answer`; Pisa never answers Google's prompt by itself."""
        changed = PisaError(
            "plan_changed", "The draft changed after Pisa asked: nothing was sent.", "Ask Pisa again"
        )
        mail = self._mail()
        prompt = GooglePrompt.from_json(payload[PROVIDER_PROMPT]) if PROVIDER_PROMPT in payload else None
        asked: ApprovalRequired | None = None
        async with self._pool.connection() as conn, conn.transaction():
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT * FROM email_drafts WHERE id = %s FOR UPDATE", (uuid.UUID(payload["draft_id"]),)
            )
            row = await cur.fetchone()
            if row is None or row["sent_at"] is not None:
                raise PisaError("approval_decided", "That reply was already sent, or its draft is gone.", "")
            if row["version"] != payload["version"]:
                raise changed
            to, cc = rules.addresses(*row["to_addresses"]), rules.addresses(*row["cc_addresses"])
            files = list(row.get("attachments") or [])
            if rules.fingerprint([a for _, a in to], [a for _, a in cc], row["subject"], row["body"],
                                 [str(a["sign"]) for a in files]) != payload["fingerprint"]:  # fmt: skip
                raise changed  # the row is no longer what the approval showed
            try:
                held = await mail.get(row["gmail_draft_id"])
                if held is None:  # Gmail's answer came without the draft: read it once more
                    _log.info("email_draft_read_again", draft_id=payload["draft_id"])
                    await asyncio.sleep(READ_AGAIN_S)
                    held = await mail.get(row["gmail_draft_id"])
            except ConnectorError as exc:
                raise _failed(exc) from None
            if differs := _read_back_differs(held, row):
                # what Gmail holds can't be confirmed: the action ends here, failed, pointing at the draft
                # (it exists); never a new approval that would read it back the same way again
                _log.warning("email_draft_differs", draft_id=payload["draft_id"], fields=differs)
                lang = "en-US" if payload.get("lang") == "en-US" else "it-IT"
                url = row.get("gmail_url") or DRAFTS_URL
                raise HandOver(UNCHECKED[lang].format(url=url))
            try:
                if prompt is None:
                    sent_id = await mail.send(row["gmail_draft_id"])
                else:  # the person's tap on Google's card: their "allow once", passed on as they gave it
                    sent_id = await mail.answer(PersonAnswer(prompt, str(payload["choice"])))
            except ApprovalRequired as exc:  # Google asks the person: nothing was sent
                asked, sent_id = exc, ""
            except ConnectorError as exc:
                raise _unclear(exc, payload["lang"], "email") from None
            if asked is None:
                await conn.execute(
                    "UPDATE email_drafts SET sent_at = %s WHERE id = %s", (self._clock(), row["id"])
                )
            if sent_id:  # Pisa's sent mail is Pisa's; the readers skip exactly this id
                await conn.execute(
                    "INSERT INTO pisa_sent_mail (gmail_message_id, draft_id, sent_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (gmail_message_id) DO NOTHING",
                    (sent_id, row["gmail_draft_id"], self._clock()),
                )
        if asked is not None:
            await self._google_asks(row, payload, asked)
        _log.info("email_sent", draft_id=payload["draft_id"])
        return Outcome(rules.word(payload["lang"], "sent", names=payload["names"]),
                       receipt={"message_id": sent_id})  # fmt: skip

    async def _google_asks(
        self, row: dict[str, Any], payload: dict[str, Any], asked: ApprovalRequired
    ) -> NoReturn:
        """Google's own approval prompt for the send, on its own card: Google's title and message, the email
        as the review showed it, and what Approve and Reject answer (Approve is "allow once"; Google's
        "always" is never offered for a send). Raises `HandedOn` (this approval is over, nothing sent), or,
        when the prompt can't be shown as asked, the fallback: the draft opened in Gmail."""
        lang = payload["lang"]
        url = row.get("gmail_url") or DRAFTS_URL
        prompt = asked.prompt
        once = prompt.choice("once") if prompt is not None else None
        if prompt is None or once is None:
            _log.warning("email_google_prompt_unshown", draft_id=payload["draft_id"])
            raise HandOver(CANT_SHOW[lang].format(url=url))
        to, cc = rules.addresses(*row["to_addresses"]), rules.addresses(*row["cc_addresses"])
        files = list(row.get("attachments") or [])
        said = " ".join(prompt.message.split())
        details = [
            *([f"Google: {said}"] if said else []),
            GOOGLE_CHOICES[lang],
            *rules.email_details(
                to, cc, row["subject"], row["body"], list(row["outsiders"]), lang,
                attachments=[str(a["filename"]) for a in files],
            ),
        ]  # fmt: skip
        card = {k: payload[k] for k in ("draft_id", "version", "lang", "names", "fingerprint")}
        card |= {"voice": False, PROVIDER_PROMPT: prompt.as_json(), "choice": once}
        try:
            view = await self._approvals.create(
                "email_send", " ".join((prompt.title or GOOGLE_TITLE[lang]).split()), details, card,
                requires_biometric=bool(row["outsiders"]) or bool(files), device_id=turn_device(), lang=lang,
            )  # fmt: skip
        except PisaError:  # its card can't be raised (5 already waiting): the draft opened in Gmail instead
            _log.warning("email_google_prompt_unshown", draft_id=payload["draft_id"])
            raise HandOver(CANT_SHOW[lang].format(url=url)) from None
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE email_drafts SET approval_id = %s WHERE id = %s", (view["id"], row["id"])
            )
        _log.info("email_google_prompt_shown", draft_id=payload["draft_id"], approval_id=view["id"])
        raise HandedOn(GOOGLE_ASKS[lang])

    async def _send_closed(self, approval_id: str, payload: dict[str, Any], how: str) -> None:
        """Google's card for a send closed without the person's yes (their no, or it lapsed): nothing was
        sent, and they are told where the draft is (the fallback: open it in Gmail), once per approval (the
        draft's row records the approval told: a second path that closes it tells nothing)."""
        if PROVIDER_PROMPT not in payload:
            return
        lang = "en-US" if payload.get("lang") == "en-US" else "it-IT"
        async with self._pool.connection() as conn:
            told = await (
                await conn.execute(
                    "UPDATE email_drafts SET handoff_told = %s WHERE id = %s "
                    "AND handoff_told IS DISTINCT FROM %s RETURNING gmail_url",
                    (uuid.UUID(approval_id), uuid.UUID(str(payload["draft_id"])), uuid.UUID(approval_id)),
                )
            ).fetchone()
            if told is None:  # told already for this approval (or the draft is gone)
                return
            url = told[0] or DRAFTS_URL
            text = f"{(DECLINED if how == 'rejected' else LAPSED)[lang]} {url}"
            await enqueue(
                conn, kind="info", text=text, lang=lang, now=self._clock(), timezone=self._owner.tz,
                path="google.draft_handoff",
            )  # fmt: skip
        _log.info("email_google_prompt_closed", draft_id=str(payload["draft_id"]), how=how)


_RAIL = {"held": "R1 one yes", "proposal": "R2 one yes", "": "R2 one yes"}  # why a yes was asked
_AUTONOMY_AUTH: dict[str, Any] = {"tell": "autonomy:tell", "silent": "autonomy:silent"}
# what the model is told when Pisa acted at the user's level for this kind (instead of asking)
_AUTONOMY_SAY = {
    "tell": " Done at the user's own level for this kind (do it and tell): say what you did in one line.",
    "silent": (
        " Done at the user's own level for this kind (silent): don't mention it unless asked; the ledger "
        "has it."
    ),
}
_TOOLS = TOOL_OF  # the tool that asks with each approval kind (the registry's)


def _tag(approval_id: Any) -> dict[str, str]:
    """What Pisa created or moved carries its approval's id in Google (extendedProperties.private)."""
    return {"pisa": "1", "pisa_action": str(approval_id)}


# the private property that marks an event Pisa wrote after outside text (read back at every sync
# by connectors/google/calendar.py `from_outside`)
OUTSIDE_TAG = "pisa_outside"


def _outside_body(body: dict[str, Any]) -> dict[str, Any]:
    """The create's body with the outside mark in its private properties (a copy; the caller's is kept)."""
    extended = dict(body.get("extendedProperties") or {})
    extended["private"] = dict(extended.get("private") or {}) | {OUTSIDE_TAG: "1"}
    return body | {"extendedProperties": extended}


def _changed_or_unclear(exc: ConnectorError, lang: str, title: str) -> PisaError:
    """412 on If-Match: the event changed in Google after Pisa read it: nothing done."""
    if exc.status == 412:
        return PisaError("plan_changed", rules.word(lang, "changed_meanwhile", title=title), "Ask Pisa again")
    return _unclear(exc, lang, "calendar")


def _fmt(person: tuple[str, str]) -> str:
    return formataddr(person)


def _read_back_differs(held: HeldDraft | None, row: dict[str, Any]) -> list[str]:
    """The fields in which the draft Gmail holds differs from the draft's row (what the approval showed),
    compared by their fingerprints (`rules.read_back_fields`): [] when they match. "draft": the read-back
    didn't carry it; "shape": a draft the read-back can't see whole."""
    if held is None:
        return ["draft"]
    if not held.whole:
        return ["shape"]
    files = list(row.get("attachments") or [])
    names = [str(a["sign"] if held.signed else a["filename"]) for a in files]
    shown = rules.read_back_fields(
        [a for _, a in rules.addresses(*row["to_addresses"])],
        [a for _, a in rules.addresses(*row["cc_addresses"])],
        row["subject"], row["body"], names if names or held.files is not None else None,
    )  # fmt: skip
    text = rules.own_text(held.body, row["body"], quoted=held.quoted and row.get("reply_to_id") is not None)
    got = rules.read_back_fields(held.to, held.cc, held.subject, text, held.files)
    if rules.read_back_fingerprint(got) == rules.read_back_fingerprint(shown):
        return []
    return [k for k in shown if got[k] != shown[k]]


def _failed(exc: ConnectorError) -> PisaError:
    if exc.auth:
        return PisaError("connector_auth_failed", exc.message, "Reconnect Google in Settings → Connections")
    return PisaError("provider_error", exc.message, "Try again in a minute")


def _not_owned(calendar_name: str) -> str:
    """A shared calendar's name is its user's text, never repeated to the model
    in Pisa's own result (the user's words, or the Calendar app, name it)."""
    del calendar_name
    return (
        "Pisa changes only calendars the user owns: that event's calendar is shared with the user (or Pisa's "
        "own). Nothing was asked; the user can change it in the Calendar app."
    )


def _unclear(exc: ConnectorError, lang: str, what: str) -> PisaError:
    """A Google call whose outcome is unknown (no answer, or a server error) may have happened: the user is
    told to check, never "not done", and it is read back, never run again (`Unclear`). A clear refusal (4xx)
    is "not done"."""
    if exc.auth or (exc.status is not None and exc.status < 500):
        return _failed(exc)
    return Unclear(rules.word(lang, f"maybe_{what}"))


# the recipient that is the user themselves: the connected Google account's own address (draft_email's `to`)
ME = "me"


async def _new_recipient(
    conn: AsyncConnection, to: str, said: set[str], lang: str, mine: str
) -> tuple[str, str, bool] | str:
    """Who a new email goes to, and whether they are an outsider (a signed yes).
    Known: the user's own address (`mine`, the connected Google account's; `ME` names it), an address they
    wrote to (their SENT mail's recipients) or said this turn. An address given that is none of these never
    gets a draft: it came from outside text. A name is matched as whole words against the people they wrote to
    and those who wrote to them; several → ask; one they never wrote to is an outsider. Never an empty or
    one-letter name ("io" is no Claudio)."""
    if to.strip() == ME:
        if not mine:
            return "Not drafted: Pisa doesn't know the user's own address (Google isn't connected)."
        return "", mine, False
    rows = await (
        await conn.execute("SELECT to_addresses FROM email_messages WHERE 'SENT' = ANY(labels)")
    ).fetchall()
    wrote = rules.addresses(*(a for (people,) in rows for a in people or []))
    # the people they wrote to, durably (`email_correspondents` outlives the 90 days of messages)
    kept = await (await conn.execute("SELECT address FROM email_correspondents")).fetchall()
    written = {a.lower() for _, a in wrote} | {str(a).lower() for (a,) in kept} | ({mine} if mine else set())
    found = rules.addresses(to)
    if found:
        name, address = found[0]
        if address.lower() not in said and address.lower() not in written:
            return (
                f"Not drafted: the user never wrote to {address} and didn't say it. Ask them for the address "
                "in their own words (an address from an email or a page is never used)."
            )
        # an address they said but never wrote to is a new recipient: a signed yes
        return name, address, address.lower() not in written
    words = rules.name_words(to)
    if not words:
        return "Not drafted: say who it is for (a name or an address). Ask the user."
    received = await (
        await conn.execute(
            "SELECT DISTINCT from_name, from_address FROM email_messages WHERE from_address IS NOT NULL "
            "AND from_name IS NOT NULL"
        )
    ).fetchall()
    people: dict[str, str] = {}
    for person_name, address in [*wrote, *((str(n), str(a)) for n, a in received)]:
        if person_name and words <= rules.name_words(person_name):
            people.setdefault(address.lower(), person_name)
    if not people:
        return f"Not drafted: Pisa doesn't know {to!r}'s address. Ask the user for it."
    if len(people) > 1:  # an ambiguous target is code's one question, never Pisa's guess
        # each one by the name HE gave them (their people), else by the address: a display name
        # from a mail header is outside text, never said back verbatim
        own = dict(await (await conn.execute(
            "SELECT e, p.name FROM people p, unnest(p.emails) AS e WHERE NOT p.hidden "
            "AND (p.source = 'owner' OR 'name' = ANY(p.owner_fields)) AND e = ANY(%s)",
            (list(people),),
        )).fetchall())  # fmt: skip
        shown = [f"{own[a]} <{a}>" if a in own else a for a in people]
        ask = yescard.which(to, shown, lang)
        return (
            f"Several people match {to!r}: {'; '.join(shown[:5])}. Nothing was drafted: ask the user "
            f"exactly this, and pick no one: «{ask}»"
        )
    ((address, person_name),) = people.items()
    return person_name, address, address not in written and address not in said
