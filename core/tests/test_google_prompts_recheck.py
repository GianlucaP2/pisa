"""pisa's own 90-day re-check of a saved Gmail approval: 7 days before day 90 it waits in the same prompt list
as Google's prompts (choices "saved" and "no"); "saved" (signed) renews 90 days, "no" stops the background
reads until Google is connected again, unanswered on day 90 the reads pause. Nothing of it reaches Google,
and pisa never answers it by itself. Against `tests/mcp_fake.py`: no network."""

from datetime import datetime, timedelta
from typing import Any

import psycopg
import pytest

from pisa.connectors.google import oauth
from pisa.domain.errors import PisaError
from pisa.services import google_prompts as gp
from pisa.services.google_sync import reconcile_gmail, sync_calendar, sync_gmail
from tests.gateway_env import run
from tests.mcp_fake import GMAIL_HOST, FakeMcp
from tests.test_google_mcp import T0, mcp_env

GRANTED = T0 - timedelta(days=84)  # its day 90 is T0 + 6 days


def saved(db: psycopg.Connection, product: str = "gmail") -> None:
    db.execute(
        "INSERT INTO google_saved_approvals (product, granted_at, expires_at, tool) "
        "VALUES (%s, %s, %s, 'search_threads')",
        (product, GRANTED, GRANTED + timedelta(days=90)),
    )


def notices(db: psycopg.Connection) -> list[str]:
    return [r[0] for r in db.execute("SELECT text FROM notifications ORDER BY created_at").fetchall()]


async def _signer(target: str) -> None:
    return None


def at(db: psycopg.Connection, secrets_key: str, fake: FakeMcp, clock: Any, now: datetime, step: Any) -> Any:
    async def go() -> Any:
        clock.now = now
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            return await step(google, pool)

    return run(go)


def test_the_recheck_waits_in_the_prompt_list_7_days_before_day_90_once(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    saved(db)

    async def tick(google: Any, _: Any) -> int:
        return await google.prompts.tick()

    assert at(db, secrets_key, fake, clock, T0 - timedelta(days=2), tick) == 0  # 8 days before: nothing yet
    assert at(db, secrets_key, fake, clock, T0, tick) == 1
    assert at(db, secrets_key, fake, clock, T0 + timedelta(hours=1), tick) == 0  # once

    async def shown(google: Any, _: Any) -> list[dict[str, Any]]:
        return await google.prompts.pending()

    (prompt,) = at(db, secrets_key, fake, clock, T0, shown)
    assert prompt["product"] == "gmail" and prompt["choices"] == ["saved", "no"]
    assert (prompt["title"], prompt["message"]) == (
        gp.RECHECK_TITLE["it-IT"],
        gp.named("search_threads", "it-IT", gp.RECHECK_MESSAGE["it-IT"]),
    )
    assert notices(db) == []  # it replaces the reminder notice
    assert not fake.calls  # nothing asked of Google


def test_saved_renews_90_days_signed_and_never_reaches_google(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    saved(db)
    targets: list[str] = []

    async def signer(target: str) -> None:
        targets.append(target)

    async def go(google: Any, _: Any) -> dict[str, Any]:
        await google.prompts.tick()
        (prompt,) = await google.prompts.pending()
        with pytest.raises(PisaError) as once:
            await google.prompts.answer(prompt["id"], "once")
        assert once.value.code == "validation_failed"
        with pytest.raises(PisaError) as unsigned:
            await google.prompts.answer(prompt["id"], "saved")
        assert unsigned.value.code == "biometric_required"
        answer = await google.prompts.answer(prompt["id"], "saved", signed=signer)
        assert await google.prompts.pending() == []
        return answer | {"id": prompt["id"]}

    out = at(db, secrets_key, fake, clock, T0, go)
    assert out["status"] == "allowed" and targets == [f"gmail:{out['id']}"]
    granted, expires = db.execute(
        "SELECT granted_at, expires_at FROM google_saved_approvals WHERE product = 'gmail'"
    ).fetchone()
    assert granted == T0 and expires == T0 + timedelta(days=90)
    assert not fake.answers and not fake.calls


def test_no_stops_the_gmail_reads_until_google_is_connected_again(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    saved(db)

    async def go(google: Any, pool: Any) -> dict[str, Any]:
        await google.prompts.tick()
        (prompt,) = await google.prompts.pending()
        answer = await google.prompts.answer(prompt["id"], "no")
        mail = await sync_gmail(pool, google, now=T0)
        daily = await reconcile_gmail(pool, google, now=T0)
        calendar = await sync_calendar(pool, google, timezone="Europe/Rome", now=T0)
        return {"answer": answer, "mail": mail.ran, "daily": daily.ran, "calendar": calendar.ran}

    out = at(db, secrets_key, fake, clock, T0, go)
    assert out["answer"]["status"] == "declined"
    assert out["mail"] is False and out["daily"] is False  # the Gmail reads stopped
    assert out["calendar"] is True  # a Gmail re-check stops Gmail only
    assert fake.count(GMAIL_HOST) == 0 and not fake.answers

    async def reconnected(google: Any, pool: Any) -> bool:
        tokens = oauth.Tokens("access", 3600, "refresh", ("openid",))
        await google._store("owner@example.org", tokens, T0)
        return (await sync_gmail(pool, google, now=T0)).ran

    assert at(db, secrets_key, fake, clock, T0 + timedelta(hours=1), reconnected) is True
    assert fake.count(GMAIL_HOST, "search_threads") >= 1


def test_unanswered_on_day_90_the_reads_pause_until_it_is_answered(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    saved(db)
    day_90 = GRANTED + timedelta(days=90, minutes=1)

    async def tick(google: Any, _: Any) -> int:
        return await google.prompts.tick()

    at(db, secrets_key, fake, clock, T0, tick)
    at(db, secrets_key, fake, clock, day_90, tick)  # it ended, the re-check unanswered

    async def paused(google: Any, pool: Any) -> bool:
        return (await sync_gmail(pool, google, now=day_90)).ran

    assert at(db, secrets_key, fake, clock, day_90, paused) is False and fake.count(GMAIL_HOST) == 0
    assert notices(db) == [gp.NOTICE_PAUSED["it-IT"].format(name="Gmail")]

    async def answered(google: Any, pool: Any) -> bool:
        (prompt,) = await google.prompts.pending()
        assert (await google.prompts.answer(prompt["id"], "saved", signed=_signer))["status"] == "allowed"
        return (await sync_gmail(pool, google, now=day_90)).ran

    assert at(db, secrets_key, fake, clock, day_90, answered) is True
    assert fake.count(GMAIL_HOST, "search_threads") >= 1 and not fake.answers


def test_google_s_newer_prompt_never_expires_pisa_s_recheck(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"search_threads"}
    saved(db)

    async def go(google: Any, pool: Any) -> list[list[str]]:
        await google.prompts.tick()
        await sync_gmail(pool, google, now=T0)
        return [p["choices"] for p in await google.prompts.pending()]

    assert at(db, secrets_key, fake, clock, T0, go) == [["saved", "no"], ["once", "saved", "no"]]
    assert not fake.answers  # pisa answered neither
