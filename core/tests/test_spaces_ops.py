"""Spaces' ops: each op applied and its inverse round-trips; a change is one revision; a turn's ops are one
undo group, an owner's change its own; the history reads back. Synthetic data only."""

from typing import Any

import psycopg
import pytest

from pisa.domain import spaces as rules
from pisa.domain.errors import PisaError
from pisa.ports.spaces import Grounding
from pisa.services.spaces import SpaceService
from tests.spaces_support import place, run

TEXT = {"type": "text", "text": "Day one"}
CHECK = {
    "type": "checklist",
    "title": "Pack",
    "items": [{"text": "tickets"}, {"text": "charger", "done": True}],
}


def _counter() -> Any:
    n = iter(range(1000))
    return lambda prefix: f"{prefix}{next(n)}"


@pytest.mark.parametrize(
    "op",
    [
        {"op": "add", "after": None, "block": {"type": "divider"}},
        {"op": "add", "after": "start", "block": {"type": "section", "title": "Mattina"}},
        {"op": "remove", "block_id": "b1"},
        {"op": "remove", "block_id": "b0"},
        {"op": "move", "block_id": "b0", "after": "b2"},
        {"op": "move", "block_id": "b2", "after": "start"},
        {"op": "update", "block_id": "b0", "fields": {"text": "Day two", "group": "d1"}},
        {"op": "tick", "block_id": "b1", "item_id": "i3", "done": False},
    ],
)
def test_every_op_and_its_inverse_round_trip(op: dict[str, Any]) -> None:
    make = _counter()
    check = {**CHECK, "items": [{**it, "item_id": f"i{n + 2}", "done": it.get("done", False)}
                                for n, it in enumerate(CHECK["items"])]}  # fmt: skip
    start = [rules.Block("b0", TEXT), rules.Block("b1", check), rules.Block("b2", {"type": "divider"}, "d0")]
    done = rules.apply(start, [op], make_id=make)
    assert [b.wire() for b in done.blocks] != [b.wire() for b in start]
    back = rules.apply(done.blocks, done.inverses[0], restore=True, make_id=make)
    assert [b.wire() for b in back.blocks] == [b.wire() for b in start]


def test_an_op_is_refused_whole_and_names_why() -> None:
    blocks = rules.apply([], [{"op": "add", "block": TEXT}]).blocks
    with pytest.raises(rules.SpaceError) as no:
        rules.apply(
            blocks, [{"op": "add", "block": {"type": "divider"}}, {"op": "remove", "block_id": "nope"}]
        )
    assert no.value.code == "not_found"
    with pytest.raises(rules.SpaceError, match="keeps its type"):
        rules.apply(blocks, [{"op": "update", "block_id": blocks[0].block_id, "fields": {"type": "list"}}])
    with pytest.raises(rules.SpaceError, match="a checklist's item"):
        rules.apply(blocks, [{"op": "tick", "block_id": blocks[0].block_id, "item_id": "x", "done": True}])


def test_an_update_keeps_no_code_filled_field_in_its_op_or_its_inverse() -> None:
    """An app echoing a filled block sends code's fields back: neither the op kept nor its inverse holds
    them (a leg's minutes, metres, line and code; an item's hours; an event's content)."""
    pid = "00000000-0000-4000-8000-00000000000a"
    leg = {"from": pid, "to": pid, "mode": "walk"}
    filled = {**leg, "minutes": 12, "distance_m": 900, "polyline": "abc", "code": "ok"}
    slot = {"item_id": "s1", "start": "2026-12-15T10:00", "title": "Pranzo"}
    stale = [  # a block as an older server kept it, with code's fields in it
        rules.Block("m0", {"type": "map", "legs": [filled]}),
        rules.Block("s0", {"type": "schedule", "items": [{**slot, "hours": "open"}]}),
        rules.Block(
            "e0", {"type": "events", "items": [{"tm_event_id": "G5v0Z9", "event": {"name": "Show"}}]}
        ),
    ]
    ops = [
        {"op": "update", "block_id": "m0", "fields": {"legs": [filled, leg]}},
        {"op": "update", "block_id": "s0", "fields": {"items": [{**slot, "hours": "closed"}]}},
        {"op": "update", "block_id": "e0", "fields": {"items": [{"tm_event_id": "G5v0Z9",
                                                                 "event": {"name": "Show"}}]}},
    ]  # fmt: skip
    done = rules.apply(stale, ops)
    kept = str([*done.ops, *done.inverses])
    for word in ("minutes", "distance_m", "polyline", "'code'", "hours", "'event'", "Show"):
        assert word not in kept, word
    assert done.ops[0]["fields"]["legs"] == [leg, leg]
    back = rules.apply(done.blocks, done.inverses[0], restore=True)
    assert back.blocks[0].body["legs"] == [leg]


def test_a_change_is_one_revision_and_its_ops_are_kept_with_their_inverses(db: psycopg.Connection) -> None:
    async def body(s: SpaceService) -> Any:
        made = await s.create("Firenze", "it-IT")
        both = [{"op": "add", "block": TEXT}, {"op": "add", "block": CHECK}]
        one = await s.change(made["space_id"], 0, both,
                             actor="pisa", turn_id="t-1")  # fmt: skip
        return made, one, await s.read(made["space_id"]), await s.history(made["space_id"])

    _, one, space, history = run(db, body)
    assert one["revision"] == 1 and space["revision"] == 1 and space["title"] == "Firenze"
    assert [b["type"] for b in space["blocks"]] == ["text", "checklist"]
    assert all(i["item_id"] for i in space["blocks"][1]["items"])  # code gives every item its id
    assert [(h["revision"], h["n"], h["actor"], h["turn_id"]) for h in history] == [
        (1, 0, "pisa", "t-1"), (1, 1, "pisa", "t-1")
    ]  # fmt: skip
    assert space["ai_label"]


def test_a_turn_is_one_undo_group_and_an_owner_change_its_own(db: psycopg.Connection) -> None:
    async def body(s: SpaceService) -> Any:
        sid = (await s.create("Progetto", "it-IT"))["space_id"]
        await s.change(sid, 0, [{"op": "add", "block": TEXT}], actor="pisa", turn_id="t-1")
        await s.change(sid, 1, [{"op": "add", "block": CHECK}], actor="pisa", turn_id="t-1")  # the same turn
        space = await s.read(sid)
        check = space["blocks"][1]
        item = check["items"][0]["item_id"]
        await s.change(sid, 2, [{"op": "tick", "block_id": check["block_id"], "item_id": item, "done": True}],
                       actor="owner")  # fmt: skip
        await s.change(
            sid, 3, [{"op": "move", "block_id": check["block_id"], "after": "start"}], actor="owner"
        )
        await s.undo(sid)  # the owner's move
        after_move = await s.read(sid)
        await s.undo(sid)  # the owner's tick
        after_tick = await s.read(sid)
        await s.undo(sid)  # pisa's whole turn: both adds
        after_turn = await s.read(sid)
        with pytest.raises(PisaError) as nothing:
            await s.undo(sid)
        return after_move, after_tick, after_turn, nothing.value.code, await s.history(sid)

    after_move, after_tick, after_turn, code, history = run(db, body)
    assert [b["type"] for b in after_move["blocks"]] == ["text", "checklist"]
    assert after_move["blocks"][1]["items"][0]["done"] is True
    assert after_tick["blocks"][1]["items"][0]["done"] is False
    assert after_turn["blocks"] == [] and after_turn["revision"] == 7
    assert code == "undo_expired"
    assert {h["undo"] for h in history if h["revision"] > 4} == {True}


def test_a_stale_base_revision_is_a_conflict_with_the_current_revision(db: psycopg.Connection) -> None:
    async def body(s: SpaceService) -> Any:
        sid = (await s.create("Firenze", "it-IT"))["space_id"]
        await s.change(sid, 0, [{"op": "add", "block": TEXT}], actor="owner")
        with pytest.raises(PisaError) as stale:
            await s.change(sid, 0, [{"op": "add", "block": TEXT}], actor="pisa")
        return stale.value, await s.read(sid)

    err, space = run(db, body)
    assert err.code == "space_conflict" and err.extra == {"revision": 1}
    assert len(space["blocks"]) == 1


def test_the_owner_names_only_google_places_pisa_holds(db: psycopg.Connection) -> None:
    google, osm = place(db), place(db, google=False)

    async def body(s: SpaceService) -> Any:
        sid = (await s.create("Giro", "it-IT"))["space_id"]
        await s.change(
            sid, 0, [{"op": "add", "block": {"type": "places", "place_ids": [google]}}], actor="owner"
        )
        with pytest.raises(PisaError) as other:
            await s.change(sid, 1, [{"op": "add", "block": {"type": "places", "place_ids": [osm]}}],
                           actor="owner")  # fmt: skip
        with pytest.raises(PisaError) as again:  # pisa: a Google place found this turn, but not Google's
            await s.change(sid, 1, [{"op": "add", "block": {"type": "places", "place_ids": [osm]}}],
                           actor="pisa", grounding=Grounding(places={osm: "google"}))  # fmt: skip
        return other.value.code, again.value.code

    assert run(db, body) == ("space_place_unknown", "space_place_unknown")


def test_delete_takes_the_space_its_blocks_and_its_history(db: psycopg.Connection) -> None:
    async def body(s: SpaceService) -> Any:
        sid = (await s.create("Firenze", "it-IT"))["space_id"]
        await s.change(sid, 0, [{"op": "add", "block": TEXT}], actor="owner")
        await s.delete(sid)
        with pytest.raises(PisaError) as gone:
            await s.read(sid)
        return gone.value.code

    assert run(db, body) == "not_found"
    assert db.execute("SELECT count(*) FROM space_blocks").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM space_ops").fetchone() == (0,)


def test_a_created_calendar_event_is_written_into_its_schedule_item(db: psycopg.Connection) -> None:
    """The batched calendar approval reports each event (created or failed) by its item: a created one's
    event id goes into the schedule item, as pisa's op; a failed one changes nothing."""

    async def body(s: SpaceService) -> Any:
        sid = (await s.create("Settimana", "it-IT"))["space_id"]
        items = [{"item_id": "m1", "start": "2026-12-15T10:00", "title": "Allineamento"},
                 {"item_id": "m2", "start": "2026-12-16T10:00", "title": "Revisione"}]  # fmt: skip
        await s.change(sid, 0, [{"op": "add", "block": {"type": "schedule", "items": items}}], actor="owner")
        await s.event_reported(sid, "m1", "created", "primary/evt-0001")
        await s.event_reported(sid, "m2", "failed", None)
        await s.event_reported(sid, "gone", "created", "primary/evt-0002")  # no such item: nothing
        return await s.read(sid), await s.history(sid)

    space, history = run(db, body)
    m1, m2 = space["blocks"][0]["items"]
    assert m1["event_id"] == "primary/evt-0001" and "event_id" not in m2
    assert space["revision"] == 2 and history[0]["actor"] == "pisa"
