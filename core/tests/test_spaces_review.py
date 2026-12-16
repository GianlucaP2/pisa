"""A space read against the real places services and a fake Google: legs and hours follow his provider
settings and the key Google is called with is the one his adapter uses; one read makes one Details call a
place and one routes call a leg (nothing kept across reads); only Google's coordinates under 30 days old are
used, else the place is read first; his own changes keep a Google name as its mark, an echoed filled block
passes, a title pisa sets is marked too, and the calendar's write-back is no undo of his. Synthetic data
only."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg

from pisa.domain import spaces as rules
from pisa.ports.spaces import Grounding
from pisa.services.runtime import space_facts
from pisa.services.spaces import SpaceService
from tests.assistant_env import set_settings
from tests.owner import owner_at
from tests.places_env import GOOGLE_KEY, TZ, PlaceEnv, run_places
from tests.places_fake import FakePlaces

NOW = datetime(2026, 12, 12, 9, tzinfo=UTC)
MARIO, POSTE = "ChIJmarioTrattoria0001", "ChIJposteItaliane0002"  # the fake's Google places
MARIO_AT = (45.465, 9.094)  # where Google's Details puts it
STALE_AT = (45.4, 9.0)  # elsewhere: coordinates pisa should no longer use
OPERATOR_KEY = "operator-key-for-the-test"  # fake


def place(
    db: psycopg.Connection, google_id: str, at: tuple[float, float] | None = None, *,
    age: timedelta = timedelta(0), source: str = "google",
) -> str:  # fmt: skip
    pid = uuid.uuid4()
    lat, lon = at if at is not None else (None, None)
    db.execute(
        "INSERT INTO places (id, google_place_id, lat, lon, coords_source, coords_at, created_at, "
        "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (pid, google_id, lat, lon, source if at else None, NOW - age if at else None, NOW, NOW),
    )
    return str(pid)


def in_env(db: psycopg.Connection, secrets_key: str, fake: FakePlaces, body: Any, **kw: Any) -> Any:
    async def action(env: PlaceEnv) -> Any:
        env.providers._google_server_key = OPERATOR_KEY  # pyright: ignore[reportPrivateUsage]
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
            facts = space_facts(env.places, env.providers, http)
            return await body(SpaceService(env.pool, owner=owner_at(TZ), clock=lambda: NOW, facts=facts))

    return run_places(db, secrets_key, fake, NOW, action, keys=("google",), **kw)


async def pisa_space(s: SpaceService, blocks: list[dict[str, Any]]) -> str:
    """A space pisa composed in a turn that found its places (no read of their names)."""
    sid = str((await s.create("Milano", "it-IT"))["space_id"])
    found = Grounding(places={p: "google" for b in blocks for p in rules.place_ids(b)})
    ops = [{"op": "add", "block": b} for b in blocks]
    await s.change(sid, 0, ops, actor="pisa", turn_id="t-1", grounding=found)
    return sid


def legs_of(space: dict[str, Any]) -> list[dict[str, Any]]:
    return [leg for b in space["blocks"] if b["type"] == "map" for leg in b["legs"]]


# --- 1: his provider settings and his key ---------------------------------------------------------------


def test_with_google_not_in_his_routes_a_leg_is_route_provider_off_and_no_call_is_made(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    set_settings(db, {"places": {"modes": ["transit"]}})
    db.execute(  # his routes order emptied (as stored)
        "UPDATE app_settings SET value = jsonb_set(value, '{places,routes}', '[]') WHERE key = 'settings'"
    )
    fake = FakePlaces()

    async def body(s: SpaceService) -> dict[str, Any]:
        sid = await pisa_space(s, [{"type": "map", "legs": [{"from": a, "to": b, "mode": "transit"}]}])
        return await s.read(sid)

    [leg] = legs_of(in_env(db, secrets_key, fake, body))
    assert fake.routes("google.routes") == []
    assert leg["code"] == "route_provider_off" and leg["minutes"] is None


def test_his_own_key_is_the_key_the_legs_carry(db: psycopg.Connection, secrets_key: str) -> None:
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> dict[str, Any]:
        sid = await pisa_space(s, [{"type": "map", "legs": [{"from": a, "to": b, "mode": "transit"}]}])
        return await s.read(sid)

    [leg] = legs_of(in_env(db, secrets_key, fake, body))
    assert leg["minutes"] is not None
    assert fake.last("google.routes").headers["x-goog-api-key"] == GOOGLE_KEY


# --- 6: one read, one call a place and a leg -------------------------------------------------------------


def test_one_read_makes_one_details_call_a_place_and_one_routes_call_a_leg(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()
    days = [{"start": f"2026-12-{d}T20:00", "title": "Cena", "place_id": a} for d in (12, 13)]
    leg = {"from": a, "to": b, "mode": "transit"}

    async def body(s: SpaceService) -> list[dict[str, Any]]:
        sid = await pisa_space(s, [{"type": "schedule", "items": days},
                                    {"type": "map", "legs": [leg, leg]}])  # fmt: skip
        return [await s.read(sid), await s.read(sid)]

    first, _ = in_env(db, secrets_key, fake, body)
    assert len(fake.routes("google.details")) == 2  # once a read: nothing is kept across reads
    assert len(fake.routes("google.routes")) == 2
    assert [i["hours"] for i in first["blocks"][0]["items"]] != ["unknown", "unknown"]
    one, two = legs_of(first)
    assert one["minutes"] == two["minutes"] is not None


# --- 7: coordinates -------------------------------------------------------------------------------------


def test_coordinates_31_days_old_are_not_used_the_place_is_read_first(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO, STALE_AT, age=timedelta(days=31)), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> dict[str, Any]:
        sid = await pisa_space(s, [{"type": "map", "legs": [{"from": a, "to": b, "mode": "transit"}]}])
        return await s.read(sid)

    [leg] = legs_of(in_env(db, secrets_key, fake, body))
    assert leg["minutes"] is not None
    sent = json.loads(fake.last("google.routes").content)["origin"]["location"]["latLng"]
    assert (sent["latitude"], sent["longitude"]) == MARIO_AT  # Details' fresh ones, not the stale ones
    assert len(fake.routes("google.details")) == 1


def test_a_pinned_place_with_no_coordinates_is_read_first_and_its_leg_filled(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO), place(db, POSTE, (45.467, 9.09), source="osm")
    fake = FakePlaces()

    async def body(s: SpaceService) -> dict[str, Any]:
        block = {"type": "map", "pins": [{"place_id": a, "n": 1}, {"place_id": b, "n": 2}],
                 "legs": [{"from": a, "to": b, "mode": "transit"}]}  # fmt: skip
        sid = await pisa_space(s, [block])
        return await s.read(sid)

    [leg] = legs_of(in_env(db, secrets_key, fake, body))
    assert len(fake.routes("google.details")) == 2  # each read once: one had none, one OpenStreetMap's
    assert leg["minutes"] is not None and "code" not in leg


def test_only_a_leg_s_ends_are_read_never_a_pin_with_no_leg(db: psycopg.Connection, secrets_key: str) -> None:
    a, b = place(db, MARIO), place(db, POSTE, (45.467, 9.09))
    lone = place(db, "ChIJsoloUnPin0003")  # pinned, no coordinates, on no leg
    fake = FakePlaces()

    async def body(s: SpaceService) -> dict[str, Any]:
        block = {"type": "map", "pins": [{"place_id": p, "n": n} for n, p in enumerate((a, b, lone), 1)],
                 "legs": [{"from": a, "to": b, "mode": "transit"}]}  # fmt: skip
        sid = await pisa_space(s, [block])
        return await s.read(sid)

    [leg] = legs_of(in_env(db, secrets_key, fake, body))
    assert len(fake.routes("google.details")) == 1  # the leg's end with none: never the lone pin
    assert leg["minutes"] is not None


# --- 2 and 10: his changes ------------------------------------------------------------------------------


def test_his_update_echoing_a_filled_block_passes_and_stores_marks_not_names(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()
    g = Grounding(places={a: "google", b: "google"}, names={a: "Trattoria da Mario"})

    async def body(s: SpaceService) -> dict[str, Any]:
        sid = str((await s.create("Milano", "it-IT"))["space_id"])
        blocks = [
            {"type": "text", "text": "Cena da Trattoria da Mario"},
            {"type": "schedule", "items": [{"start": "2026-12-12T20:00", "title": "Trattoria da Mario",
                                            "place_id": a}]},
            {"type": "map", "legs": [{"from": a, "to": b, "mode": "transit"}]},
        ]  # fmt: skip
        await s.change(sid, 0, [{"op": "add", "block": x} for x in blocks], actor="pisa", turn_id="t-1",
                       grounding=g)  # fmt: skip
        shown = await s.read(sid)
        assert shown["blocks"][0]["text"] == "Cena da Trattoria da Mario"  # named again on GET
        ops = [{"op": "update", "block_id": x["block_id"],
                "fields": {k: v for k, v in x.items() if k not in ("block_id", "type")}}
               for x in shown["blocks"]]  # fmt: skip
        await s.change(sid, 1, ops, actor="owner")
        return await s.read(sid, filled=False)

    stored = json.dumps(in_env(db, secrets_key, fake, body)["blocks"], ensure_ascii=False)
    assert "Mario" not in stored and f"place:{a}" in stored
    assert '"code"' not in stored and '"minutes"' not in stored


GOOGLE_DOWN = (503, {"error": {"code": 503, "message": "Backend Error"}})


async def marked_space(s: SpaceService, a: str, b: str) -> tuple[str, list[dict[str, Any]]]:
    """A space pisa wrote: a checklist, then a schedule per place whose item's title holds its mark."""
    sid = str((await s.create("Milano", "it-IT"))["space_id"])
    g = Grounding(places={a: "google", b: "google"}, names={a: "Trattoria da Mario", b: "Poste Italiane"})
    blocks: list[dict[str, Any]] = [
        {"type": "checklist", "items": [{"item_id": "c1", "text": "Prenota"}]},
        *({"type": "schedule", "items": [{"item_id": f"i{n}", "start": "2026-12-12T20:00", "title": name,
                                          "place_id": p}]}
          for n, (p, name) in enumerate(((a, "Trattoria da Mario"), (b, "Poste Italiane")), 1)),
    ]  # fmt: skip
    await s.change(sid, 0, [{"op": "add", "block": x} for x in blocks], actor="pisa", turn_id="t-1",
                   grounding=g)  # fmt: skip
    return sid, (await s.read(sid, filled=False))["blocks"]


def echoed(block: dict[str, Any], title: str) -> dict[str, Any]:
    """His update of a schedule block's item, as an app sends it: the item with the title he sees."""
    item = {k: v for k, v in block["items"][0].items() if k != "hours"}
    return {"op": "update", "block_id": block["block_id"], "fields": {"items": [{**item, "title": title}]}}


def test_a_tick_and_a_move_with_google_unreachable_pass_with_no_call(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> int:
        sid, (check, one, two) = await marked_space(s, a, b)
        fake.fail["google.details"] = GOOGLE_DOWN
        fake.always.add("google.details")
        tick = {"op": "tick", "block_id": check["block_id"], "item_id": "c1", "done": True}
        await s.change(sid, 1, [tick, {"op": "move", "block_id": two["block_id"], "after": "start"}],
                       actor="owner")  # fmt: skip
        pins = {"type": "map", "pins": [{"place_id": a, "n": 1}]}  # an op with no words of his
        await s.change(sid, 2, [{"op": "add", "block": pins}, {"op": "remove", "block_id": one["block_id"]}],
                       actor="owner")  # fmt: skip
        return int((await s.stored(sid))[0]["revision"])

    assert in_env(db, secrets_key, fake, body) == 3
    assert fake.routes("google.details") == []


def test_an_update_touching_one_block_reads_only_that_block_s_places(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> str:
        sid, (_, one, _) = await marked_space(s, a, b)
        fake.requests.clear()
        await s.change(sid, 1, [echoed(one, "Cena da Trattoria da Mario")], actor="owner")
        return json.dumps((await s.read(sid, filled=False))["blocks"], ensure_ascii=False)

    stored = in_env(db, secrets_key, fake, body)
    asked = [req.url.path for r, req in fake.requests if r == "google.details"]
    assert len(asked) == 1 and asked[0].endswith(MARIO)  # never the other block's place
    assert "Mario" not in stored and f"Cena da ⟦place:{a}⟧" in stored


def test_an_update_bringing_a_new_place_reads_its_name_too(db: psycopg.Connection, secrets_key: str) -> None:
    """His update that moves an item to a place the block didn't have: that place's name, which the app showed
    him, is kept as its mark too."""
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> str:
        sid, (_, one, _) = await marked_space(s, a, b)
        moved = echoed(one, "Pacco alle Poste Italiane")
        moved["fields"]["items"][0]["place_id"] = b
        await s.change(sid, 1, [moved], actor="owner")
        return json.dumps((await s.read(sid, filled=False))["blocks"], ensure_ascii=False)

    stored = in_env(db, secrets_key, fake, body)
    assert "Poste Italiane" not in stored and f"Pacco alle ⟦place:{b}⟧" in stored


def test_a_prefilled_google_name_he_confirms_is_not_his_label_and_one_he_typed_is(
    db: psycopg.Connection, secrets_key: str
) -> None:
    """The app pre-fills a label with the place's name: confirmed as is, it is Google's, not his (kept as
    its mark, and the PDF says the fixed word); a label he typed or changed is his."""
    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> tuple[str, dict[str, Any]]:
        sid = str((await s.create("Milano", "it-IT"))["space_id"])
        items = [{"start": "2026-12-12T20:00", "title": "Cena", "place_id": a, "label": "Trattoria da Mario",
                  "label_by_owner": True},
                 {"start": "2026-12-12T22:00", "title": "Pacco", "place_id": b, "label": "le poste di sotto",
                  "label_by_owner": True}]  # fmt: skip
        await s.change(sid, 0, [{"op": "add", "block": {"type": "schedule", "items": items}}], actor="owner")
        stored = json.dumps((await s.read(sid, filled=False))["blocks"], ensure_ascii=False)
        return stored, await s.pdf_manifest(sid)

    stored, pdf = in_env(db, secrets_key, fake, body)
    assert "Mario" not in stored and f"⟦place:{a}⟧" in stored and "le poste di sotto" in stored
    first, second = pdf["blocks"][0]["items"]
    assert "label" not in first and "query=place&" in first["link"]
    assert second["label"] == "le poste di sotto"


def test_text_plus_an_unreadable_name_is_refused_never_stored_as_it_may_be(
    db: psycopg.Connection, secrets_key: str
) -> None:
    from pisa.domain.errors import PisaError

    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> tuple[str, str]:
        sid, (_, one, _) = await marked_space(s, a, b)
        fake.fail["google.details"] = GOOGLE_DOWN
        fake.always.add("google.details")
        try:
            await s.change(sid, 1, [echoed(one, "Trattoria da Mario, alle 20")], actor="owner")
        except PisaError as err:
            return err.code, json.dumps(await s.read(sid, filled=False), ensure_ascii=False, default=str)
        return "", ""

    code, stored = in_env(db, secrets_key, fake, body)
    assert code == "try_again"
    assert "Trattoria da Mario" not in stored


def test_with_details_off_an_op_with_no_words_passes_one_with_words_on_a_marked_block_is_refused(
    db: psycopg.Connection, secrets_key: str
) -> None:
    from pisa.domain.errors import PisaError

    a, b = place(db, MARIO, MARIO_AT), place(db, POSTE, (45.467, 9.09))
    fake = FakePlaces()

    async def body(s: SpaceService) -> tuple[str, int]:
        sid, (check, one, _) = await marked_space(s, a, b)
        set_settings(db, {"places": {"details": []}})
        tick = {"op": "tick", "block_id": check["block_id"], "item_id": "c1", "done": True}
        await s.change(sid, 1, [tick], actor="owner")
        await s.change(sid, 2, [{"op": "add", "block": {"type": "text", "text": "mia nota"}}], actor="owner")
        try:
            await s.change(sid, 3, [echoed(one, "Trattoria da Mario, alle 20")], actor="owner")
        except PisaError as err:
            return err.code, int((await s.stored(sid))[0]["revision"])
        return "", 0

    code, revision = in_env(db, secrets_key, fake, body)
    assert (code, revision) == ("place_provider_not_configured", 3)
    assert fake.routes("google.details") == []


def test_an_echoed_leg_code_and_event_are_dropped_by_check_block() -> None:
    pid = str(uuid.uuid4())
    leg = {"from": pid, "to": pid, "mode": "walk", "minutes": None, "distance_m": None, "polyline": None,
           "code": "route_not_found"}  # fmt: skip
    kept = rules.check_block({"type": "map", "legs": [leg]})["legs"]
    assert kept == [{"from": pid, "to": pid, "mode": "walk"}]
    events = {"type": "events", "items": [{"tm_event_id": "G5v0Z9", "event": {"name": "Concerto"}}]}
    assert rules.check_block(events)["items"] == [{"tm_event_id": "G5v0Z9"}]


# --- 3: titles ------------------------------------------------------------------------------------------


def test_a_title_pisa_sets_keeps_a_google_name_as_its_mark_and_his_stays(
    db: psycopg.Connection, secrets_key: str
) -> None:
    a = place(db, MARIO, MARIO_AT)
    fake = FakePlaces()
    g = Grounding(places={a: "google"}, names={a: "Trattoria da Mario"}, words="una cena a Milano")
    said = "chiamalo Trattoria da Mario"
    his = Grounding(places={a: "google"}, names={a: "Trattoria da Mario"}, words=said)

    async def body(s: SpaceService) -> tuple[Any, ...]:
        made = await s.create("Cena da Trattoria da Mario", "it-IT", grounding=g)
        sid = str(made["space_id"])
        item = {"start": "2026-12-12T20:00", "title": "Cena", "place_id": a}
        await s.change(sid, 0, [{"op": "add", "block": {"type": "schedule", "items": [item]}}], actor="owner")
        stored, _ = await s.stored(sid)
        mine = await s.create("Trattoria da Mario", "it-IT", grounding=his)
        listed = {x["space_id"]: x["title"] for x in await s.listed()}
        return stored["title"], listed, await s.read(sid), await s.pdf_manifest(sid), mine, await s.export()

    stored, listed, shown, pdf, mine, export = in_env(db, secrets_key, fake, body)
    assert stored == f"Cena da ⟦place:{a}⟧"
    assert listed[shown["space_id"]] == "Cena da Trattoria da Mario" == shown["title"]  # named again
    assert pdf["title"] == "Cena da Posto su Google Maps"  # the fixed word, never the name
    assert mine["title"] == "Trattoria da Mario"  # he said it: as written
    titles = [x["title"] for x in export["spaces"]]
    assert "Cena da Posto su Google Maps" in titles and not any("⟦" in t for t in titles)
    words = rules.ask_words(stored, "Cena", "it-IT", {})
    assert words == "Sullo spazio «Cena da Posto su Google Maps»: Cena"
    labelled = rules.ask_words(stored, "Cena", "it-IT", {a: "da Mario"})
    assert labelled == "Sullo spazio «Cena da da Mario»: Cena"


# --- 15b: the calendar's write-back is no undo of his ------------------------------------------------


def test_the_calendar_write_back_is_not_his_undo(db: psycopg.Connection, secrets_key: str) -> None:
    fake = FakePlaces()

    async def body(s: SpaceService) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        sid = str((await s.create("Milano", "it-IT"))["space_id"])
        items = [{"item_id": "i1", "start": "2026-12-12T20:00", "title": "Cena"}]
        await s.change(sid, 0, [{"op": "add", "block": {"type": "schedule", "items": items}}], actor="pisa",
                       turn_id="t-1")  # fmt: skip
        await s.change(sid, 1, [{"op": "add", "block": {"type": "text", "text": "mia nota"}}], actor="owner")
        await s.event_reported(sid, "i1", "created", "ev-123")
        await s.undo(sid)
        return await s.read(sid, filled=False), await s.history(sid)

    space, history = in_env(db, secrets_key, fake, body)
    assert [b["type"] for b in space["blocks"]] == ["schedule"]  # his note taken back
    assert space["blocks"][0]["items"][0]["event_id"] == "ev-123"  # pisa's write-back stays
    written = [h for h in history if h["revision"] == 3]
    assert [(h["actor"], h["turn_id"], h["undone"]) for h in written] == [("pisa", None, False)]
