"""Contract 2.12: `GET /v1/perception/matters`, the open matters for the app.

The same matters as the chat tool `open_matters` (`perception/live/open_list.py`): the open ones and those
closed in the last 7 days, his own only (never a matter only a stranger's mail states). Structured fields
only: ids, kinds, states, the party's name as the mail wrote it, a wait's event, side and day, the mails'
ids; never a sentence and never mail text. A paired device reads it; 404 `not_found` while the feature
`perception` is off (as every perception route), empty while the user's opt-in is off (as `GET
/v1/questions`). Its log line carries counts only. Synthetic mail only."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from structlog.testing import capture_logs

from pisa.perception.live import open_list
from pisa.perception.store.blobs import BlobStore
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_api import Fake, auth, code, device  # noqa: F401 (the fixture)
from tests.test_perception_copass import TYPES
from tests.test_perception_expectations import fresh_store, ordered
from tests.test_perception_open_list import AT_THE_POINT, LABELS, ZONE, at_the_point

NOW = datetime(2026, 11, 15, 12, tzinfo=UTC)
STRANGER = "<z9@elsewhere.example>"


class Matters(Fake):
    """The runtime's `perception`, its open list read from a real store (`open_list.read`), as the loop does
    while the opt-in is on; no store: the opt-in is off, the empty list."""

    def __init__(self, store: psycopg.Connection | None, found: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.store, self.found = store, found

    async def open_matters(self, lang: str) -> dict[str, Any]:
        self._do("open_matters", lang)
        if self.found is not None:
            return self.found
        if self.store is None:
            return {"items": [], "day": "2026-11-15"}
        return open_list.read(self.store, NOW, lang, labels=LABELS, types=TYPES, zone=ZONE)


@pytest.fixture
def store(test_database_url: str) -> Any:
    with fresh_store(test_database_url, "_matters_api") as c:
        yield c


def serve(client: Any, service: Matters) -> None:
    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    runtime.perception = service


def read(client: Any, token: str) -> Any:
    return client.get("/v1/perception/matters", headers=auth(token))


def test_his_matters_only_never_a_stranger_s(client: Any, device: Any, store: Any, tmp_path: Path) -> None:  # noqa: F811
    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    mine = at_the_point(store, blobs)
    stranger = ordered(store, blobs, STRANGER)  # a model's reading of an unknown sender's mail: not listed
    serve(client, Matters(store))
    with capture_logs() as logs:
        answer = read(client, device[1])
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "items": [
            {
                "matter_id": str(mine),
                "kind": "purchase",
                "party": "Lumen Oak",
                "state": "at_pickup_point",
                "waits_for": {"event": "collected", "by": "you", "due": "2026-11-21"},
                "closed_at": None,
                "mails": [],
            }
        ],
        "closed_days": 7,
    }
    assert str(stranger) not in answer.text
    assert AT_THE_POINT not in answer.text and "Collected" not in answer.text  # no sentence, no label
    (line,) = [e for e in logs if e["event"] == "perception_matters_read"]
    assert line == {"event": "perception_matters_read", "log_level": "info", "items": 1, "open": 1}


def test_the_mails_are_their_ids_only_and_nothing_of_their_text_is_said_or_logged(
    client: Any,
    device: Any,  # noqa: F811
) -> None:
    text = "Your refund of 40 EUR is approved, Sam"  # what a mail said: never in the body or a log
    closed = datetime(2026, 11, 12, 8, 30, tzinfo=UTC)
    found = {
        "items": [
            {
                "matter_id": "00000000-0000-4000-8000-0000000000e1", "kind": "refund",
                "party": "Shop Example",
                "state": "paid", "state_label": text, "open": False, "waits_for": None,
                "closed_on": "2026-11-12", "closed_at": closed, "sources": ["email:m-1", "email:m-2"],
            }
        ],
        "day": "2026-11-15",
    }  # fmt: skip
    serve(client, Matters(None, found))
    with capture_logs() as logs:
        answer = read(client, device[1])
    (item,) = answer.json()["items"]
    assert item["mails"] == ["m-1", "m-2"] and item["closed_at"] == "2026-11-12T08:30:00Z"
    assert text not in answer.text and "label" not in json.dumps(item)
    said = json.dumps([dict(e) for e in logs], default=str)
    for private in (text, "Shop Example", "m-1", "refund"):
        assert private not in said, private


def test_empty_while_the_opt_in_is_off_and_404_while_the_feature_is(client: Any, device: Any) -> None:  # noqa: F811
    serve(client, Matters(None))
    answer = read(client, device[1])
    assert answer.status_code == 200 and answer.json() == {"items": [], "closed_days": 7}
    assert client.get("/v1/perception/matters").status_code == 401  # a paired device only
    client.app.state.runtime.enabled = frozenset()
    off = read(client, device[1])
    assert off.status_code == 404 and code(off) == "not_found"
