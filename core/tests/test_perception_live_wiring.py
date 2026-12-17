"""The live loop's wiring (design 1.3 and C2's left-over): the eraser reaches perception's store from the
runtime and the maintenance; the erase job takes the PERCEPTION lock; the retention step purges what a
disconnected Google leaves and runs without the feature."""

import asyncio
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from pydantic import SecretStr

from pisa.infra import locks
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.migrate import migrate as migrate_perception
from pisa.services import erase
from pisa.services.erase import Perception
from pisa.services.perception_live import PerceptionLive, deps_for
from pisa.services.runtime import erase_kit
from pisa.settings import get_perception_settings
from tests.conftest import cloned_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import TYPES
from tests.test_perception_erase_family import NOW, ROME, _clock, job, state, two_mails


@pytest.fixture
def url() -> Iterator[str]:
    with cloned_database("pisa_test_live_wiring") as u:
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


def settings_with(monkeypatch: pytest.MonkeyPatch, blobs: Path | None, key: SecretStr | None) -> Any:
    monkeypatch.setenv("PISA_PERCEPTION_BLOBS", str(blobs) if blobs else "")
    get_perception_settings.cache_clear()
    return SimpleNamespace(secrets_key=key)


def test_the_eraser_is_wired_only_when_the_blob_root_and_the_key_are(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    try:
        assert erase_kit(settings_with(monkeypatch, None, FAKE_ROOT_SECRET)) is None  # no blob root
        assert erase_kit(settings_with(monkeypatch, tmp_path / "b", None)) is None  # no key
        kit_ = erase_kit(settings_with(monkeypatch, tmp_path / "b", FAKE_ROOT_SECRET))
        assert isinstance(kit_, Perception) and kit_.rule == "strict"
        monkeypatch.setenv("PISA_PERCEPTION_CORROBORATION", "two_reads")
        get_perception_settings.cache_clear()
        assert deps_for(settings_with(monkeypatch, tmp_path / "b", FAKE_ROOT_SECRET)) is None  # not strict
    finally:
        monkeypatch.delenv("PISA_PERCEPTION_CORROBORATION", raising=False)
        get_perception_settings.cache_clear()


def test_the_runtime_holds_the_loop_and_the_eraser_it_is_given(client: Any) -> None:
    runtime = client.app.state.runtime
    assert isinstance(runtime.perception, PerceptionLive)
    assert runtime.erase._perception is None  # a test server has no blob root: not wired, so it refuses


def test_the_erase_job_waits_for_the_perception_lock(
    url: str,
    db: psycopg.Connection,
    blobs: Any,
    kit: Perception,
) -> None:
    two_mails(db, blobs)
    erase_id = job(db, "perception", NOW.astimezone(ROME).date() + timedelta(days=1))
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with psycopg.connect(url, autocommit=True) as other, other.transaction():
            other.execute("SELECT pg_advisory_xact_lock(%s)", (locks.PERCEPTION,))
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    threading.Timer(1.0, release.set).start()
    started = time.monotonic()
    asyncio.run(erase.run(url, erase_id, _clock, perception=kit))
    assert time.monotonic() - started >= 0.9
    thread.join()
    assert state(db, erase_id)["state"] == "done"


def test_the_perception_lock_id_is_used_by_no_other_lock() -> None:
    ids = {name: v for name, v in vars(locks).items() if name.isupper() and isinstance(v, int)}
    assert ids["PERCEPTION"] == 7_114
    assert [n for n, v in ids.items() if v == ids["PERCEPTION"]] == ["PERCEPTION"]
    assert len(set(ids.values())) == len(ids)  # no two locks share an id
