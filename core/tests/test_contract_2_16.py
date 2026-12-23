"""Contract 2.16: the server speaks it, and discovery says what it adds."""

import json
from pathlib import Path
from typing import Any

from pisa.api.live import HelloFrame, negotiate, welcome_body
from pisa.api.server import features
from pisa.domain import protocol_versions as versions
from pisa.services.session import Negotiated
from tests.test_live_v2_frames import hello

REPO = Path(__file__).resolve().parents[2]
OPENAPI = json.loads((REPO / "protocol" / "openapi.json").read_text(encoding="utf-8"))
SCHEMA = json.loads((REPO / "protocol" / "v2" / "schema" / "pisa-contract-2.schema.json").read_text("utf-8"))


# -- the version ---------------------------------------------------------------------------------------------
def test_the_server_speaks_2_16_last() -> None:
    assert versions.CONTRACT == "2.16" and versions.CONTRACTS[-2:] == ("2.15", "2.16")
    assert versions.negotiated_at_least("2.16", "2.16") and not versions.negotiated_at_least("2.15", "2.16")
    assert SCHEMA["x-pisa-contract"] == "2.16"


def test_the_hello_negotiates_2_16_and_a_2_15_app_is_served_2_15() -> None:
    for listed, served in ((["2.15", "2.16"], "2.16"), (["2.16"], "2.16"), (["2.14", "2.15"], "2.15")):
        minor = negotiate(HelloFrame.model_validate(hello(contract={"versions": listed})))
        assert isinstance(minor, Negotiated) and minor.contract == served, listed
        welcome: dict[str, Any] = {"control": "welcome", "seq": 0, **welcome_body(minor, "sess-16", False)}
        assert welcome["contract"] == served


def test_discovery_lists_and_describes_2_16_and_adds_no_feature(client: Any) -> None:
    doc = client.get("/v1/server").json()
    assert doc["contract"]["versions"][-2:] == ["2.15", "2.16"]
    said = OPENAPI["components"]["schemas"]["DiscoveryContract"]["properties"]["versions"]["description"]
    assert "2.16: a drawing is read again by its id" in said
    runtime = client.app.state.runtime
    ids = [f["id"] for f in doc["features"]]
    assert ids == [f["id"] for f in features(runtime.enabled, cards=runtime.cards)]
    assert [i for i in ids if "drawing" in i] == ["drawings"]
