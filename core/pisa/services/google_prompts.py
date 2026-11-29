"""Google's own approval prompts for Pisa's background reads, over its Workspace MCP servers.

Google may ask the person to approve a read ("read or metadata actions can also require confirmation depending
on user or administrator policy"). A background sync can't show a prompt, and **Pisa never answers one by
itself**. So:

- **Held**: a sync's read that meets Google's prompt stops there. The product's sync pauses, in the state a
  reconnect shows (the connector red, with why), the prompt waits for the user in the app (`pending`), and
  one notice says so. Every later round asks again (its first read is the probe): the newest prompt replaces
  the one waiting, and a round Google lets through un-pauses it.
- **Answered**: the user's own choice in the app (`answer`): allow once, allow and save (Google keeps a
  saved approval 90 days), or no. Their choice is passed on to Google with the prompt's request state; a
  saved one is recorded with when it was granted and the read it was for (never a secret or a token).
  **Saved covers reads only**: it is offered and accepted only for a prompt whose call is one of the reads
  Pisa's sync makes (`mcp.READ_TOOLS`), matched exactly to the value Google's form offers, signed by the
  phone (`device` op `google_saved_approval`, always), and never from the watch. A send or a write is never
  saved: each one is the person's fresh answer.
- **Purged**: an answered prompt (Google's words, the call's arguments: a mail query) is deleted a day
  after its answer.
- **Reminded**: 7 days before a saved approval ends, one notice; on the day it ends, the sync shows the
  paused state until Google's next prompt is answered.

How Google's prompt reaches a background read is UNVERIFIED (no test account yet): the shape read is
`mcp.GooglePrompt`'s.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.mcp import ApprovalRequired, GooglePrompt, McpClient, PersonAnswer
from pisa.domain import wrist
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.logging import get_logger
from pisa.services.notifications import enqueue

Product = Literal["gmail", "calendar"]
Choice = Literal["once", "saved", "no"]
SAVED_FOR = timedelta(days=90)  # Google: "Saved approvals expire after 90 days"
REMIND_BEFORE = timedelta(days=7)
ANSWERED_KEPT = timedelta(days=1)  # an answered prompt (Google's words, a mail query) is deleted after this
NAMES: dict[str, str] = {"gmail": "Gmail", "calendar": "Google Calendar"}
SERVICES: dict[str, Literal["Gmail", "Google Calendar"]] = {"gmail": "Gmail", "calendar": "Google Calendar"}
# the connector's state while paused (its message, English like the connector's others)
PAUSED = (
    "Google asks you to allow Pisa again to read your {name} in the background: syncing is paused until you "
    "answer Google's request in Pisa."
)
PAUSED_UNSHOWN = (
    "Google asks for an approval Pisa can't show: syncing your {name} is paused. Connect Google again in "
    "Settings → Connections."
)
NOTICE_PAUSED = {
    "it-IT": "Google chiede di consentire di nuovo a Pisa di leggere {name} in background: la "
    "sincronizzazione è in pausa finché non rispondi alla sua richiesta in Pisa.",
    "en-US": PAUSED,
}
NOTICE_UNSHOWN = {
    "it-IT": "Google chiede un'approvazione che Pisa non può mostrare: la sincronizzazione di {name} è in "
    "pausa. Ricollega Google in Impostazioni → Connessioni.",
    "en-US": PAUSED_UNSHOWN,
}
NOTICE_REMIND = {
    "it-IT": "Il permesso che hai dato a Pisa, su richiesta di Google, di leggere {name} in background scade "
    "il {day}. Quando Google lo chiede di nuovo, rispondi in Pisa.",
    "en-US": "The permission you gave Pisa on Google's request to read your {name} in the background ends on "
    "{day}. When Google asks again, answer it in Pisa.",
}
_MONTHS = {
    "it-IT": ("gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"),
    "en-US": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
}
_log = get_logger("pisa.google.prompts")


def _lang(tag: str) -> str:
    return "en-US" if tag == "en-US" else "it-IT"


def day_said(moment: datetime, zone: ZoneInfo, lang: str) -> str:
    local = moment.astimezone(zone)
    month = _MONTHS[_lang(lang)][local.month - 1]
    return f"{month} {local.day}" if _lang(lang) == "en-US" else f"{local.day} {month}"


class GooglePrompts:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        clients: Callable[[Literal["Gmail", "Google Calendar"]], McpClient],
        *,
        owner: Owner,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._pool = pool
        self._clients = clients
        self._owner = owner
        self._clock = clock
        self.resume: Callable[[], None] | None = None  # a sync started after an answer (the runtime's)

    # --- a background read met Google's prompt ------------------------------------------------------------

    async def held(self, product: Product, exc: ApprovalRequired) -> str:
        """The sync stops at Google's prompt: paused (the connector's state says why), the prompt kept for
        the user (the newest replaces one still waiting), one notice the first time. Never answered here.
        Returns the state's message."""
        now = self._clock()
        name = NAMES[product]
        message = (PAUSED if exc.prompt is not None else PAUSED_UNSHOWN).format(name=name)
        async with self._pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "SELECT paused_at FROM google_saved_approvals WHERE product = %s FOR UPDATE", (product,)
                )
            ).fetchone()
            first = row is None or row[0] is None
            await conn.execute(
                "INSERT INTO google_saved_approvals (product, paused_at) VALUES (%s, %s) "
                "ON CONFLICT (product) DO UPDATE SET paused_at = coalesce(google_saved_approvals.paused_at, "
                "EXCLUDED.paused_at)",
                (product, now),
            )
            await conn.execute(
                "UPDATE google_prompts SET answered_at = %s, answer = 'expired' WHERE product = %s "
                "AND answered_at IS NULL",
                (now, product),
            )
            if exc.prompt is not None:
                await conn.execute(
                    "INSERT INTO google_prompts (id, product, prompt, created_at) VALUES (%s, %s, %s, %s)",
                    (uuid.uuid4(), product, Jsonb(exc.prompt.as_json()), now),
                )
            await conn.execute(
                "UPDATE connector_accounts SET status = 'error', message = %s WHERE connector = 'google'",
                (message,),
            )
            if first:
                lang = _lang(await self._owner.lang(conn))
                text = (NOTICE_PAUSED if exc.prompt is not None else NOTICE_UNSHOWN)[lang].format(name=name)
                await enqueue(
                    conn, kind="alert", text=text, lang=lang, now=now, timezone=self._owner.tz,
                    path="google.paused",
                )  # fmt: skip
        _log.warning("google_sync_paused_for_approval", product=product, shown=exc.prompt is not None)
        return message

    async def resumed(self, product: Product) -> None:
        """A round Google let through: the product's sync is no longer paused."""
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE google_saved_approvals SET paused_at = NULL WHERE product = %s "
                "AND paused_at IS NOT NULL",
                (product,),
            )

    # --- the user's answer, in the app --------------------------------------------------------------------

    async def pending(self) -> list[dict[str, Any]]:
        """Google's prompts waiting for the user: Google's own title, message and choices."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id, product, prompt, created_at FROM google_prompts WHERE answered_at IS NULL "
                    "ORDER BY created_at"
                )
            ).fetchall()
        out = []
        for prompt_id, product, data, created_at in rows:
            prompt = GooglePrompt.from_json(data)
            choices = [c for c in ("once", "saved") if prompt.choice(c) is not None]  # type: ignore[arg-type]
            out.append({
                "id": str(prompt_id), "product": product, "title": prompt.title, "message": prompt.message,
                "choices": [*choices, "no"],
                "created_at": created_at.astimezone(self._owner.zone).isoformat(),
            })  # fmt: skip
        return out

    async def answer(
        self, prompt_id: str, choice: Choice, *, signed: Callable[[str], Awaitable[None]] | None = None
    ) -> dict[str, Any]:
        """The user's own answer to one of Google's prompts, passed on to Google as they gave it. A saved
        approval (Google keeps it 90 days) is for a read only, signed: `signed(target)` is the guard (op
        `google_saved_approval`, target `<product>:<prompt id>`), never from the watch; it is recorded with
        when it was granted and the read it was for."""
        if choice == "saved" and wrist.current() == "watch":
            raise PisaError(
                "validation_failed",
                "From the watch a request from Google can't be saved: answer it on the phone.",
                "Answer it in Pisa on the phone",
            )
        try:
            key = uuid.UUID(prompt_id)
        except ValueError:
            raise PisaError(
                "not_found", "There is no such request from Google.", "Refresh the list"
            ) from None
        now = self._clock()
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT product, prompt, answered_at FROM google_prompts WHERE id = %s", (key,)
                )
            ).fetchone()
        if row is None:
            raise PisaError("not_found", "There is no such request from Google.", "Refresh the list")
        product, data, answered = row
        if answered is not None:
            raise PisaError("approval_decided", "This request from Google was already answered.", "")
        prompt = GooglePrompt.from_json(data)
        value = None if choice == "no" else prompt.choice(choice)
        if choice != "no" and value is None:
            raise PisaError("validation_failed", "Google didn't offer that choice.", "Choose one it offered")
        if choice == "saved":  # a read's, offered exactly (`choice`): the phone signs it, always
            if signed is None:
                raise PisaError(
                    "biometric_required",
                    "Saving Google's approval needs Face ID on the iPhone.",
                    "Confirm it on the iPhone",
                )
            await signed(f"{product}:{key}")
        async with self._pool.connection() as conn:
            taken = await (
                await conn.execute(
                    "UPDATE google_prompts SET answered_at = %s, answer = %s WHERE id = %s "
                    "AND answered_at IS NULL RETURNING id",
                    (now, {"once": "allowed", "saved": "saved", "no": "declined"}[choice], key),
                )
            ).fetchone()
        if taken is None:  # two taps: one answer
            raise PisaError("approval_decided", "This request from Google was already answered.", "")
        try:  # their answer, as they gave it (the read's result is not kept: the next round reads again)
            await self._clients(SERVICES[product]).relay(PersonAnswer(prompt, value), write=False)
        except ApprovalRequired as again:  # Google asks once more: that one waits now
            await self.held(product, again)
            return {"status": "asked_again", "message": "Google asked again: answer its new request."}
        except ConnectorError as exc:
            async with self._pool.connection() as conn:
                await conn.execute("UPDATE google_prompts SET answer = 'expired' WHERE id = %s", (key,))
            _log.warning("google_prompt_answer_failed", product=product, status=exc.status)
            return {"status": "failed", "message": exc.message}
        if choice == "no":
            _log.info("google_prompt_answered", product=product, answer="declined")
            return {"status": "declined", "message": "Not allowed: syncing stays paused."}
        async with self._pool.connection() as conn:
            if choice == "saved":
                await conn.execute(
                    "INSERT INTO google_saved_approvals (product, granted_at, expires_at, tool) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (product) DO UPDATE SET "
                    "granted_at = EXCLUDED.granted_at, expires_at = EXCLUDED.expires_at, reminded_at = NULL, "
                    "paused_at = NULL, tool = EXCLUDED.tool",
                    (product, now, now + SAVED_FOR, prompt.tool),
                )
            else:
                await conn.execute(
                    "UPDATE google_saved_approvals SET paused_at = NULL WHERE product = %s", (product,)
                )
        _log.info("google_prompt_answered", product=product, answer=choice)
        if self.resume is not None:
            self.resume()
        return {"status": "allowed", "message": "Allowed: syncing goes on."}

    # --- every minute: the reminders and the ends ---------------------------------------------------------

    async def tick(self) -> int:
        """A saved approval 7 days from its end: one reminder. One that ended: the sync shows the paused
        state (Google's next prompt is answered in the app). An answered prompt a day old is deleted.
        Returns how many notices went out."""
        now = self._clock()
        sent = 0
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM google_prompts WHERE answered_at IS NOT NULL AND answered_at < %s",
                (now - ANSWERED_KEPT,),
            )
            lang = _lang(await self._owner.lang(conn))
            due = await (
                await conn.execute(
                    "UPDATE google_saved_approvals SET reminded_at = %s WHERE reminded_at IS NULL "
                    "AND expires_at > %s AND expires_at <= %s RETURNING product, expires_at",
                    (now, now, now + REMIND_BEFORE),
                )
            ).fetchall()
            for product, expires_at in due:
                text = NOTICE_REMIND[lang].format(
                    name=NAMES[product], day=day_said(expires_at, self._owner.zone, lang)
                )
                await enqueue(
                    conn, kind="info", text=text, lang=lang, now=now, timezone=self._owner.tz,
                    path="google.approval_reminder",
                )  # fmt: skip
                sent += 1
            ended = await (
                await conn.execute(
                    "UPDATE google_saved_approvals SET paused_at = %s, granted_at = NULL, expires_at = NULL "
                    "WHERE expires_at <= %s AND paused_at IS NULL RETURNING product",
                    (now, now),
                )
            ).fetchall()
            for (product,) in ended:
                name = NAMES[product]
                await conn.execute(
                    "UPDATE connector_accounts SET status = 'error', message = %s WHERE connector = 'google'",
                    (PAUSED.format(name=name),),
                )
                await enqueue(
                    conn, kind="alert", text=NOTICE_PAUSED[lang].format(name=name), lang=lang, now=now,
                    timezone=self._owner.tz, path="google.paused",
                )  # fmt: skip
                sent += 1
        if sent:
            _log.info("google_approvals_noticed", count=sent)
        return sent
