"""The spaces contract over REST: the list, a space, the owner's ops (actor owner), undo and history; the
block whitelist and its limits (24 blocks a group); a stale base revision is 409 `space_conflict` with the
current revision; a non-Google place is `space_place_unknown`. Synthetic data only."""

from typing import Any

import psycopg
import pytest

from pisa.domain import spaces as rules
from pisa.services.spaces import SpaceService
from tests.conftest import pair
from tests.spaces_support import place, run


def _space(db: psycopg.Connection) -> str:
    async def body(s: SpaceService) -> str:
        return str((await s.create("Firenze", "it-IT"))["space_id"])

    return str(run(db, body))


def _hdr(db: psycopg.Connection) -> dict[str, str]:
    _, token = pair(db)
    return {"Authorization": f"Bearer {token}"}


def test_the_vocabulary_is_today_s_sheet_blocks_plus_the_new_ones() -> None:
    assert set(rules.BLOCK_TYPES) == {
        "text", "image", "link", "list", "fact", "section", "table", "stat", "chips", "divider", "diagram",
        "chart", "timeline", "checklist", "schedule", "events", "map", "places", "progress", "sources",
        "drawing",
    }  # fmt: skip


@pytest.mark.parametrize(
    "block",
    [
        {"type": "web_page", "html": "<b>x</b>"},  # no such block
        {"type": "text", "text": "x", "html": "<b>x</b>"},  # a key the type doesn't take
        {"type": "events", "items": [{"tm_event_id": "G5v0Z9", "name": "a show"}]},  # ids only
        {"type": "map", "pins": [{"place_id": "ChIJ-not-pisa-s", "n": 1}]},
        {"type": "progress", "of": "b1", "bind": ["gps"]},
        {"type": "timeline", "items": [{"at": "2026-12-12", "label": "a", "depends_on": ["zz"]}]},
        {"type": "sources", "links": [{"url": "http://example.com", "title": "x"}]},
    ],
)
def test_a_block_outside_the_whitelist_is_refused(block: dict[str, Any]) -> None:
    with pytest.raises(rules.SpaceError) as no:
        rules.apply([], [{"op": "add", "block": block}])
    assert no.value.code == "validation_failed"


def test_code_s_fields_are_never_the_model_s() -> None:
    a, b = "0" * 8 + "-0000-4000-8000-" + "0" * 12, "1" * 8 + "-1111-4111-8111-" + "1" * 12
    done = rules.apply([], [
        {"op": "add", "block": {"type": "map", "legs": [{"from": a, "to": b, "mode": "walk", "minutes": 3,
                                                         "polyline": "abc", "distance_m": 9}]}},
        {"op": "add", "block": {"type": "schedule", "items": [
            {"start": "2026-12-12T09:00", "title": "Colazione", "place_id": a, "hours": "open"}]}},
    ])  # fmt: skip
    leg = done.blocks[0].body["legs"][0]
    assert leg == {"from": a, "to": b, "mode": "walk"}
    assert "hours" not in done.blocks[1].body["items"][0]


def test_at_most_24_blocks_a_group() -> None:
    full = [{"op": "add", "block": {"type": "divider", "group": "d1"}} for _ in range(rules.GROUP_BLOCKS_MAX)]
    blocks = rules.apply([], full).blocks
    other = rules.apply(blocks, [{"op": "add", "block": {"type": "divider", "group": "d2"}}])
    assert len(other.blocks) == rules.GROUP_BLOCKS_MAX + 1
    with pytest.raises(rules.SpaceError, match="24 blocks a group"):
        rules.apply(blocks, [{"op": "add", "block": {"type": "divider", "group": "d1"}}])


def test_rest_lists_reads_changes_undoes_and_reads_the_history(client: Any, db: psycopg.Connection) -> None:
    sid, hdr = _space(db), _hdr(db)
    listed = client.get("/v1/spaces", headers=hdr)
    assert listed.status_code == 200, listed.text
    assert [s["space_id"] for s in listed.json()["spaces"]] == [sid]
    ops = {"base_revision": 0, "ops": [
        {"op": "add", "block": {"type": "checklist", "items": [{"text": "biglietti"}]}},
        {"op": "add", "after": "start", "block": {"type": "section", "title": "Sabato", "group": "sab"}},
    ]}  # fmt: skip
    changed = client.post(f"/v1/spaces/{sid}/ops", json=ops, headers=hdr)
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 1
    space = client.get(f"/v1/spaces/{sid}", headers=hdr).json()
    assert [b["type"] for b in space["blocks"]] == ["section", "checklist"]
    assert space["blocks"][0]["group"] == "sab" and space["ai_label"]
    check = space["blocks"][1]
    tick = {
        "base_revision": 1,
        "ops": [
            {
                "op": "tick",
                "block_id": check["block_id"],
                "item_id": check["items"][0]["item_id"],
                "done": True,
            }
        ],
    }
    assert client.post(f"/v1/spaces/{sid}/ops", json=tick, headers=hdr).json()["revision"] == 2
    history = client.get(f"/v1/spaces/{sid}/history", headers=hdr).json()["items"]
    assert [(h["revision"], h["actor"], h["op"]["op"]) for h in history] == [
        (2, "owner", "tick"), (1, "owner", "add"), (1, "owner", "add")
    ]  # fmt: skip
    undone = client.post(f"/v1/spaces/{sid}/undo", headers=hdr)
    assert undone.status_code == 200 and undone.json()["revision"] == 3
    again = client.get(f"/v1/spaces/{sid}", headers=hdr).json()
    assert again["blocks"][1]["items"][0]["done"] is False


def test_a_stale_revision_is_409_with_the_current_one(client: Any, db: psycopg.Connection) -> None:
    sid, hdr = _space(db), _hdr(db)
    add = {"base_revision": 0, "ops": [{"op": "add", "block": {"type": "divider"}}]}
    assert client.post(f"/v1/spaces/{sid}/ops", json=add, headers=hdr).status_code == 200
    stale = client.post(f"/v1/spaces/{sid}/ops", json=add, headers=hdr)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "space_conflict" and stale.json()["error"]["revision"] == 1


def test_a_place_that_is_not_google_s_is_refused(client: Any, db: psycopg.Connection) -> None:
    sid, hdr, osm = _space(db), _hdr(db), place(db, google=False)
    add = {"base_revision": 0, "ops": [{"op": "add", "block": {"type": "places", "place_ids": [osm]}}]}
    refused = client.post(f"/v1/spaces/{sid}/ops", json=add, headers=hdr)
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "space_place_unknown"
    bad = client.post(f"/v1/spaces/{sid}/ops", json={"base_revision": 0, "ops": [
        {"op": "add", "block": {"type": "nope"}}]}, headers=hdr)  # fmt: skip
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "validation_failed"
    assert client.get("/v1/spaces/00000000-0000-4000-8000-000000000000", headers=hdr).status_code == 404
