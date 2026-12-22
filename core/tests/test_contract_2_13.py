"""Contract 2.13 (additive): the places card names pisa's pick (`pick`, on at most one place), and a turn that
shows places and the findings about them sends one surface, the card, which links the findings
(`findings {object_id}`). A client below 2.13 gets neither field, and today's two surfaces."""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from psycopg.types.json import Jsonb
from pydantic import ValidationError

import tests.research_world as research_world
from pisa.api.live import HelloFrame, negotiate, welcome_body
from pisa.brain.research_tools import NOT_ON_THE_CARD, ShownPlace, _show  # pyright: ignore[reportPrivateUsage]
from pisa.brain.research_turn import ResearchTurn
from pisa.domain import protocol_versions as versions
from pisa.domain.places import PICK_FROM
from pisa.services import a2ui
from pisa.services.agui import LiveSession
from pisa.services.session import Negotiated
from pisa.services.session_messages import Card, PlacesData
from tests.conftest import pair_v2
from tests.live_app import message_of
from tests.research_world import ids
from tests.test_conversation_history import NOW as HISTORY_AT
from tests.test_conversation_history import conversation
from tests.test_google_frames_contract import Phone
from tests.test_live_v2_frames import checked, hello, session
from tests.test_research_depth import BREAKFAST, GUIDE, LONG_REPLY, ROUND_1, _id_of, _ids, talk  # pyright: ignore[reportPrivateUsage]
from tests.test_research_depth import Phone as DepthPhone
from tests.test_research_eval import Returns, research

REPO = Path(__file__).resolve().parents[2]
OPENAPI = json.loads((REPO / "protocol" / "openapi.json").read_text(encoding="utf-8"))


# -- the version ---------------------------------------------------------------------------------------------
def test_the_server_speaks_2_13() -> None:
    assert versions.CONTRACTS.index("2.13") == versions.CONTRACTS.index("2.12") + 1
    assert versions.negotiated_at_least("2.13", "2.13") and not versions.negotiated_at_least("2.12", "2.13")


def test_the_hello_negotiates_2_13_and_a_2_12_app_is_served_2_12() -> None:
    for listed, served in ((["2.12", "2.13"], "2.13"), (["2.13"], "2.13"), (["2.11", "2.12"], "2.12")):
        minor = negotiate(HelloFrame.model_validate(hello(contract={"versions": listed})))
        assert isinstance(minor, Negotiated) and minor.contract == served, listed
        welcome: dict[str, Any] = {"control": "welcome", "seq": 0, **welcome_body(minor, "sess-13", False)}
        assert welcome["contract"] == served


def test_discovery_lists_and_describes_2_13(client: Any) -> None:
    listed = client.get("/v1/server").json()["contract"]["versions"]
    assert listed[listed.index("2.13") - 1 :][:2] == ["2.12", "2.13"]
    said = OPENAPI["components"]["schemas"]["DiscoveryContract"]["properties"]["versions"]["description"]
    assert "2.13: a places card's pick" in said


# -- (b) the card's pick -------------------------------------------------------------------------------------
def _card(contract: str | None, pick: str = "", n: int = 2) -> tuple[list[dict[str, Any]], str]:
    """`_show` of `n` places, the model's `pick`, for a client at `contract`: (the cards shown, the tool's
    text)."""
    cards: list[dict[str, Any]] = []

    async def show(card: dict[str, Any], focus: str, purpose: str) -> str:
        cards.append(card)
        return "shown"

    research = ResearchTurn(lang="it-IT", prompt_chars=0, show=show)
    research.picks = contract is not None and versions.negotiated_at_least(contract, PICK_FROM)
    research.places = {P1: {"name": "Bar Uno"}, P2: {"name": "Bar Due"}, P3: {"name": "Bar Tre"}}
    chosen = [ShownPlace(place_id=p, why="Terrazza tranquilla") for p in (P1, P2, P3)[:n]]
    said = asyncio.run(_show(research, "Bar", "un bar", chosen, pick=pick))
    return cards, said


P1, P2, P3 = (f"00000000-0000-4000-8000-00000000013{i}" for i in (1, 2, 3))


def test_the_card_marks_the_one_place_pisa_picks_for_a_2_13_client() -> None:
    [card], _ = _card("2.13", pick=P2)
    assert [p.get("pick") for p in card["places"]] == [None, True]
    PlacesData.model_validate({k: card[k] for k in ("title", "request", "places")})


def test_no_pick_named_marks_none_and_a_pick_off_the_card_is_said_and_dropped() -> None:
    [card], _ = _card("2.13")
    assert all("pick" not in p for p in card["places"])
    [card], said = _card("2.13", pick=P3, n=2)
    assert all("pick" not in p for p in card["places"]) and NOT_ON_THE_CARD.format(pick=P3) in said


def test_a_client_below_2_13_never_gets_the_pick() -> None:
    for contract in ("2.12", None):
        [card], _ = _card(contract, pick=P1)
        assert all("pick" not in p for p in card["places"]), contract


def test_code_holds_a_card_to_one_pick() -> None:
    place = {"place_id": P1, "name": "Bar Uno", "why": "Vicino", "checks": [], "distance_m": None,
             "travel_min": None, "open_now": None, "rating": None, "sources": []}  # fmt: skip
    two = [place | {"pick": True}, place | {"place_id": P2, "pick": True}]
    with pytest.raises(ValidationError):
        PlacesData.model_validate({"title": "Bar", "request": "un bar", "places": two})
    with pytest.raises(ValidationError):
        Card.model_validate({"card_id": str(uuid.uuid4()), "title": "Bar", "lines": [], "kind": "places",
                             "request": "un bar", "places": two})  # fmt: skip
    one = [place | {"pick": True}, place | {"place_id": P2}]
    assert PlacesData.model_validate({"title": "Bar", "request": "un bar", "places": one})


def _osterie(r: Returns) -> dict[str, Any]:
    found = ids([text for name, text in r if name == "map_search"][-1])[:2]
    return {"title": "Osterie sul Naviglio", "request": "due osterie sul naviglio", "pick": found[-1],
            "places": [{"place_id": p, "why": "Cucina lombarda, vicina."} for p in found]}  # fmt: skip


@pytest.mark.parametrize("contract", ["2.13", "2.12"])
def test_show_places_takes_the_pick_as_its_own_argument(db, secrets_key, contract) -> None:  # type: ignore[no-untyped-def]
    phone = Phone(contract, kinds=frozenset({"places", "note", "sheet", "compare"}))
    steps = [("map_search", {"query": "osteria naviglio", "provider": "google"}), ("show_places", _osterie)]
    research(db, secrets_key, "Due osterie sul Naviglio?", steps, screen=phone)
    [sent] = [m["object"]["data"] for m in phone.presents if m["object"]["kind"] == "places"]
    picks = [p.get("pick") for p in sent["places"]]
    marked = [None] * (len(picks) - 1) + [True if contract == "2.13" else None]
    assert picks == marked and "findings" not in sent


# -- the fixtures: the device schema and the server's own models agree ---------------------------------------
V1 = json.loads((REPO / "protocol" / "schema" / "pisa-device-protocol.v1.json").read_text())
FIXTURES = REPO / "protocol" / "fixtures"
REFUSED = ("present_places_two_picks", "present_places_findings_not_a_sheet", "present_places_pick_not_bool")


def _v1_errors(raw: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(V1, format_checker=Draft202012Validator.FORMAT_CHECKER)
    return [e.message for e in validator.iter_errors(raw)]


def test_the_2_13_card_fixture_is_valid_and_a_2_12_card_has_neither_field() -> None:
    raw = json.loads((FIXTURES / "valid" / "present_places_pick_findings.json").read_text())
    assert _v1_errors(raw) == []
    data = message_of(raw).object_.data  # pyright: ignore[reportAttributeAccessIssue]
    assert [p.pick for p in data.places] == [True, None] and data.findings.object_id.startswith("sheet:")
    old = json.loads((FIXTURES / "valid" / "present_places.json").read_text())
    assert _v1_errors(old) == [] and "findings" not in old["object"]["data"]
    assert all("pick" not in p for p in old["object"]["data"]["places"])


@pytest.mark.parametrize("name", REFUSED)
def test_a_card_with_two_picks_or_a_link_to_no_sheet_is_refused(name: str) -> None:
    raw = json.loads((FIXTURES / "invalid" / f"{name}.json").read_text())
    assert _v1_errors(raw) != []
    with pytest.raises(ValueError):
        message_of(raw)


# -- (a) one surface: the card, which opens the findings -----------------------------------------------------
@pytest.fixture
def breakfast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_world, "PLACES", BREAKFAST + research_world.PLACES)


def _pick_turn(db: Any, secrets_key: str) -> list[dict[str, Any]]:
    """A pick through the conversation service: the model shows two places, pisa answers with its findings.
    The phone's `present` messages, in order."""

    def card(returns: list[tuple[str, str]]) -> dict[str, Any]:
        return {"title": "Colazione", "request": "colazione", "places": [
            {"place_id": _id_of(returns, "Forno Antico"), "why": "La guida lo premia."},
            {"place_id": _id_of(returns, "Bar Centro Express"), "why": "In piazza."}]}  # fmt: skip

    rounds = [ROUND_1, [("read_page", {"url": GUIDE})],
              [("walk_times", lambda r: {"places": _ids(r)})], [("show_places", card)]]  # fmt: skip
    talked = talk(db, secrets_key, [("Dove posso fare colazione qui vicino?", rounds, LONG_REPLY)])
    return [m for m in talked.phone.sent if m["object"]["kind"] in ("places", "sheet")]


def test_a_2_13_turn_sends_one_surface_the_card_linking_the_findings(db, secrets_key, breakfast) -> None:  # type: ignore[no-untyped-def]
    sheet, places = _pick_turn(db, secrets_key)
    assert sheet["object"]["kind"] == "sheet" and sheet["focus"] == "quiet"  # kept, not a surface in front
    assert places["object"]["kind"] == "places" and places["focus"] == "take"
    data = places["object"]["data"]
    assert data["findings"] == {"object_id": sheet["object"]["object_id"]}
    assert [p.get("pick") for p in data["places"]].count(True) == 1


def test_a_2_12_turn_keeps_today_s_two_surfaces(db, secrets_key, breakfast, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(DepthPhone, "contract", "2.12")
    places, sheet = _pick_turn(db, secrets_key)
    assert places["object"]["kind"] == "places" and places["focus"] == "offer"
    assert sheet["object"]["kind"] == "sheet" and sheet["focus"] == "take"
    assert "findings" not in places["object"]["data"]
    assert all("pick" not in p for p in places["object"]["data"]["places"])


# -- contract 2's surface: the same two on its `pisa` block --------------------------------------------------
def test_the_2_13_card_s_surface_names_its_pick_and_the_findings_surface() -> None:
    s = session()
    raw = json.loads((FIXTURES / "valid" / "present_places_pick_findings.json").read_text())
    assert s._write_message(message_of(raw))  # pyright: ignore[reportPrivateUsage]
    [snapshot] = [f["event"] for f in checked(s.live.kept(), 1) if f["event"]["type"] == "ACTIVITY_SNAPSHOT"]
    pisa = snapshot["content"]["pisa"]
    places = raw["object"]["data"]["places"]
    assert pisa["pick"] == places[0]["place_id"]
    assert pisa["findings"] == {
        "surfaceId": a2ui.surface_id_for(raw["object"]["data"]["findings"]["object_id"])
    }


def test_a_2_12_card_s_surface_has_neither() -> None:
    s = session()
    assert s._write_message(message_of((FIXTURES / "valid" / "present_places.json").read_text()))  # pyright: ignore[reportPrivateUsage]
    [snapshot] = [f["event"] for f in checked(s.live.kept(), 1) if f["event"]["type"] == "ACTIVITY_SNAPSHOT"]
    assert "pick" not in snapshot["content"]["pisa"] and "findings" not in snapshot["content"]["pisa"]


# -- a turn's kept frames, read back: the same gate as the live send -----------------------------------------
def _kept_2_13_turn(db: Any) -> tuple[dict[str, str], str]:
    """A 2.13 turn kept as sent: its findings sheet and the card that links it and names its pick."""
    device, token = pair_v2(db, "Phone 13")
    cid = conversation(db, device, [("user", "Colazione?"), ("assistant", "Il Forno.")], HISTORY_AT)
    place = {"place_id": P1, "name": "Forno Uno", "why": "Vicino", "checks": [], "distance_m": None,
             "travel_min": None, "open_now": None, "rating": None, "sources": [], "pick": True}  # fmt: skip
    sheet_id = f"sheet:{uuid.uuid4()}"
    frames = [
        {"kind": "sheet", "object_id": sheet_id, "revision": 1, "ref": None,
         "data": {"title": "Colazione", "blocks": []}},
        {"kind": "places", "object_id": f"places:{uuid.uuid4()}", "revision": 2, "ref": None,
         "data": {"title": "Colazione", "request": "colazione", "places": [place],
                  "findings": {"object_id": sheet_id}}},
    ]  # fmt: skip
    db.execute(
        "UPDATE messages SET shown = %s WHERE conversation_id = %s AND role = 'assistant'",
        (Jsonb(frames), cid),
    )
    return {"Authorization": f"Bearer {token}"}, cid


@pytest.mark.parametrize("contract", ["2.13", "2.12", None])
def test_a_2_13_turn_read_back_carries_pick_and_findings_only_to_a_2_13_client(client, db, contract) -> None:  # type: ignore[no-untyped-def]
    auth, cid = _kept_2_13_turn(db)
    headers = auth | ({"X-Pisa-Contract": contract} if contract else {})
    turns = client.get(f"/v1/conversations/{cid}/turns", headers=headers).json()["turns"]
    [card] = [s for s in turns[1]["shown"] if s["kind"] == "places"]
    if contract == "2.13":
        assert card["data"]["places"][0]["pick"] is True and card["data"]["findings"]["object_id"]
    else:
        assert "findings" not in card["data"] and "pick" not in card["data"]["places"][0]
        assert '"pick"' not in json.dumps(turns) and '"findings"' not in json.dumps(turns)


def test_a_resume_by_a_client_below_the_session_s_contract_starts_fresh() -> None:
    live = LiveSession(str(uuid.uuid4()))
    live.contract = "2.13"
    assert live.serves("2.13") and live.serves("2.14") and not live.serves("2.12")
    assert LiveSession(str(uuid.uuid4())).serves("2.12")  # a session no contract made yet
