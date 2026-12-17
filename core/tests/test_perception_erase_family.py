"""The erase families that reach perception (design 4.1, D12 (c)): `mail` also erases perception's copies of
mail, by age; the new family `perception` erases everything perception holds and nothing of
`email_messages`; the preview, the counts and the background job work for both; a resumed job counts each
row once; a server whose perception store holds rows but whose eraser is not wired refuses rather than skip
them; and "turn off and delete" is the state change followed by the erase of the family `perception`, up to
now."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg import AsyncConnection, sql
from psycopg_pool import AsyncConnectionPool

from pisa.domain import erase as rules
from pisa.domain import retention as retention_rules
from pisa.perception.store import erase as eraser
from pisa.perception.store.blobs import BlobError, BlobStore
from pisa.perception.store.migrate import migrate as migrate_perception
from pisa.services import erase
from pisa.services.erase import EraseService, Perception
from tests.conftest import cloned_database
from tests.owner import owner_at
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import TYPES, run
from tests.test_perception_expectations import order_mail, order_plan

TZ = "Europe/Rome"
ROME = ZoneInfo(TZ)  # the erase's dates are the owner's days, never the machine's
NOW = datetime.now(UTC)


def _clock() -> datetime:
    return NOW


def when(days: int) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def url() -> Iterator[str]:
    with cloned_database("pisa_test_erase_family") as u:
        migrate_perception(u)
        yield u


@pytest.fixture
def db(url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(url, autocommit=True) as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


@pytest.fixture
def kit(blobs: BlobStore) -> Perception:
    return Perception(TYPES, "strict", blobs)


def two_mails(db: psycopg.Connection, blobs: BlobStore) -> tuple[bytes, bytes]:
    """An old order (45 days: its matter and its mail row) and a recent mail (2 days), each with the product's
    own copy in `email_messages`."""
    old = order_mail("<old1@lumen-oak.example>", when(45))
    run(db, blobs, old, order_plan(old))
    new = order_mail("<new1@lumen-oak.example>", when(2))
    run(db, blobs, new, order_plan(new))
    for ref, days in (("old1", 45), ("new1", 2)):
        db.execute(
            "INSERT INTO email_messages (id, thread_id, sent_at, body) VALUES (%s, %s, %s, 'x')",
            (ref, ref, NOW - timedelta(days=days)),
        )
    return bytes.fromhex(old["id"].removeprefix("sha256:")), bytes.fromhex(new["id"].removeprefix("sha256:"))


def count(db: psycopg.Connection, table: str, schema: str = "perception") -> int:
    row = db.execute(
        sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(schema), sql.Identifier(table))
    ).fetchone()
    return int(row[0]) if row else 0


def go(url: str, work: Any) -> Any:
    async def main() -> Any:
        async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
            return await work(conn)

    return asyncio.run(main())


# -- the family table ----------------------------------------------------------------------------------------


def test_the_family_table_names_perception_and_gives_mail_its_provenance_part() -> None:
    assert "perception" in rules.FAMILY_NAMES and rules.FAMILIES["perception"] == ()
    assert rules.PROVENANCE["mail"] == (rules.Provenance(("mail",)),)
    assert rules.PROVENANCE["perception"] == (rules.Provenance(None, journal=True),)
    assert set(rules.PROVENANCE) <= set(rules.FAMILIES)
    names = rules.UI_NAMES["perception"]
    assert names == {
        "en": "What pisa worked out from your mail",
        "it": "Ciò che pisa ha ricavato dalla tua posta",
    }


def test_a_provenance_part_has_the_cutoff_of_the_table_parts() -> None:
    part = rules.PROVENANCE["mail"][0]
    today = NOW.astimezone(ROME).date()
    assert rules.at(part, today + timedelta(days=1), TZ, NOW) == NOW + rules.ASKED
    assert rules.at(part, today, TZ, NOW) == rules.cutoff(today, TZ)


# -- mail also erases perception's copy ----------------------------------------------------------------------


def test_the_mail_family_counts_and_erases_perception_s_copy_by_age(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    old, new = two_mails(db, blobs)
    before = (NOW - timedelta(days=10)).astimezone(ROME).date()

    async def preview(conn: Any) -> Any:
        return await erase.count(conn, "mail", before, TZ, NOW, perception=kit)

    tables, children = go(url, preview)
    assert tables["email_messages"] == 1 and tables["perception.observation"] == 1
    assert children["perception.part"] > 0 and children["perception.support"] > 0
    assert count(db, "observation") == 2  # a preview changes nothing

    async def delete(conn: Any) -> Any:
        return await erase.delete(conn, "mail", before, TZ, NOW, perception=kit)

    gone_tables, gone_children = go(url, delete)
    assert gone_tables["email_messages"] == 1 and gone_tables["perception.observation"] == 1
    assert gone_children["perception.support"] == children["perception.support"]  # the preview was exact
    left = [bytes(r[0]) for r in db.execute("SELECT id FROM perception.observation").fetchall()]
    assert left == [new] and old not in left
    assert db.execute("SELECT id FROM email_messages").fetchall() == [("new1",)]


def test_the_perception_family_erases_what_perception_holds_and_leaves_email_messages(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)
    tomorrow = NOW.astimezone(ROME).date() + timedelta(days=1)

    async def delete(conn: Any) -> Any:
        return await erase.delete(conn, "perception", tomorrow, TZ, NOW, perception=kit)

    tables, children = go(url, delete)
    assert tables == {"perception.observation": 2} and children["perception.node"] > 0
    for table in ("observation", "node", "edge", "facet", "support", "part", "matter_head", "change_log"):
        assert count(db, table) == 0, table
    assert count(db, "email_messages", "public") == 2  # the product's own copy is the mail family's


def test_the_perception_family_by_age_keeps_the_journal_and_the_newer(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)
    before = (NOW - timedelta(days=10)).astimezone(ROME).date()

    async def delete(conn: Any) -> Any:
        return await erase.delete(conn, "perception", before, TZ, NOW, perception=kit)

    go(url, delete)
    assert count(db, "observation") == 1 and count(db, "change_log") > 0


def test_an_unknown_family_still_names_the_ones_there_are() -> None:
    from pisa.domain.errors import PisaError

    with pytest.raises(PisaError) as refused:
        erase._family("nothing")
    assert "perception" in refused.value.action


# -- a server whose eraser is not wired ----------------------------------------------------------------------


def test_perception_rows_with_no_eraser_wired_are_refused_not_skipped(
    url: str, db: psycopg.Connection, blobs: BlobStore
) -> None:
    two_mails(db, blobs)

    async def delete(conn: Any) -> Any:
        return await erase.delete(conn, "mail", NOW.astimezone(ROME).date() + timedelta(days=1), TZ, NOW)

    with pytest.raises(erase.EraseIncomplete, match="perception"):
        go(url, delete)
    assert count(db, "observation") == 2


def test_a_server_with_no_perception_schema_erases_as_before(db: psycopg.Connection, url: str) -> None:
    db.execute("DROP SCHEMA perception CASCADE")

    async def delete(conn: Any) -> Any:
        return await erase.delete(conn, "mail", NOW.astimezone(ROME).date() + timedelta(days=1), TZ, NOW)

    tables, _ = go(url, delete)
    assert "perception.observation" not in tables


# -- the job -------------------------------------------------------------------------------------------------


def job(db: psycopg.Connection, family: str, before: date, state: str = "queued") -> Any:
    erase_id = uuid4()
    db.execute(
        "INSERT INTO erase_jobs (id, family, before, tz, state, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
        (erase_id, family, before, TZ, state, NOW),
    )
    return erase_id


def state(db: psycopg.Connection, erase_id: Any) -> dict[str, Any]:
    row = db.execute(
        "SELECT state, count, tables, children, failure FROM erase_jobs WHERE id = %s", (erase_id,)
    ).fetchone()
    assert row is not None
    return dict(zip(("state", "count", "tables", "children", "failure"), row, strict=True))


def test_the_job_counts_then_erases_and_writes_its_counts_with_each_batch(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)
    erase_id = job(db, "perception", NOW.astimezone(ROME).date() + timedelta(days=1))
    asyncio.run(erase.run(url, erase_id, _clock, perception=kit))
    done = state(db, erase_id)
    assert done["state"] == "done" and done["tables"]["perception.observation"] == 2
    assert done["count"] == sum(done["tables"].values()) + sum(done["children"].values())
    assert count(db, "observation") == 0


def test_a_resumed_job_counts_each_row_once(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_mails(db, blobs)
    tomorrow = NOW.astimezone(ROME).date() + timedelta(days=1)
    clean = go(url, lambda c: erase.count(c, "perception", tomorrow, TZ, NOW, perception=kit))
    clean_total = sum(clean[0].values()) + sum(clean[1].values())
    monkeypatch.setattr(retention_rules, "BATCH", 1)  # one observation a batch
    erase_id = job(db, "perception", tomorrow)
    real, calls = eraser._erase_batch, {"n": 0}

    def dies_in_the_second(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("inside") is not None:  # the job's own batches (the count's dry run has no callback)
            calls["n"] += 1
            if calls["n"] == 2:
                raise asyncio.CancelledError  # the process dies with the second batch not committed
        return real(*args, **kwargs)

    monkeypatch.setattr(eraser, "_erase_batch", dies_in_the_second)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(erase.run(url, erase_id, _clock, perception=kit))
    killed = state(db, erase_id)
    assert killed["state"] == "running" and killed["tables"]["perception.observation"] == 1
    assert count(db, "observation") == 1
    monkeypatch.setattr(eraser, "_erase_batch", real)
    assert asyncio.run(erase.run_pending(url, _clock, perception=kit)) == 1
    done = state(db, erase_id)
    assert done["state"] == "done" and done["count"] == clean_total
    assert done["tables"]["perception.observation"] == 2  # once each, not three
    assert sum(done["tables"].values()) + sum(done["children"].values()) == clean_total


def test_a_failed_erase_job_keeps_the_class_and_no_text(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_mails(db, blobs)
    erase_id = job(db, "perception", NOW.astimezone(ROME).date() + timedelta(days=1))

    def boom(*_: Any, **__: Any) -> Any:
        raise eraser.Unreachable("reachable:support.edge")

    monkeypatch.setattr(eraser, "_erase_batch", boom)
    asyncio.run(erase.run(url, erase_id, _clock, perception=kit))
    failed = state(db, erase_id)
    assert failed["state"] == "failed" and failed["failure"] == "Unreachable"
    assert count(db, "observation") == 2  # nothing was taken half way


@pytest.mark.parametrize("family", ["mail", "perception"])
def test_a_blob_error_in_the_perception_step_keeps_the_mail_and_a_retry_completes_it(
    url: str,
    db: psycopg.Connection,
    blobs: BlobStore,
    kit: Perception,
    monkeypatch: pytest.MonkeyPatch,
    family: str,
) -> None:
    """Derived copies go before the mail: a non-transient failure in the perception step (a blob error) leaves
    `email_messages` whole, the job `failed` (never done), and nothing is half erased the other way round.
    A failed job is not resumed (only queued and running ones are); the same signed erase, asked again, is a
    new job (the one-live-job index covers queued and running only) and completes it."""
    old, _ = two_mails(db, blobs)
    address = blobs.put(db, b"an encrypted attachment", "application/pdf")  # the old mail's encrypted blob
    db.execute(
        "UPDATE perception.part SET blob_digest = %s WHERE (observation_id, part_id) IN "
        "(SELECT observation_id, part_id FROM perception.part WHERE observation_id = %s LIMIT 1)",
        (address, old),
    )
    before = (
        NOW.astimezone(ROME).date() + timedelta(days=1)
        if family == "perception"
        else (NOW - timedelta(days=10)).astimezone(ROME).date()
    )
    erase_id = job(db, family, before)
    real, calls = BlobStore.destroy, {"n": 0}

    def broken(*args: Any, **kwargs: Any) -> bool:
        calls["n"] += 1
        if calls["n"] > 1:  # the job's count (a dry run, rolled back) passes; the real batch fails
            raise BlobError("blob_unreadable")
        return real(*args, **kwargs)

    monkeypatch.setattr(BlobStore, "destroy", broken)
    asyncio.run(erase.run(url, erase_id, _clock, perception=kit))
    failed = state(db, erase_id)
    assert failed["state"] == "failed" and failed["failure"] == "BlobError"
    assert count(db, "email_messages", "public") == 2  # the mail is kept
    assert count(db, "blob") == 1
    assert asyncio.run(erase.run_pending(url, _clock, perception=kit)) == 0  # a failed job is not resumed
    monkeypatch.setattr(BlobStore, "destroy", real)

    async def retry() -> Any:
        pool, svc = service(url, kit)
        await pool.open()
        try:
            started = await svc.start(family, before)
            await svc.settled()
            return started, await svc.job(started["erase_id"])
        finally:
            await pool.close()

    started, again = asyncio.run(retry())
    assert str(started["erase_id"]) != str(erase_id) and again["state"] == "done"
    assert count(db, "blob") == 0  # the blob and its key went with the observation
    assert count(db, "observation") == (0 if family == "perception" else 1)
    assert count(db, "email_messages", "public") == (2 if family == "perception" else 1)
    assert again["tables"].get("perception.observation", 0) >= 1
    assert again["tables"].get("email_messages", 0) == (0 if family == "perception" else 1)


def test_the_provenance_parts_go_before_the_family_s_own_tables(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_mails(db, blobs)
    seen: list[int] = []
    real = eraser.sweep

    def watching(*args: Any, **kwargs: Any) -> Any:
        seen.append(count(db, "email_messages", "public"))  # the mail, when the perception step starts
        return real(*args, **kwargs)

    monkeypatch.setattr(eraser, "sweep", watching)
    before = (NOW - timedelta(days=10)).astimezone(ROME).date()
    tables, _ = go(url, lambda c: erase.delete(c, "mail", before, TZ, NOW, perception=kit))
    assert seen == [2] and tables["email_messages"] == 1 and tables["perception.observation"] == 1


# -- the service: preview and turn off and delete ------------------------------------------------------------


def service(url: str, kit: Perception) -> tuple[AsyncConnectionPool[AsyncConnection], EraseService]:
    pool: AsyncConnectionPool[AsyncConnection] = AsyncConnectionPool(
        url, min_size=1, max_size=3, open=False, kwargs={"autocommit": True}
    )
    return pool, EraseService(pool, owner=owner_at(TZ), clock=_clock, perception=kit)


def test_the_preview_of_the_perception_family_counts_without_deleting(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)

    async def main() -> Any:
        pool, svc = service(url, kit)
        await pool.open()
        try:
            return await svc.preview("perception", NOW.astimezone(ROME).date() + timedelta(days=1))
        finally:
            await pool.close()

    seen = asyncio.run(main())
    assert seen["family"] == "perception" and seen["tables"] == {"perception.observation": 2}
    assert seen["count"] > 2 and count(db, "observation") == 2


def test_turn_off_and_delete_turns_off_first_then_erases_the_perception_family_up_to_now(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)
    order: list[str] = []

    async def off() -> None:
        order.append(f"off:{count(db, 'observation')}")  # nothing erased yet when the state changes

    async def main() -> Any:
        pool, svc = service(url, kit)
        await pool.open()
        try:
            started = await svc.turn_off_and_delete(off, device_id=None)
            again = await svc.turn_off_and_delete(off, device_id=None)
            await svc.settled()
            return started, again, await svc.job(started["erase_id"])
        finally:
            await pool.close()

    started, again, finished = asyncio.run(main())
    assert order[0] == "off:2" and started["family"] == "perception"
    assert started["before"] == (NOW.astimezone(ROME).date() + timedelta(days=1)).isoformat()
    assert again["erase_id"] == started["erase_id"] or again["state"] == "done"
    assert finished["state"] == "done"
    assert count(db, "observation") == 0 and count(db, "change_log") == 0
    assert count(db, "email_messages", "public") == 2  # the product's mail is the mail family's


def test_a_turn_off_that_fails_erases_nothing(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)

    async def off() -> None:
        raise RuntimeError("the state change failed")

    async def main() -> None:
        pool, svc = service(url, kit)
        await pool.open()
        try:
            with pytest.raises(RuntimeError):
                await svc.turn_off_and_delete(off, device_id=None)
        finally:
            await pool.close()

    asyncio.run(main())
    assert count(db, "observation") == 2
    assert db.execute("SELECT count(*) FROM erase_jobs").fetchone() == (0,)


# -- the API process with no perception kit (api-lan: another uid, the blob folder unreadable) --


def api_without_kit(url: str) -> tuple[AsyncConnectionPool[AsyncConnection], EraseService]:
    pool: AsyncConnectionPool[AsyncConnection] = AsyncConnectionPool(
        url, min_size=1, max_size=3, open=False, kwargs={"autocommit": True}
    )
    return pool, EraseService(pool, owner=owner_at(TZ), clock=_clock, perception=None)


@pytest.mark.parametrize("family", ["mail", "perception"])
def test_a_job_the_api_without_a_kit_starts_deletes_nothing_and_waits_for_the_worker(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception, family: str
) -> None:
    """Erasure is never partial: with the store holding rows and no kit in this process, no table of the
    family goes (not `email_messages` before the refusal), the job is never done, and the worker's resume
    (which has the kit) completes it, the blobs' keys with it."""
    two_mails(db, blobs)
    tomorrow = NOW.astimezone(ROME).date() + timedelta(days=1)

    async def api() -> Any:
        pool, svc = api_without_kit(url)
        await pool.open()
        try:
            started = await svc.start(family, tomorrow)
            await svc.settled()
            await svc.resume()  # the API's own start-up resume, also without the kit
            await svc.settled()
            return started, await svc.job(started["erase_id"])
        finally:
            await pool.close()

    started, meanwhile = asyncio.run(api())
    assert meanwhile["state"] in ("queued", "running") and meanwhile["failure"] is None
    assert meanwhile["finished_at"] is None
    assert count(db, "email_messages", "public") == 2 and count(db, "observation") == 2
    assert meanwhile["tables"].get("email_messages", 0) == 0
    assert asyncio.run(erase.run_pending(url, _clock, perception=kit)) == 1  # the worker
    done = state(db, started["erase_id"])
    assert done["state"] == "done" and count(db, "observation") == 0
    assert count(db, "email_messages", "public") == (0 if family == "mail" else 2)


def test_a_family_that_perception_holds_nothing_for_still_runs_without_a_kit(
    url: str, db: psycopg.Connection
) -> None:
    db.execute(
        "INSERT INTO email_messages (id, thread_id, sent_at, body) VALUES ('a', 'a', %s, 'x')",
        (NOW - timedelta(days=45),),
    )

    async def api() -> Any:
        pool, svc = api_without_kit(url)
        await pool.open()
        try:
            started = await svc.start("mail", NOW.astimezone(ROME).date() + timedelta(days=1))
            await svc.settled()
            return await svc.job(started["erase_id"])
        finally:
            await pool.close()

    assert asyncio.run(api())["state"] == "done" and count(db, "email_messages", "public") == 0


def test_turn_off_and_delete_without_a_kit_turns_off_and_leaves_the_erase_to_the_worker(
    url: str, db: psycopg.Connection, blobs: BlobStore, kit: Perception
) -> None:
    two_mails(db, blobs)
    off: list[int] = []

    async def turned_off() -> None:
        off.append(1)

    async def api() -> Any:
        pool, svc = api_without_kit(url)
        await pool.open()
        try:
            started = await svc.turn_off_and_delete(turned_off, device_id=None)
            await svc.settled()
            return await svc.job(started["erase_id"])
        finally:
            await pool.close()

    meanwhile = asyncio.run(api())
    assert off == [1] and meanwhile["state"] in ("queued", "running")
    assert count(db, "observation") == 2
    assert asyncio.run(erase.run_pending(url, _clock, perception=kit)) == 1
    assert state(db, meanwhile["erase_id"])["state"] == "done" and count(db, "observation") == 0


def test_the_erase_importers_stay_the_apis_only() -> None:
    """No conversation tool, night job or outside text imports the deletion; the new function is the API's."""
    root = Path(erase.__file__).resolve().parents[1]
    importers = {
        p.relative_to(root).as_posix()
        for p in root.rglob("*.py")
        if "turn_off_and_delete" in p.read_text() and p.name != "erase.py"
    }
    assert importers <= {"api/perception.py"}
