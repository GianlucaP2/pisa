"""Contract 2.15: the bulk data export is a signed act. `POST /v1/data/export {family}` is signed (op
`data_export`, target the family, class `egress`) by a key the signing policy accepts; the unsigned `GET
/v1/data/export` answers 403 `biometric_required` to every client, whatever contract it speaks, and never a
byte of the data. The server's own shell (`pisa data export`) is unchanged. Synthetic data only."""

import json
from pathlib import Path
from typing import Any

import psycopg
import pytest
from structlog.testing import capture_logs

from pisa.api.live import HelloFrame, negotiate, welcome_body
from pisa.domain import errors, signing
from pisa.domain import protocol_versions as versions
from pisa.services.session import Negotiated
from tests.conftest import pair_v2_key
from tests.phone_signing import device_headers, export
from tests.test_live_v2_frames import hello
from tests.test_signing_policy import auth, code, own, set_policy, stored_key

REPO = Path(__file__).resolve().parents[2]
OPENAPI = json.loads((REPO / "protocol" / "openapi.json").read_text(encoding="utf-8"))
SCHEMA = json.loads((REPO / "protocol" / "v2" / "schema" / "pisa-contract-2.schema.json").read_text("utf-8"))
FAMILIES = ("perception", "spaces", "recipes")


# -- the version ---------------------------------------------------------------------------------------------
def test_the_server_speaks_2_15() -> None:
    assert versions.CONTRACTS.index("2.15") == versions.CONTRACTS.index("2.14") + 1
    assert versions.negotiated_at_least("2.15", "2.15") and not versions.negotiated_at_least("2.14", "2.15")
    assert SCHEMA["x-pisa-contract"] in ("2.15", "2.16")  # 2.16 changes nothing in this schema


def test_the_hello_negotiates_2_15_and_a_2_14_app_is_served_2_14() -> None:
    for listed, served in ((["2.14", "2.15"], "2.15"), (["2.15"], "2.15"), (["2.13", "2.14"], "2.14")):
        minor = negotiate(HelloFrame.model_validate(hello(contract={"versions": listed})))
        assert isinstance(minor, Negotiated) and minor.contract == served, listed
        welcome: dict[str, Any] = {"control": "welcome", "seq": 0, **welcome_body(minor, "sess-15", False)}
        assert welcome["contract"] == served


def test_discovery_lists_and_describes_2_15(client: Any) -> None:
    listed = client.get("/v1/server").json()["contract"]["versions"]
    assert listed[listed.index("2.15") - 1 :][:2] == ["2.14", "2.15"]
    said = OPENAPI["components"]["schemas"]["DiscoveryContract"]["properties"]["versions"]["description"]
    assert "2.15: downloading all your data is a signed act" in said


# -- the signed export ---------------------------------------------------------------------------------------
@pytest.fixture
def phone(db: psycopg.Connection) -> tuple[str, str, Any, str, Any]:
    """A paired device with a Face ID key and its own device key; egress asks `presence`, as on a server
    with a Face ID key."""
    device_id, token, device_key = pair_v2_key(db)
    set_policy(db, "device", egress="presence")
    return device_id, token, stored_key(db, device_id, "k-bio", "biometric"), "k-bio", device_key


def test_data_export_is_an_egress_device_op() -> None:
    assert signing.class_of("device", "data_export") == "egress"
    assert signing.DEVICE_OP_CLASSES["data_export"] == "egress"


@pytest.mark.parametrize("family", ["spaces", "recipes"])
def test_a_signed_export_by_a_key_at_the_level_returns_the_export(
    client: Any, phone: Any, family: str
) -> None:
    device_id, token, key, key_id, _ = phone
    with capture_logs() as logs:
        done = export(client, auth(token), key, family, key_id)
    assert done.status_code == 200, done.text
    assert done.json()["family"] == family and "generated_at" in done.json()
    (line,) = [e for e in logs if e["event"] == "data_export_signed"]
    assert line == {"event": "data_export_signed", "log_level": "info", "family": family, "kind": "biometric"}
    assert device_id not in json.dumps(logs, default=str)  # codes only


def test_a_signed_perception_export_returns_the_export(client: Any, phone: Any) -> None:
    _, token, key, key_id, _ = phone
    client.app.state.runtime.enabled = frozenset({"perception"})
    done = export(client, auth(token), key, "perception", key_id)
    assert done.status_code == 200, done.text
    assert done.json()["family"] == "perception" and {"matters", "entities"} <= set(done.json())


def test_a_signature_from_a_key_below_the_level_is_refused(
    client: Any, db: psycopg.Connection, phone: Any
) -> None:
    """A second device with only its own device key, while the policy asks `presence` for egress."""
    device_id, token, device_key = pair_v2_key(db, "iPad")
    refused = export(client, auth(token), device_key, "spaces", own(device_id))
    assert refused.status_code == 403 and code(refused) == "signature_kind_required"
    assert refused.json()["error"]["required"] == "presence" and "spaces" not in refused.json()


def test_a_replayed_signature_is_refused(client: Any, phone: Any) -> None:
    _, token, key, key_id, _ = phone
    headers = device_headers(client, auth(token), key, "data_export", "spaces", key_id)
    first = client.post("/v1/data/export", json={"family": "spaces"}, headers=headers)
    assert first.status_code == 200, first.text
    again = client.post("/v1/data/export", json={"family": "spaces"}, headers=headers)
    assert again.status_code == 403 and code(again) == "biometric_required"
    assert "spaces" not in again.json()


@pytest.mark.parametrize(("signed", "asked"), [("spaces", "recipes"), ("recipes", "perception")])
def test_a_signature_over_another_family_is_refused(client: Any, phone: Any, signed: str, asked: str) -> None:
    _, token, key, key_id, _ = phone
    client.app.state.runtime.enabled = frozenset({"perception"})
    headers = device_headers(client, auth(token), key, "data_export", signed, key_id)
    refused = client.post("/v1/data/export", json={"family": asked}, headers=headers)
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert set(refused.json()) == {"error"}


def test_a_signature_for_another_op_is_refused(client: Any, phone: Any) -> None:
    _, token, key, key_id, _ = phone
    headers = device_headers(client, auth(token), key, "erase", "spaces", key_id)
    refused = client.post("/v1/data/export", json={"family": "spaces"}, headers=headers)
    assert refused.status_code == 403 and code(refused) == "biometric_required"


def test_the_signed_export_is_always_signed_even_before_any_key(client: Any, db: psycopg.Connection) -> None:
    """A fresh install (no stored key, the policy at `device`): unsigned is still refused; the device's own
    key signs it."""
    device_id, token, device_key = pair_v2_key(db)
    unsigned = client.post("/v1/data/export", json={"family": "spaces"}, headers=auth(token))
    assert unsigned.status_code == 403 and code(unsigned) == "biometric_required"
    done = export(client, auth(token), device_key, "spaces", own(device_id))
    assert done.status_code == 200 and done.json()["family"] == "spaces"


def test_the_signed_export_takes_a_closed_family(client: Any, phone: Any) -> None:
    _, token, _, _, _ = phone
    for body in ({"family": "mail"}, {}, {"family": "spaces", "extra": 1}):
        refused = client.post("/v1/data/export", json=body, headers=auth(token))
        assert refused.status_code == 400 and code(refused) == "validation_failed", body
    assert client.post("/v1/data/export", json={"family": "spaces"}).status_code == 401


def test_a_signed_perception_export_while_the_feature_is_off_is_404(client: Any, phone: Any) -> None:
    _, token, key, key_id, _ = phone
    client.app.state.runtime.enabled = frozenset()
    refused = export(client, auth(token), key, "perception", key_id)
    assert refused.status_code == 404 and code(refused) == "not_found"


# -- the unsigned GET: a plain refusal for every client ------------------------------------------------------
@pytest.mark.parametrize("contract", [None, "2.13", "2.14", "2.15"])
@pytest.mark.parametrize("family", [*FAMILIES, None])
def test_the_unsigned_get_is_refused_for_every_client(
    client: Any, phone: Any, contract: str | None, family: str | None
) -> None:
    _, token, key, key_id, _ = phone
    client.app.state.runtime.enabled = frozenset({"perception"})
    headers = auth(token) | ({"X-Pisa-Contract": contract} if contract else {})
    params = {"family": family} if family else {}
    with client.stream("GET", "/v1/data/export", params=params, headers=headers) as got:
        raw = b"".join(got.iter_bytes())
    assert got.status_code == errors.PisaError("biometric_required", "").http_status == 403
    body = json.loads(raw)
    assert set(body) == {"error"} and body["error"]["code"] == "biometric_required"
    assert body["error"]["action"] and "POST /v1/data/export" not in body["error"]["action"]
    # signed headers change nothing: the GET never answers the data
    signed = device_headers(client, headers, key, "data_export", family or "spaces", key_id)
    again = client.get("/v1/data/export", params=params, headers=signed)
    assert again.status_code == 403 and set(again.json()) == {"error"}


def test_the_unsigned_get_still_needs_a_paired_device(client: Any) -> None:
    assert client.get("/v1/data/export?family=spaces").status_code == 401


def test_the_openapi_documents_the_refusal_and_the_signed_op() -> None:
    get = OPENAPI["paths"]["/v1/data/export"]["get"]
    assert "403" in get["responses"] and "200" not in get["responses"]
    assert "biometric_required" in get["responses"]["403"]["description"]
    assert "POST /v1/data/export" in get["description"] and "2.15" in get["description"]
    post = OPENAPI["paths"]["/v1/data/export"]["post"]
    assert "200" in post["responses"] and "403" in post["responses"]
    assert "data_export" in post["description"] and "egress" in post["description"]
    body = OPENAPI["components"]["schemas"]["DataExportIn"]
    assert body["required"] == ["family"] and body["additionalProperties"] is False
    assert body["properties"]["family"]["enum"] == list(FAMILIES)
    ops = OPENAPI["components"]["schemas"]["ChallengeIn"]["properties"]["op"]
    assert "data_export" in json.dumps(ops)
