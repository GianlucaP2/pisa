"""Google's own approval prompts for pisa's background reads, over its Workspace MCP servers.

Google may ask the person to approve a read ("read or metadata actions can also require confirmation depending
on user or administrator policy"). A background sync can't show a prompt, and **Pisa never answers one by
itself**. So:

- **Held**: a sync's read that meets Google's prompt stops there. The product's sync pauses, in the state a
  reconnect shows (the connector red, with why), the prompt waits for the user in the app (`pending`), and
  one notice says so. Every later round asks again (its first read is the probe): the newest prompt replaces
  the one waiting, and a round Google lets through un-pauses it.
- **Answered**: the user's own choice in the app (`answer`), passed on to Google as its form's value with
  the prompt's request state: "once" ALLOW_ONCE, "no" DENY_ONCE, "saved" ALLOW_TOOL_ALWAYS (Google keeps a
  saved approval 90 days). Only the choices Google's form offers are offered (`mcp.GooglePrompt.choice`).
  A saved one is recorded with when it was granted and the read it was for (never a secret or a token).
  **Saved covers reads only**: it is offered and accepted only for a prompt whose call is search_threads or
  get_thread (`mcp.SAVED_TOOLS`), signed by the phone (`device` op `google_saved_approval`, always), and
  never from the watch. A send or a write is never saved: each one is the person's fresh answer.
- **Purged**: an answered prompt (Google's words, the call's arguments: a mail query) is deleted a day
  after its answer.
- **Per tool**: Google saves an approval per tool, so each row (product, tool) has its own dates, re-check
  and pause: one tool's ask or end never touches another's. A card names the read that waits
  (`TOOL_WAITS`).
- **Progress kept**: the thread an answered `get_thread` question read is stored (`delivered`), so the next
  pass goes on after it and a run of "once" answers moves forward.
- **Re-checked**: 7 days before a saved approval's day 90, pisa's own re-check waits in the same list
  (`RECHECK`: choices "saved" and "no", `RECHECK_TITLE`, `RECHECK_MESSAGE`; Gmail only, since only its
  reads can be saved). "saved" (signed, as above) renews that tool's for 90 days; "no" stops the product's
  background reads until Google is connected again (`STOPPED_KEY`); unanswered on day 90, the reads
  pause (`reads_stopped`) until it is answered, unless another tool's saved approval is still good.
  Nothing of it reaches Google.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.mcp import ApprovalRequired, GooglePrompt, McpClient, PersonAnswer
from pisa.db.settings import get_setting, set_setting
from pisa.domain import locale, wrist
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.logging import get_logger
from pisa.services.notifications import enqueue

Product = Literal["gmail", "calendar"]
Choice = Literal["once", "saved", "no"]
SAVED_FOR = timedelta(days=90)  # Google: "Saved approvals expire after 90 days"
RECHECK_BEFORE = timedelta(days=7)  # pisa's own re-check waits from day 83 of a saved approval
ANSWERED_KEPT = timedelta(days=1)  # an answered prompt (Google's words, a mail query) is deleted after this
NAMES: dict[str, str] = {"gmail": "Gmail", "calendar": "Google Calendar"}
SERVICES: dict[str, Literal["Gmail", "Google Calendar"]] = {"gmail": "Gmail", "calendar": "Google Calendar"}
# the connector's state while paused (its message, English like the connector's others)
PAUSED = (
    "Google asks you to allow pisa again to read your {name} in the background: syncing is paused until you "
    "answer Google's request in pisa."
)
PAUSED_UNSHOWN = (
    "Google asks for an approval pisa can't show: syncing your {name} is paused. Connect Google again in "
    "Settings → Connections."
)
NOTICE_PAUSED = {
    "it-IT": "Google chiede di consentire di nuovo a pisa di leggere {name} in background: la "
    "sincronizzazione è in pausa finché non rispondi alla sua richiesta in pisa.",
    "en-US": PAUSED,
}
NOTICE_UNSHOWN = {
    "it-IT": "Google chiede un'approvazione che pisa non può mostrare: la sincronizzazione di {name} è in "
    "pausa. Ricollega Google in Impostazioni → Connessioni.",
    "en-US": PAUSED_UNSHOWN,
}
# pisa's own re-check of a saved approval (Gmail: only its reads can be saved), in the owner's language
RECHECK = "recheck"  # the key of a re-check's prompt row (`google_prompts.prompt`)
RECHECK_TITLE = {"en-US": "Keep reading your Gmail?", "it-IT": "Continuare a leggere la tua Gmail?"}
RECHECK_MESSAGE = {
    "en-US": "90 days ago you allowed pisa to read your Gmail in the background. Allow it for another 90 "
    "days, or don't allow: pisa then stops reading your mail, and you can also remove its access in your "
    "Google Account.",
    "it-IT": "90 giorni fa hai permesso a pisa di leggere la tua Gmail in background. Permettilo per altri "
    "90 giorni, oppure non permetterlo: pisa smette di leggere la tua posta, e puoi anche togliergli "
    "l'accesso nel tuo Account Google.",
}
# the line of a card (and the doctor's) that names the Gmail read a question is for
TOOL_WAITS: dict[str, dict[str, str]] = {
    "search_threads": {
        "en": "This request is for: searching your mail.",
        "it": "Questa richiesta riguarda: la ricerca nella tua posta.",
    },
    "get_thread": {
        "en": "This request is for: reading your conversations.",
        "it": "Questa richiesta riguarda: la lettura delle tue conversazioni.",
    },
}
# app_settings: {product: when the person said no to the re-check}: that product's background reads stop
# until Google is connected again (`GoogleService._store` deletes it)
STOPPED_KEY = "google_reads_stopped"
_log = get_logger("pisa.google.prompts")


def _lang(tag: str) -> str:
    return "en-US" if tag == "en-US" else "it-IT"


def named(tool: str, lang: str, message: str) -> str:
    """The card's message under the line that names the read waiting (none for any other call)."""
    words = TOOL_WAITS.get(tool)
    return f"{locale.pick(words, lang)}\n\n{message}" if words else message


class GooglePrompts:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        clients: Callable[[Literal["Gmail", "Google Calendar"]], McpClient],
        *,
        owner: Owner,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        delivered: Callable[[GooglePrompt, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._pool = pool
        self._clients = clients
        self._owner = owner
        self._clock = clock
        self.resume: Callable[[], None] | None = None  # a sync started after an answer (the runtime's)
        self._delivered = delivered  # keeps what a question's allowed `get_thread` read

    # --- a background read met Google's prompt ------------------------------------------------------------

    async def held(self, product: Product, exc: ApprovalRequired) -> str:
        """The sync stops at Google's prompt: the asked tool paused (the connector's state says why), the
        prompt kept for the user (the newest replaces one still waiting), one notice the first time.
        Never answered here. Returns the state's message."""
        now = self._clock()
        name = NAMES[product]
        message = (PAUSED if exc.prompt is not None else PAUSED_UNSHOWN).format(name=name)
        async with self._pool.connection() as conn, conn.transaction():
            rows = await (
                await conn.execute(
                    "SELECT paused_at FROM google_saved_approvals WHERE product = %s FOR UPDATE", (product,)
                )
            ).fetchall()
            first = all(paused is None for (paused,) in rows)
            await conn.execute(
                "INSERT INTO google_saved_approvals (product, tool, paused_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (product, tool) DO UPDATE SET paused_at = "
                "coalesce(google_saved_approvals.paused_at, EXCLUDED.paused_at)",
                (product, exc.tool, now),
            )
            await conn.execute(  # Google's newest prompt replaces its older ones (never pisa's re-check)
                "UPDATE google_prompts SET answered_at = %s, answer = 'expired' WHERE product = %s "
                "AND answered_at IS NULL AND NOT prompt ? %s",
                (now, product, RECHECK),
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
        """Google's prompts waiting for the user: Google's own title, message (under the line naming the
        read, `TOOL_WAITS`) and the choices its form offers; and pisa's own re-check (`RECHECK_TITLE`,
        `RECHECK_MESSAGE`, "saved" or "no")."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id, product, prompt, created_at FROM google_prompts WHERE answered_at IS NULL "
                    "ORDER BY created_at"
                )
            ).fetchall()
            lang = _lang(await self._owner.lang(conn))
        out = []
        for prompt_id, product, data, created_at in rows:
            if RECHECK in data:
                title, choices = RECHECK_TITLE[lang], ["saved", "no"]
                message = named(str(data.get("tool") or ""), lang, RECHECK_MESSAGE[lang])
            else:
                prompt = GooglePrompt.from_json(data)
                title, message = prompt.title, named(prompt.tool, lang, prompt.message)
                # "no" is always theirs to give: Google's DENY_ONCE when its form offers it, else a decline
                offered = [c for c in ("once", "saved") if prompt.choice(c) is not None]  # type: ignore[arg-type]
                choices = [*offered, "no"]
            out.append({
                "id": str(prompt_id), "product": product, "title": title, "message": message,
                "choices": choices, "created_at": created_at.astimezone(self._owner.zone).isoformat(),
            })  # fmt: skip
        return out

    async def waiting(self, conn: Any, product: Product) -> bool:
        """A prompt of this product (Google's, or pisa's re-check) waits for the user's answer."""
        row = await (
            await conn.execute(
                "SELECT 1 FROM google_prompts WHERE product = %s AND answered_at IS NULL LIMIT 1", (product,)
            )
        ).fetchone()
        return row is not None

    async def reads_stopped(self, product: Product) -> bool:
        """The product's background reads are stopped: the person said no to pisa's re-check (until Google
        is connected again), or a saved approval passed day 90 while its re-check waits unanswered and no
        other tool's is still good."""
        async with self._pool.connection() as conn:
            return await self.stopped_on(conn, product)

    async def stopped_on(self, conn: Any, product: Product) -> bool:
        """`reads_stopped`, on the caller's connection (inside its transaction)."""
        stopped = await get_setting(conn, STOPPED_KEY)
        if isinstance(stopped, dict) and product in stopped:
            return True
        row = await (
            await conn.execute(
                "SELECT 1 FROM google_prompts p WHERE p.product = %s AND p.answered_at IS NULL "
                "AND p.prompt ? %s AND NOT EXISTS (SELECT 1 FROM google_saved_approvals a WHERE "
                "a.product = p.product AND a.expires_at > %s)",
                (product, RECHECK, self._clock()),
            )
        ).fetchone()
        return row is not None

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
                "Answer it in pisa on the phone",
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
        recheck = RECHECK in data
        prompt = None if recheck else GooglePrompt.from_json(data)
        value = prompt.choice(choice) if prompt is not None else None
        if (prompt is not None and value is None and choice != "no") or (recheck and choice == "once"):
            raise PisaError("validation_failed", "Google didn't offer that choice.", "Choose one it offered")
        if prompt is not None and choice != "no" and await self.reads_stopped(product):
            async with self._pool.connection() as conn:  # stopped since it was asked: nothing is read
                await conn.execute(
                    "UPDATE google_prompts SET answered_at = %s, answer = 'expired' WHERE id = %s "
                    "AND answered_at IS NULL",
                    (now, key),
                )
            return {"status": "declined", "message": "Not allowed: syncing stays paused."}
        if choice == "saved":  # a read's, offered exactly (`choice`): the phone signs it, always
            if signed is None:
                raise PisaError(
                    "biometric_required",
                    "Saving Google's approval needs a signed confirmation.",
                    "Confirm it in pisa",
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
        if prompt is None:  # pisa's own re-check: nothing reaches Google
            return await self._rechecked(product, str(data.get("tool") or ""), choice, now)
        try:  # their answer, as they gave it
            read = await self._clients(SERVICES[product]).relay(PersonAnswer(prompt, value))
        except ApprovalRequired as again:  # Google asks once more: that one waits now
            await self.held(product, again)
            return {"status": "asked_again", "message": "Google asked again: answer its new request."}
        except ConnectorError as exc:
            if choice == "no":  # Google took their no (its denial ends the call): nothing more to do
                _log.info("google_prompt_answered", product=product, answer="declined")
                return {"status": "declined", "message": "Not allowed: syncing stays paused."}
            async with self._pool.connection() as conn:
                await conn.execute("UPDATE google_prompts SET answer = 'expired' WHERE id = %s", (key,))
            _log.warning("google_prompt_answer_failed", product=product, status=exc.status)
            return {"status": "failed", "message": exc.message}
        if choice == "no":
            _log.info("google_prompt_answered", product=product, answer="declined")
            return {"status": "declined", "message": "Not allowed: syncing stays paused."}
        async with self._pool.connection() as conn, conn.transaction():
            if await self.stopped_on(conn, product):  # a "no" while Google answered: nothing is saved
                return {"status": "declined", "message": "Not allowed: syncing stays paused."}
            if choice == "saved":
                await conn.execute(
                    "INSERT INTO google_saved_approvals (product, tool, granted_at, expires_at) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (product, tool) DO UPDATE SET "
                    "granted_at = EXCLUDED.granted_at, expires_at = EXCLUDED.expires_at, reminded_at = NULL, "
                    "paused_at = NULL",
                    (product, prompt.tool, now, now + SAVED_FOR),
                )
                await conn.execute(  # saved on Google's own prompt: this tool's re-check is moot
                    "UPDATE google_prompts SET answered_at = %s, answer = 'expired' WHERE product = %s "
                    "AND answered_at IS NULL AND prompt ? %s AND prompt ->> 'tool' = %s",
                    (now, product, RECHECK, prompt.tool),
                )
            else:
                await conn.execute(
                    "UPDATE google_saved_approvals SET paused_at = NULL WHERE product = %s AND tool = %s",
                    (product, prompt.tool),
                )
        _log.info("google_prompt_answered", product=product, answer=choice)
        if self._delivered is not None and prompt.tool == "get_thread":
            try:  # the read they allowed is kept, so the next pass goes on after it
                await self._delivered(prompt, read)
            except ConnectorError as exc:  # unreadable: the next pass asks for it again
                _log.warning("google_answered_read_not_kept", product=product, status=exc.status)
        if self.resume is not None:
            self.resume()
        return {"status": "allowed", "message": "Allowed: syncing goes on."}

    async def _rechecked(self, product: Product, tool: str, choice: Choice, now: datetime) -> dict[str, Any]:
        """The person's answer to pisa's re-check: "saved" renews that tool's saved approval for 90 days;
        "no" stops the product's background reads until Google is connected again."""
        async with self._pool.connection() as conn, conn.transaction():
            if choice == "saved":
                await conn.execute(
                    "UPDATE google_saved_approvals SET granted_at = %s, expires_at = %s, reminded_at = NULL, "
                    "paused_at = NULL WHERE product = %s AND tool = %s",
                    (now, now + SAVED_FOR, product, tool),
                )
            else:
                stopped = await get_setting(conn, STOPPED_KEY)
                kept = dict(stopped) if isinstance(stopped, dict) else {}
                await set_setting(conn, STOPPED_KEY, Jsonb(kept | {product: now.isoformat()}))
                await conn.execute(
                    "UPDATE google_saved_approvals SET granted_at = NULL, expires_at = NULL, "
                    "paused_at = coalesce(paused_at, %s) WHERE product = %s",
                    (now, product),
                )
                await conn.execute(  # every read stops: no card of this product is left to answer
                    "UPDATE google_prompts SET answered_at = %s, answer = 'expired' WHERE product = %s "
                    "AND answered_at IS NULL",
                    (now, product),
                )
        _log.info("google_recheck_answered", product=product, answer=choice)
        if choice == "no":
            return {"status": "declined", "message": "Not allowed: syncing stays paused."}
        if self.resume is not None:
            self.resume()
        return {"status": "allowed", "message": "Allowed: syncing goes on."}

    # --- every minute: the re-checks and the ends ---------------------------------------------------------

    async def tick(self) -> int:
        """A saved Gmail approval 7 days from its day 90: pisa's own re-check waits in the prompt list (once
        per tool). When the last tool still honoured ends, the sync shows the paused state, told once (reads
        stop while a re-check waits unanswered: `reads_stopped`). An answered prompt a day old is deleted.
        Returns how many re-checks and notices went out."""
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
                    "AND product = 'gmail' AND expires_at > %s AND expires_at <= %s RETURNING product, tool",
                    (now, now, now + RECHECK_BEFORE),
                )
            ).fetchall()
            for product, tool in due:
                await conn.execute(
                    "INSERT INTO google_prompts (id, product, prompt, created_at) VALUES (%s, %s, %s, %s)",
                    (uuid.uuid4(), product, Jsonb({RECHECK: True, "tool": tool}), now),
                )
                sent += 1
            paused = {
                r[0]
                for r in await (
                    await conn.execute(
                        "SELECT product FROM google_saved_approvals WHERE paused_at IS NOT NULL"
                    )
                ).fetchall()
            }
            ended = await (
                await conn.execute(
                    "UPDATE google_saved_approvals SET granted_at = NULL, expires_at = NULL "
                    "WHERE expires_at <= %s AND paused_at IS NULL RETURNING product, tool",
                    (now,),
                )
            ).fetchall()
            for product in sorted({r[0] for r in ended}):
                honoured = await (
                    await conn.execute(
                        "SELECT 1 FROM google_saved_approvals WHERE product = %s AND expires_at > %s "
                        "AND paused_at IS NULL LIMIT 1",
                        (product, now),
                    )
                ).fetchone()
                if honoured is not None:  # another tool is still good: the product goes on
                    continue
                await conn.execute(
                    "UPDATE google_saved_approvals SET paused_at = %s WHERE product = %s AND tool = ANY(%s)",
                    (now, product, [t for p, t in ended if p == product]),
                )
                if product in paused:  # told when it paused
                    continue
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
