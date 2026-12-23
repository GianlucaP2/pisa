"""Contract 2.14 (additive): a findings surface names its rows about a place (`pisa.places`), and the
directions card of a Google place (the client can't take its `pisa.directions` frame) names the place by
pisa's id, as other place cards do. A client below 2.14 gets what it got in 2.13."""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from pisa_conformance.validate import surface_errors
from pydantic import BaseModel

from pisa.api.live import HelloFrame, negotiate, welcome_body
from pisa.domain import protocol_versions as versions
from pisa.domain.sheet import SheetData
from pisa.services import a2ui
from pisa.services.session import Negotiated
from pisa.services.session_messages import Card, Present
from tests.test_live_v2_frames import hello, session

REPO = Path(__file__).resolve().parents[2]
OPENAPI = json.loads((REPO / "protocol" / "openapi.json").read_text(encoding="utf-8"))
SCHEMA = json.loads((REPO / "protocol" / "v2" / "schema" / "pisa-contract-2.schema.json").read_text("utf-8"))


# -- the version ---------------------------------------------------------------------------------------------
def test_the_server_speaks_2_14() -> None:
    assert versions.CONTRACTS.index("2.14") == versions.CONTRACTS.index("2.13") + 1
    assert versions.negotiated_at_least("2.14", "2.14") and not versions.negotiated_at_least("2.13", "2.14")
    assert SCHEMA["x-pisa-contract"] in ("2.14", "2.15", "2.16")  # 2.15, 2.16 leave this schema


def test_the_hello_negotiates_2_14_and_a_2_13_app_is_served_2_13() -> None:
    for listed, served in ((["2.13", "2.14"], "2.14"), (["2.14"], "2.14"), (["2.12", "2.13"], "2.13")):
        minor = negotiate(HelloFrame.model_validate(hello(contract={"versions": listed})))
        assert isinstance(minor, Negotiated) and minor.contract == served, listed
        welcome: dict[str, Any] = {"control": "welcome", "seq": 0, **welcome_body(minor, "sess-14", False)}
        assert welcome["contract"] == served


def test_discovery_lists_and_describes_2_14(client: Any) -> None:
    listed = client.get("/v1/server").json()["contract"]["versions"]
    assert listed[listed.index("2.14") - 1 :][:2] == ["2.13", "2.14"]
    said = OPENAPI["components"]["schemas"]["DiscoveryContract"]["properties"]["versions"]["description"]
    assert "2.14: a findings surface names its rows about a place; a Google place's directions card" in said


# -- the directions card names the place ---------------------------------------------------------------------
PLACE = "00000000-0000-4000-8000-000000000141"
LINK = (
    "https://www.google.com/maps/dir/?api=1&destination=Bar%20Esempio"
    "&destination_place_id=ChIJbarEsempio0001&travelmode=walking"
)


def _directions_card(place_id: str | None) -> dict[str, Any]:
    card = Card(
        card_id="00000000-0000-4000-8000-000000000142",
        title="Bar Esempio",
        lines=["Bar Esempio · Google Maps"],
        kind="sources",
        sources=[{"title": "Google Maps", "url": LINK, "host": "www.google.com"}],  # type: ignore[list-item]
        place_id=place_id,  # type: ignore[arg-type]
    )
    return card.model_dump(mode="json", exclude_none=True)


def test_the_directions_surface_refers_to_the_place_by_its_id() -> None:
    """At 2.14 the card's surface keeps the Google Maps link and adds a `Ref` to the place (the app draws
    it from REST, as a place card); without the id (below 2.14) the surface is as in 2.13."""
    named, _ = a2ui.card_to_surface(_directions_card(PLACE), "card:dir")
    plain, _ = a2ui.card_to_surface(_directions_card(None), "card:dir")
    refs = [c for c in named["createSurface"]["components"] if c["component"] == "Ref"]
    assert [(r["ref"], r["detail"]) for r in refs] == [(f"place:{PLACE}", "card")]
    assert LINK in json.dumps(named)
    assert not [c for c in plain["createSurface"]["components"] if c["component"] == "Ref"]
    for made in (named, plain):
        assert surface_errors({"a2ui_operations": [made], "pisa": a2ui.surface_pisa("Bar Esempio")}) == []


# -- the findings surface names its places -------------------------------------------------------------------
FOUND = "00000000-0000-4000-8000-0000000001A3"  # upper case: the surface says it lowercased


def _findings_present() -> dict[str, Any]:
    """A sheet whose findings are one place (a Google one) and one event with no place."""
    rows = [
        {"id": "r1", "kind": "place", "name": "Caffè Esempio", "place_id": FOUND, "provider": "google"},
        {"id": "r2", "kind": "event", "name": "Concerto", "at": "2026-11-21T21:00", "venue": "Sala"},
    ]
    data = SheetData.model_validate({"title": "Trovati", "blocks": [{"type": "findings", "rows": rows}],
                                     "lang": "it-IT"})  # fmt: skip
    present = Present.model_validate({
        "present_id": str(uuid.uuid4()), "reply_to": None, "purpose": "the answer", "focus": "take",
        "lang": "it-IT",
        "object": {"object_id": f"sheet:{uuid.uuid4()}", "kind": "sheet", "revision": 1,
                   "data": data.model_dump(mode="json", by_alias=True)},
    })  # fmt: skip
    return present.model_dump(mode="json", by_alias=True)


@pytest.mark.parametrize("contract", [None, "2.13", "2.14"])
def test_a_findings_surface_names_its_place_rows_from_2_14(contract: str | None) -> None:
    """At 2.14 the surface's `pisa.places` maps the component of each row about a place to its pisa id and
    map provider (ids only: no Google text, no coordinates); a row with no place has no entry. Below 2.14 the
    surface has no `places`."""
    body = _findings_present()
    content = a2ui.present_content(body, a2ui.surface_id_for(body["object"]["object_id"]), contract)
    assert content is not None and surface_errors(content) == []
    if contract != "2.14":
        assert "places" not in content["pisa"]
        return
    places = content["pisa"]["places"]
    assert list(places.values()) == [{"placeId": FOUND.lower(), "provider": "google"}]
    (component,) = places
    components = {c["id"]: c for c in content["a2ui_operations"][0]["createSurface"]["components"]}
    assert components[component]["component"] == "Card"  # the place row's own card, by its headline
    headline = components[components[components[component]["child"]]["children"][0]]
    assert headline["text"] == "Caffè Esempio"


def test_a_findings_surface_with_no_place_has_no_places() -> None:
    body = _findings_present()
    rows = body["object"]["data"]["blocks"][0]["rows"]
    body["object"]["data"]["blocks"][0]["rows"] = rows[1:]
    content = a2ui.present_content(body, a2ui.surface_id_for(body["object"]["object_id"]), "2.14")
    assert content is not None and "places" not in content["pisa"]


def test_an_event_row_with_a_place_id_is_not_a_place_row() -> None:
    """Only rows about a place are named: an event row that carries a place id (its venue) gets no entry."""
    body = _findings_present()
    rows = body["object"]["data"]["blocks"][0]["rows"]
    event = next(r for r in rows if r["kind"] == "event")
    body["object"]["data"]["blocks"][0]["rows"] = [{**event, "place_id": PLACE, "provider": "google"}]
    content = a2ui.present_content(body, a2ui.surface_id_for(body["object"]["object_id"]), "2.14")
    assert content is not None and "places" not in content["pisa"]


@pytest.mark.parametrize("place_id", [PLACE, None])
def test_the_session_s_sources_card_carries_the_place_id_it_is_given(place_id: str | None) -> None:
    """The live session's sources card (what start_navigation's card goes out as) keeps the place's id when
    the tool gave one (2.14), and has none when it gave none (below 2.14, or a plain sources card)."""
    sent: list[BaseModel] = []

    async def capture(message: BaseModel) -> bool:
        sent.append(message)
        return True

    senders = session().turn_senders(None, send=capture)
    card: dict[str, Any] = {
        "title": "Bar Esempio",
        "lines": ["Bar Esempio · Google Maps"],
        "sources": [{"title": "Google Maps", "url": LINK, "host": "www.google.com"}],
    }
    if place_id is not None:
        card["place_id"] = place_id
    assert asyncio.run(senders["sources_card"](card)) is True
    (shown,) = sent
    assert isinstance(shown, Card) and shown.kind == "sources"
    body = shown.model_dump(mode="json")
    assert body.get("place_id") == place_id and ("place_id" in body) is (place_id is not None)
