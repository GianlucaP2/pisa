"""What the prompt says is off comes from live config at turn time, from the same source that decides whether
the tool is registered (D-184 §4; SCAN-2 finding 5): a tool the turn has never goes with a line saying its
capability is off, and a capability the line says is off has no tool."""

from typing import Any

import pytest

from pisa.brain.conversation import UNSET_LINE, UNSET_TOOLS
from pisa.brain.tool_catalog import HEADER
from pisa.services.phone_maps import using as phone_maps_turn
from pisa.services.place_providers import JOB_PHRASE
from tests.conftest import pair, pair_v2, set_key
from tests.support.fake_secrets import google_api_key
from tests.test_live_v2_socket import connect, hello, opened, run

PHRASES = sorted(UNSET_TOOLS)


@pytest.fixture
def device(db: Any) -> tuple[str, str]:
    return pair_v2(db)


def _turn(
    client: Any, db: Any, secrets_key: str, device: tuple[str, str], fake_models: Any
) -> tuple[str, set[str]]:
    """The first model request of one typed turn: its instructions, and the tools the turn has."""
    device_id, token = device
    set_key(db, secrets_key)
    told: list[tuple[str, set[str]]] = []

    async def model(messages: Any, info: Any) -> Any:
        told.append(
            (str(getattr(messages[-1], "instructions", None) or ""), {t.name for t in info.function_tools})
        )
        yield "Va bene."

    fake_models.default = model
    with connect(client, token) as ws:
        app = opened(ws, hello(device_id))
        turn = run("Ciao")
        app.send(turn)
        app.run_ends(turn["input"]["runId"])
    assert told, "no model request"
    prompt, loaded = told[0]
    # the tools the turn has: the ones in front of the model, and the deferred ones its catalog lists
    listed = prompt.split(HEADER.strip(), 1)[1].split("\n")[1:] if HEADER.strip() in prompt else []
    return prompt, loaded | {x.split(":")[0] for x in listed if x.strip()}


def _says_off(prompt: str, phrase: str) -> bool:
    line = prompt.split("Not set up yet on this server:")
    return len(line) > 1 and phrase in line[1].split("\n")[0]


def test_the_phrases_are_the_places_jobs() -> None:
    assert set(UNSET_TOOLS) == {JOB_PHRASE[j] for j in ("search", "routes", "web")}
    assert "{unset}" in UNSET_LINE


@pytest.mark.parametrize("phrase", PHRASES)
def test_no_registered_tool_has_its_capability_said_off(  # type: ignore[no-untyped-def]
    client, db, secrets_key, device, fake_models, phrase: str
) -> None:
    """With no provider key every capability is said off and its tools are not there; with the keys in,
    no line says it and the tools are."""
    prompt, tools = _turn(client, db, secrets_key, device, fake_models)
    assert _says_off(prompt, phrase) and not (UNSET_TOOLS[phrase] & tools), phrase  # truly absent: said off
    auth = {"Authorization": f"Bearer {pair(db)[1]}"}
    for provider, body in (("google", google_api_key("-test-1234")), ("tavily", "tvly-test-1234")):
        assert (
            client.put(f"/v1/places/providers/{provider}/key", headers=auth, json={"key": body}).status_code
            == 204
        )
    prompt, tools = _turn(client, db, secrets_key, device, fake_models)
    assert not _says_off(prompt, phrase), phrase
    assert UNSET_TOOLS[phrase] <= tools, phrase
    for other, names in UNSET_TOOLS.items():  # the invariant, whatever is set: said off means no tool
        assert not (_says_off(prompt, other) and names & tools)


def test_the_phones_maps_are_a_provider_for_search_and_travel_times(client) -> None:  # type: ignore[no-untyped-def]
    """A turn on an app that granted `pisa.maps` can search and route with no key (`places.search` asks the
    phone first): the line never says those two are off then; the web has no phone."""
    providers = client.app.state.runtime.place_providers

    async def unset(phone: bool) -> list[str]:
        if not phone:
            return await providers.unset()
        with phone_maps_turn(object()):  # type: ignore[arg-type]
            return await providers.unset()

    without = client.portal.call(lambda: unset(False))
    with_phone = client.portal.call(lambda: unset(True))
    assert JOB_PHRASE["search"] in without and JOB_PHRASE["routes"] in without
    assert with_phone == [JOB_PHRASE["web"]]
