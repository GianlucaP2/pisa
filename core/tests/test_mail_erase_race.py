"""The mail erase against the mail sync and the intake (E1's residual): a mail batch that arrives while the
erase runs, or while it waits its turn, leaves neither the mail nor anything read from it once the erase is
done. Deterministic: the sync and the intake run at fixed points of the erase (a hook on its steps, or the
fake model's answer), never by timing."""

import asyncio
import threading
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import AsyncConnection

from pisa.db.pool import open_pool
from pisa.domain import money as money_rules
from pisa.domain import people as people_rules
from pisa.domain import people_offers as offer_rules
from pisa.domain.mail import Address, MailMessage
from pisa.perception import live
from pisa.services import erase, google_sync, mail_hold
from pisa.services.briefing import BriefingService
from pisa.services.money import MoneyService
from pisa.services.money_back import MoneyBackService
from pisa.services.people import PeopleService
from pisa.services.trips import TripsService
from tests.assistant_env import add_mail as add_triaged_mail
from tests.assistant_env import only_trigger, rome, services
from tests.conftest import Clock, FakeModels, reset_database
from tests.mail_world import EventsModel, google_account, run_intake
from tests.owner import owner_at
from tests.test_mail_intake import SOLD, SOLD_EVENT, SOLD_TEXT
from tests.test_perception_erase_race import (
    BEFORE,
    EVERYTHING,
    NEW,
    NOW,
    OLD,
    ROME,
    between,
    conn,
    deps,
    job,
    run_job,
    state,
)
from tests.test_perception_live import url_of

__all__ = ["conn", "deps"]  # the fixtures

SHOP = "orders@mercatino-nova.example.com"
# what a mail leaves in the core: its copy, its item and what the intake reads from it
DERIVED = (
    "email_messages", "email_correspondents", "source_item", "source_chunk", "item_event", "storyline",
    "storyline_event", "entity", "orgs", "life_edge", "assertion", "tasks",
)  # fmt: skip


def mail(ref: str, sent: Any, *, subject: str = SOLD, labels: tuple[str, ...] = ("INBOX",)) -> MailMessage:
    return MailMessage(
        id=ref, thread_id=f"t-{ref}", sender=Address(None, SHOP), to=(Address(None, "lena@example.com"),),
        subject=subject, sent_at=sent, labels=labels, snippet="", body=SOLD_TEXT, new_text=SOLD_TEXT,
    )  # fmt: skip


def sync(url: str, *messages: MailMessage) -> None:
    """A batch as the sync writes it (`google_sync._upsert_messages`)."""

    async def go() -> None:
        async with await AsyncConnection.connect(url, autocommit=True) as c, c.transaction():
            await google_sync._upsert_messages(c, list(messages))

    asyncio.run(go())


def ready(conn: psycopg.Connection) -> EventsModel:
    reset_database(conn)
    google_account(conn)
    model = EventsModel()
    model.say(SOLD, [SOLD_EVENT])
    return model


def left(conn: psycopg.Connection) -> dict[str, int]:
    got = {}
    for table in DERIVED:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()  # type: ignore[arg-type]
        if row and row[0]:
            got[table] = row[0]
    return got


@pytest.mark.parametrize("before", [EVERYTHING, BEFORE], ids=["everything", "by_date"])
def test_a_batch_between_the_erase_s_perception_step_and_its_core_rows_leaves_nothing(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch, secrets_key: str, before: Any
) -> None:
    model = ready(conn)
    url = url_of(conn)
    erase_id = job(conn, "mail", before)

    def batch_arrives() -> None:
        sync(url, mail("late", OLD))
        run_intake(conn, secrets_key, model, now=NOW)

    between(monkeypatch, batch_arrives)
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done"
    assert left(conn) == {}
    assert model.seen == []  # a mail being erased reaches no model


def test_a_batch_after_the_mail_rows_went_is_taken_by_the_erase_s_last_step(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(conn)
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    real = erase._left
    arrived: list[bool] = []

    async def hooked(c: Any, part: Any, params: Any) -> int:
        if part.table == "email_drafts" and not arrived:  # the mail and the correspondents are swept
            arrived.append(True)
            await asyncio.to_thread(sync, url, mail("late", OLD, labels=("SENT",)))
        return await real(c, part, params)

    monkeypatch.setattr(erase, "_left", hooked)
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done" and arrived == [True]
    assert left(conn) == {}


def test_the_intake_holds_what_a_queued_erase_takes_and_reads_the_rest(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    """Signed and waiting its turn: its mail reaches no model and makes nothing; newer mail is read."""
    model = ready(conn)
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    sync(url, mail("old", OLD), mail("new", NEW, subject="You sold: again"))
    model.say("You sold: again", [])
    report = run_intake(conn, secrets_key, model, now=NOW)
    assert [s["subject"] for s in model.seen] == ["You sold: again"]
    assert report.processed == 1 and report.tasks_created == 0
    assert conn.execute("SELECT id, intake_status FROM email_messages ORDER BY id").fetchall() == [
        ("new", "done"),
        ("old", "pending"),
    ]
    run_job(url, erase_id, deps)
    assert conn.execute("SELECT source_ref FROM source_item").fetchall() == [("new",)]


@pytest.mark.parametrize("runs", [True, False], ids=["erase_done", "erase_queued"])
def test_an_erase_signed_during_the_model_call_leaves_nothing_of_the_answer(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str, runs: bool
) -> None:
    """The intake's call is out when the erase is signed (and, `erase_done`, runs to its end)."""
    model = ready(conn)
    url = url_of(conn)
    sync(url, mail("old", OLD))
    erase_id: list[Any] = []

    def answer() -> dict[str, Any]:
        erase_id.append(job(conn, "mail", BEFORE))
        if runs:
            thread = threading.Thread(target=run_job, args=(url, erase_id[0], deps))
            thread.start()
            thread.join(60)
        return {"events": [SOLD_EVENT], "effects": []}

    model.answers[SOLD] = answer
    report = run_intake(conn, secrets_key, model, now=NOW)
    assert len(model.seen) == 1 and report.failed == 0 and report.tasks_created == 0
    if not runs:
        run_job(url, erase_id[0], deps)
    assert state(conn, erase_id[0]) == "done"
    assert left(conn) == {}


def test_the_preview_counts_what_the_erase_takes_of_mail_stored_after_it_asked(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    ready(conn)
    url = url_of(conn)
    sync(url, mail("old", OLD))  # an old mail, stored now: after the moment the erase counts from

    async def counted_and_deleted() -> tuple[int, int, int, int]:
        async with await AsyncConnection.connect(url, autocommit=True) as c:
            kit = erase.Perception(deps.types, deps.rule, deps.blobs)
            want = await erase.count(c, "mail", BEFORE, "Europe/Rome", NOW, perception=kit)
            got = await erase.delete(c, "mail", BEFORE, "Europe/Rome", NOW, perception=kit)
        pick = [(t["source_item"], ch.get("source_chunk", 0)) for t, ch in (want, got)]
        return (*pick[0], *pick[1])

    assert asyncio.run(counted_and_deleted()) == (1, 1, 1, 1)
    assert left(conn) == {}


# -- the other readers of mail -------------------------------------------------------------------------------

RECEIPT = "Ricevuta di pagamento EUR 12,00 - grazie per il tuo acquisto"


def receipt(ref: str, sent: Any) -> MailMessage:
    return MailMessage(
        id=ref, thread_id=f"t-{ref}", sender=Address("Bottega Nova", "ricevute@bottega.example.com"), to=(),
        subject=RECEIPT, sent_at=sent, labels=("INBOX",), snippet=RECEIPT, body=RECEIPT,
    )  # fmt: skip


@pytest.mark.parametrize("signed", ["before_the_scan", "during_it"])
def test_the_money_scan_keeps_nothing_of_mail_a_live_erase_takes(
    conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, signed: str
) -> None:
    ready(conn)
    url = url_of(conn)
    sync(url, receipt("old", OLD), receipt("new", NEW))
    if signed == "before_the_scan":
        job(conn, "mail", BEFORE)
    else:  # between what the scan selected and what it writes
        real = money_rules.read

        def signed_now(*args: Any) -> Any:
            if not conn.execute("SELECT 1 FROM erase_jobs").fetchone():
                job(conn, "mail", BEFORE)
            return real(*args)

        monkeypatch.setattr(money_rules, "read", signed_now)

    async def scan() -> None:
        pool = await open_pool(url, max_size=2)
        try:
            await MoneyService(pool, owner=owner_at(), clock=lambda: NOW).scan()
        finally:
            await pool.close()

    asyncio.run(scan())
    assert conn.execute("SELECT email_id FROM money_seen").fetchall() == [("new",)]


# -- the last step -------------------------------------------------------------------------------------------


def waiting_on_mail(url: str) -> bool:
    with psycopg.connect(url, autocommit=True) as c:
        row = c.execute(
            "SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'email_messages'::regclass"
        ).fetchone()
    return row is not None


def test_the_floor_is_the_newest_finished_mail_erase_s(conn: psycopg.Connection, deps: live.Deps) -> None:
    """An older date erased later does not lower it; another family's erase does not set it."""
    ready(conn)
    url = url_of(conn)
    run_job(url, job(conn, "messages", EVERYTHING), deps)
    sync(url, mail("first", OLD))
    assert left(conn)["email_messages"] == 1
    run_job(url, job(conn, "mail", BEFORE), deps)
    run_job(url, job(conn, "mail", BEFORE - timedelta(days=30)), deps)
    sync(url, mail("between", OLD), mail("newer", NEW))
    assert conn.execute("SELECT id FROM email_messages").fetchall() == [("newer",)]


def test_a_date_only_mail_the_last_step_takes_stays_erased(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored after the mail rows went and taken by the erase's last step: one of the floor's day ids."""
    ready(conn)
    url = url_of(conn)
    erase_id = job(conn, "mail", EVERYTHING)
    today = NOW.astimezone(ROME).date()
    late = replace(mail("late", datetime.combine(today, time.min, ROME)), sent_day=today)
    real = erase._left
    arrived: list[bool] = []

    async def hooked(c: Any, part: Any, params: Any) -> int:
        if part.table == "email_drafts" and not arrived:
            arrived.append(True)
            await asyncio.to_thread(sync, url, late)
        return await real(c, part, params)

    monkeypatch.setattr(erase, "_left", hooked)
    run_job(url, erase_id, deps)
    assert state(conn, erase_id) == "done" and arrived == [True]
    sync(url, late, replace(late, id="unseen"))
    assert conn.execute("SELECT id FROM email_messages").fetchall() == [("unseen",)]


def test_a_sync_after_the_last_sweep_cannot_store_before_the_job_is_done(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(conn)
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    seen: list[str] = []  # the job's state as the batch's own transaction sees it once it has written

    async def batch() -> None:
        async with await AsyncConnection.connect(url, autocommit=True) as c, c.transaction():
            await google_sync._upsert_messages(c, [mail("late", OLD)])
            row = await (await c.execute("SELECT state FROM erase_jobs")).fetchone()
            assert row is not None
            seen.append(row[0])

    thread = threading.Thread(target=lambda: asyncio.run(batch()))
    real = erase._arrived

    async def hooked(*args: Any) -> Any:
        out = await real(*args)
        thread.start()
        while thread.is_alive() and not await asyncio.to_thread(waiting_on_mail, url):
            await asyncio.to_thread(thread.join, 0.01)  # until it has stored, or waits for this transaction
        return out

    monkeypatch.setattr(erase, "_arrived", hooked)
    run_job(url, erase_id, deps)
    thread.join(60)
    assert state(conn, erase_id) == "done"
    assert seen == ["done"]  # stored only after the erase was done: never inside it


def test_a_batch_still_being_stored_at_the_last_step_is_waited_for_and_taken(
    conn: psycopg.Connection, deps: live.Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(conn)
    url = url_of(conn)
    erase_id = job(conn, "mail", BEFORE)
    written, over = threading.Event(), threading.Event()

    async def batch() -> None:
        async with await AsyncConnection.connect(url, autocommit=True) as c, c.transaction():
            await google_sync._upsert_messages(c, [mail("late", OLD)])
            written.set()  # not committed yet: until the erase waits for it, or has ended without
            while not over.is_set() and not await asyncio.to_thread(waiting_on_mail, url):
                await asyncio.to_thread(over.wait, 0.01)

    thread = threading.Thread(target=lambda: asyncio.run(batch()))
    real = erase._left

    async def hooked(c: Any, part: Any, params: Any) -> int:
        if part.table == "storyline" and not written.is_set():  # the last table: the last step is next
            thread.start()
            assert await asyncio.to_thread(written.wait, 30)
        return await real(c, part, params)

    monkeypatch.setattr(erase, "_left", hooked)
    run_job(url, erase_id, deps)
    over.set()
    thread.join(60)
    assert state(conn, erase_id) == "done"
    assert left(conn) == {}


# -- trips, wishes, moments, gifts ---------------------------------------------------------------------------


def taken_and_newer(conn: psycopg.Connection, url: str) -> None:
    """Two mails of a person of theirs: one an erase of everything signed at `NOW` takes, one newer."""
    ready(conn)
    conn.execute(
        "INSERT INTO people (id, name, name_key, emails, source, created_at, updated_at) "
        "VALUES (gen_random_uuid(), 'Lena Prova', 'lena prova', %s, 'email', %s, %s)",
        ([SHOP], NOW, NOW),
    )
    for ref, sent in (("old", NOW - timedelta(hours=2)), ("new", NOW + timedelta(minutes=1))):
        sync(url, replace(mail(ref, sent), body=f"testo {ref}"))


def run_step(url: str, name: str) -> int:
    async def go() -> int:
        pool = await open_pool(url, max_size=2)
        try:
            people = PeopleService(pool, owner=owner_at(), clock=lambda: NOW)
            steps = {
                "wishes": people._wishes,
                "moments": people.offers.moments_from_email,
                "gifts": people.offers.gifts,
            }
            async with pool.connection() as c, c.transaction():
                return await steps[name](c, NOW + timedelta(minutes=2))
        finally:
            await pool.close()

    return asyncio.run(go())


def parsed(monkeypatch: pytest.MonkeyPatch, name: str) -> list[str]:
    """The bodies the step's reading rule is given."""
    module, rule = {
        "wishes": (people_rules, "wishes"),
        "moments": (offer_rules, "moments"),
        "gifts": (offer_rules, "gift_from_sender"),
    }[name]
    seen: list[str] = []
    real = getattr(module, rule)

    def spy(body: str, *args: Any) -> Any:
        seen.append(body)
        return real(body, *args)

    monkeypatch.setattr(module, rule, spy)
    return seen


STEPS = {"wishes": "people_wishes_at", "moments": "people_moments_at", "gifts": "people_gifts_at"}


@pytest.mark.parametrize("step", STEPS)
def test_a_reader_that_keeps_its_place_in_the_mail_waits_for_a_queued_erase(
    conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    url = url_of(conn)
    taken_and_newer(conn, url)
    job(conn, "mail", EVERYTHING)
    seen = parsed(monkeypatch, step)
    assert run_step(url, step) == 0 and seen == []
    moved = conn.execute("SELECT 1 FROM app_settings WHERE key = %s", (STEPS[step],)).fetchall()
    assert moved == []  # its place did not pass the mail it has not read


@pytest.mark.parametrize("step", STEPS)
def test_an_erase_signed_after_the_reader_looked_is_still_left_out_of_its_select(
    conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    url = url_of(conn)
    taken_and_newer(conn, url)
    seen = parsed(monkeypatch, step)
    real = mail_hold.live

    async def then_signed(c: Any) -> bool:
        out = await real(c)
        job(conn, "mail", EVERYTHING)
        return out

    monkeypatch.setattr(mail_hold, "live", then_signed)
    run_step(url, step)
    assert seen == ["testo new"]


def test_trips_read_nothing_a_queued_erase_takes(conn: psycopg.Connection) -> None:
    ready(conn)
    url = url_of(conn)
    sync(url, mail("old", OLD), mail("new", NEW))
    conn.execute("UPDATE email_messages SET intake_status = 'done'")
    job(conn, "mail", BEFORE)

    async def refresh() -> None:
        pool = await open_pool(url, max_size=2)
        try:
            await TripsService(pool, owner=owner_at(), clock=lambda: NOW).refresh()
        finally:
            await pool.close()

    asyncio.run(refresh())
    read = conn.execute("SELECT id FROM email_messages WHERE trip_read_at IS NOT NULL").fetchall()
    assert read == [("new",)]


# -- money back and the briefing -----------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["erase_signed", "mail_deleted"])
def test_money_back_marks_no_held_mail_as_read_and_a_deleted_one_never_stops_the_scan(
    conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    ready(conn)
    url = url_of(conn)
    sync(url, mail("old", OLD), mail("new", NEW))
    conn.execute("UPDATE email_messages SET intake_status = 'done'")
    real = MoneyBackService._read

    async def meanwhile(self: Any, row: dict[str, Any], *args: Any) -> int:
        if row["id"] == "old":  # read first: the older one
            if what == "erase_signed":
                job(conn, "mail", BEFORE)
            else:
                conn.execute("DELETE FROM email_messages WHERE id = 'old'")
        return await real(self, row, *args)

    monkeypatch.setattr(MoneyBackService, "_read", meanwhile)

    async def scan() -> None:
        pool = await open_pool(url, max_size=2)
        try:
            await MoneyBackService(pool, owner=owner_at(), clock=lambda: NOW).scan()
        finally:
            await pool.close()

    asyncio.run(scan())
    assert conn.execute("SELECT email_id FROM money_reads").fetchall() == [("new",)]


@pytest.mark.parametrize("how", ["asked", "automatic"])
def test_an_erase_signed_while_the_briefing_is_composed_keeps_its_mail_out_of_the_stored_one(
    conn: psycopg.Connection, secrets_key: str, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    ready(conn)
    url = url_of(conn)
    now = rome(2026, 10, 20, 7, 30)
    only_trigger(conn, "time")
    add_triaged_mail(conn, "Lena Prova", "Oggetto da cancellare", now - timedelta(hours=1))
    composed: list[list[str]] = []

    async def body(self: Any, data: Any, trigger: str) -> str:
        composed.append([m.subject for m in data.mail])
        if len(composed) == 1:
            conn.execute(
                "INSERT INTO erase_jobs (id, family, before, tz, state, created_at) "
                "VALUES (gen_random_uuid(), 'mail', %s, %s, 'queued', %s)",
                (now.date() + timedelta(days=1), "Europe/Rome", now),
            )
        return f"Posta: {', '.join(composed[-1])}"

    monkeypatch.setattr(BriefingService, "_body", body)

    async def brief() -> Any:
        async with services(url, secrets_key, FakeModels(), Clock(now)) as env:
            return await (env.briefings.ask() if how == "asked" else env.briefings.on_time())

    got = asyncio.run(brief())
    assert composed[0] == ["Oggetto da cancellare"]
    stored = [r[0] for r in conn.execute("SELECT text FROM briefings").fetchall()]
    assert not any("Oggetto" in text for text in stored)
    if how == "asked":  # composed again without it
        assert composed[1:] == [[]] and stored == [got.text]
    else:  # nothing stored or sent: the next check composes it
        assert got is None and stored == []
        assert conn.execute("SELECT count(*) FROM notifications").fetchone() == (0,)
