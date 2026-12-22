"""Contract 2.10 (additive, the iPhone app's frozen contract; server behaviour follows in later commits):
the version and its helper, the signed undo's challenge and body, the `applied` card kind, key promotion,
the perception export, the texts digest, the phone-keys list, `phone_key_taken`, and `/readyz` without
`gmail`. A route whose server side is not released answers 501 `not_implemented`."""

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from pisa.api import schemas
from pisa.api.server import texts_digest
from pisa.catalog.digest import canonical_json
from pisa.domain import approval_sign
from pisa.domain import errors as error_codes
from pisa.domain import protocol_versions as versions
from pisa.perception.store import questions
from pisa.services import phone_keys
from tests.assistant_env import set_settings
from tests.conftest import pair_v2, pair_v2_key
from tests.phone_signing import export
from tests.test_signing_policy import auth, code, stored_key

REPO = Path(__file__).resolve().parents[2]
OPENAPI = json.loads((REPO / "protocol" / "openapi.json").read_text(encoding="utf-8"))
SCHEMAS = OPENAPI["components"]["schemas"]
APP_DIGEST = "77d23eb0cd26e385d7ca36203ec17381e1e0006d4e26190d3baff671215c2022"  # the 26 keys the app shows
# all 34 `text.*` keys: 2.12 added the past-days read's three refusals (approved wording), server-rendered
SERVER_DIGEST = "6928f7a892cdcaabec00eb5dd7834335ba30780d6d74b9fdd2c8b00e4ea463e7"
SERVER_RENDERED = (  # the keys the server renders itself: never in the app's table
    "maybe_late.line",
    "source.verified_mail",
    "source.unverified_mail",
    "source.own_mail",
    "source.answer",
    "backfill_days_out",
    "backfill_not_on",
    "backfill_once",
)
APPROVAL = str(uuid.UUID(int=9))


class _Unreached:
    """The runtime's `perception` where the route must answer before it asks anything."""

    async def close(self) -> None:
        return None


@pytest.fixture
def device(db: Any) -> tuple[str, str]:
    return pair_v2(db)


# -- the version
def test_the_server_speaks_2_10_and_compares_minors_as_numbers() -> None:
    assert versions.CONTRACTS[versions.CONTRACTS.index("2.10") - 1] == "2.9" and "2.10" in versions.CONTRACTS
    assert versions.negotiated_at_least("2.10", "2.10") and versions.negotiated_at_least("2.10", "2.9")
    assert not versions.negotiated_at_least("2.9", "2.10") and not versions.negotiated_at_least("2.0", "2.10")
    assert not ("2.10" > "2.9")  # as text it would sort before 2.9: that is why the helper exists


def test_discovery_describes_2_10(client: Any) -> None:
    assert "2.10" in client.get("/v1/server").json()["contract"]["versions"]
    said = SCHEMAS["DiscoveryContract"]["properties"]["versions"]["description"]
    assert "2.10: questions and maybe-late lines carry real content" in said and "phone-keys list" in said


# -- the signed undo
def test_challenge_action_undo_is_documented_and_needs_its_fields(client: Any, device: Any) -> None:
    enum = SCHEMAS["ChallengeIn"]["properties"]["action"]["enum"]
    assert "undo" in enum and "undo" in SCHEMAS["Challenge"]["properties"]["action"]["enum"]
    said = SCHEMAS["ChallengeIn"]["properties"]["interrupt_id"]["description"]
    assert "pisa-undo/1" in said and "undo-<approval_id>" in said
    _, token = device
    missing = client.post("/v1/phone/challenge", json={"action": "undo"}, headers=auth(token))
    assert missing.status_code == 400 and code(missing) == "validation_failed"
    wrong = client.post(
        "/v1/phone/challenge",
        json={"action": "undo", "approval_id": APPROVAL, "interrupt_id": f"int-{APPROVAL}"},
        headers=auth(token),
    )
    assert wrong.status_code == 400 and code(wrong) == "validation_failed"
    right = client.post(
        "/v1/phone/challenge",
        json={"action": "undo", "approval_id": APPROVAL, "interrupt_id": f"undo-{APPROVAL}"},
        headers=auth(token),
    )
    assert right.status_code == 404 and code(right) == "not_found"  # 0.1.16: issued for a real approval


def test_the_undo_canonical_is_by_analogy_with_the_approvals() -> None:
    assert approval_sign.UNDO_HEADER == "pisa-undo/1"
    assert approval_sign.UNDO_KEYS == (
        "server",
        "device",
        "interrupt_id",
        "digest",
        "policy",
        "floor",
        "nonce",
        "expires_at",
    )
    assert approval_sign.undo_interrupt_id_for(APPROVAL) == f"undo-{APPROVAL}"


def test_undo_takes_an_optional_signature_body(client: Any, device: Any) -> None:
    body = SCHEMAS["ApprovalUndoIn"]
    assert set(body["required"]) == {"nonce", "signature", "keyId"} and "digest" in body["properties"]
    op = OPENAPI["paths"]["/v1/approvals/{approval_id}/undo"]["post"]
    assert "required" not in op["requestBody"] and "501" in op["responses"]
    _, token = device
    sent = {"nonce": "n", "signature": "s", "keyId": "k"}
    refused = client.post(f"/v1/approvals/{APPROVAL}/undo", json=sent, headers=auth(token))
    assert refused.status_code == 404 and code(refused) == "not_found"  # 0.1.16: verified (test_signed_undo)
    plain = client.post(f"/v1/approvals/{APPROVAL}/undo", headers=auth(token))  # as before: no body
    assert plain.status_code == 404 and code(plain) == "not_found"


# -- cards, key promotion
def test_the_applied_card_and_its_undo_reply_are_documented() -> None:
    kinds = SCHEMAS["QuestionCard"]["properties"]["kind"]
    assert "applied" in kinds["enum"] and "budget" in kinds["description"]
    assert "undo" in SCHEMAS["QuestionReply"]["properties"]["code"]["enum"]
    assert "<id>:undo" in SCHEMAS["QuestionReply"]["properties"]["code"]["description"]
    assert set(schemas.QuestionAnswerIn.model_fields["reply"].annotation.__args__) == {  # type: ignore[union-attr]
        "yes",
        "no",
        "not_now",
        "never",
    }  # an answer is not an undo: that is its own route


def test_key_promotion_is_a_setting_signed_as_its_own_op(client: Any, device: Any) -> None:
    assert SCHEMAS["PerceptionState"]["properties"]["key_promotion"]["default"] is False
    assert "perception_key_promotion" in phone_keys.DeviceOp.__args__  # type: ignore[attr-defined]
    assert "perception_key_promotion" in SCHEMAS["ChallengeIn"]["properties"]["op"]["anyOf"][0]["enum"]
    assert "enabled" not in SCHEMAS["PerceptionIn"].get("required", [])
    _, token = device
    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    runtime.perception = _Unreached()
    unsigned = client.post("/v1/perception", json={"key_promotion": True}, headers=auth(token))
    assert unsigned.status_code == 403 and code(unsigned) == "biometric_required"  # signed, always
    for bad in ({}, {"enabled": True, "key_promotion": True}, {"key_promotion": True, "delete": True}):
        refused = client.post("/v1/perception", json=bad, headers=auth(token))
        assert refused.status_code == 400 and code(refused) == "validation_failed", bad


# -- the export, the digest, the keys
def test_the_export_takes_family_perception_only(client: Any, db: Any) -> None:
    """Signed from 2.15 (`tests/test_contract_2_15.py`): the shape of 2.10's perception family."""
    device_id, token, key = pair_v2_key(db)
    client.app.state.runtime.enabled = frozenset({"perception"})
    other = client.post("/v1/data/export", json={"family": "mail"}, headers=auth(token))
    assert other.status_code == 400 and code(other) == "validation_failed"
    none = client.post("/v1/data/export", json={}, headers=auth(token))
    assert none.status_code == 400 and code(none) == "validation_failed"
    done = export(client, auth(token), key, "perception", f"device-{device_id}")
    assert done.status_code == 200 and done.json()["family"] == "perception"  # served since 0.1.16
    assert client.post("/v1/data/export", json={"family": "perception"}).status_code == 401
    shape = SCHEMAS["PerceptionExport"]["properties"]
    assert set(shape) == {"family", "generated_at", "matters", "entities"}
    assert set(SCHEMAS["ExportMatter"]["properties"]) == {
        "id", "kind", "state", "opened_at", "closed_at", "events", "parties"
    }  # fmt: skip
    assert set(SCHEMAS["ExportEvent"]["properties"]) == {"id", "kind", "relation", "at", "by", "sources"}
    assert set(SCHEMAS["ExportSource"]["properties"]) == {"observation_id", "captured_at", "source"}
    assert set(SCHEMAS["ExportEntity"]["properties"]) == {"id", "type", "facets"}
    assert set(SCHEMAS["ExportFacet"]["properties"]) == {"name", "value", "strength"}


def test_the_texts_digest_equals_a_recomputation_and_the_app_s_digests_hold(client: Any, device: Any) -> None:
    _, token = device
    done = client.get("/v1/texts/digest", headers=auth(token))
    texts = questions.load_labels().texts
    recomputed = hashlib.sha256(canonical_json(texts).encode("utf-8")).hexdigest()
    assert done.status_code == 200 and done.json() == {"sha256": recomputed, "keys": len(texts)}
    assert recomputed == texts_digest(texts) == SERVER_DIGEST and len(texts) == 34
    app = {k: v for k, v in texts.items() if k not in SERVER_RENDERED}
    assert len(app) == 26 and texts_digest(app) == APP_DIGEST
    assert client.get("/v1/texts/digest").status_code == 401
    assert "textDigest" not in SCHEMAS["ServerDiscovery"]["properties"]  # not in the frozen v2 discovery


def test_one_changed_word_changes_the_digest() -> None:
    texts = {k: dict(v) for k, v in questions.load_labels().texts.items()}
    before = texts_digest(texts)
    texts["try_again"]["en"] += "."
    assert texts_digest(texts) != before


def test_the_phone_keys_list_serves_this_server_s_keys_oldest_first_to_any_paired_device(
    client: Any, device: Any, db: Any
) -> None:
    from tests.phone_signing import new_key

    device_id, token = device
    assert client.get("/v1/phone-keys").status_code == 401
    assert client.get("/v1/phone-keys", headers=auth(token)).json() == {"keys": []}
    one = client.post(
        "/v1/phone/keys", json={"key_id": "k-one", "public_key": new_key()[1]}, headers=auth(token)
    )
    assert one.status_code == 201, one.text
    other_id, other_token = pair_v2(db, "Laptop", "cli")
    stored_key(db, other_id, "k-two", "presence")  # a later key of another device
    done = client.get("/v1/phone-keys", headers=auth(other_token))  # any paired device reads it
    assert done.status_code == 200, done.text
    listed = done.json()["keys"]
    assert [(k["key_id"], k["device_id"], k["kind"], k["platform"]) for k in listed] == [
        ("k-one", device_id, "device", "ios"),
        ("k-two", other_id, "presence", "cli"),
    ]
    assert listed[0]["created_at"] == one.json()["created_at"]
    assert all(set(k) == set(SCHEMAS["PhoneKeyListed"]["properties"]) for k in listed)  # no public key
    assert "public_key" not in done.text
    assert set(SCHEMAS["PhoneKeyListed"]["properties"]) == {
        "key_id",
        "device_id",
        "kind",
        "created_at",
        "platform",
    }


def test_registering_the_identical_key_again_answers_200_with_the_same_body(client: Any, device: Any) -> None:
    from tests.phone_signing import new_key

    _, token = device
    _, public = new_key()
    body = {"key_id": "k-again", "public_key": public, "label": "my iPhone"}
    first = client.post("/v1/phone/keys", json=body, headers=auth(token))
    again = client.post("/v1/phone/keys", json=body, headers=auth(token))
    assert (first.status_code, again.status_code) == (201, 200), again.text
    assert again.json() == first.json()
    assert len(client.get("/v1/phone-keys", headers=auth(token)).json()["keys"]) == 1


def test_the_identical_registration_s_200_is_documented_with_the_201_s_body() -> None:
    """Additive (0.1.16): POST /v1/phone/keys declares the 200 it answers an identical registration with,
    the same `PhoneKey` body as the 201."""
    responses = OPENAPI["paths"]["/v1/phone/keys"]["post"]["responses"]
    assert responses["200"]["content"] == responses["201"]["content"]
    assert responses["201"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/PhoneKey"
    }


def test_a_key_id_another_key_or_device_holds_is_409_phone_key_taken(
    client: Any, device: Any, db: Any
) -> None:
    from tests.phone_signing import new_key

    _, token = device
    _, public = new_key()
    assert client.post("/v1/phone/keys", json={"key_id": "k-held", "public_key": public}, headers=auth(token))
    set_settings(db, {"language": "en-US"})
    for name, public_key, headers in (
        ("another key, this device", new_key()[1], auth(token)),
        ("the same key, another device", public, auth(pair_v2(db, "Laptop", "cli")[1])),
    ):
        taken = client.post(
            "/v1/phone/keys", json={"key_id": "k-held", "public_key": public_key}, headers=headers
        )
        assert taken.status_code == 409 and code(taken) == "phone_key_taken", name
        assert taken.json()["error"]["message"] == phone_keys.PHONE_KEY_TAKEN["en-US"], name
    set_settings(db, {"language": "it-IT"})
    italian = client.post(
        "/v1/phone/keys", json={"key_id": "k-held", "public_key": new_key()[1]}, headers=auth(token)
    )
    assert italian.status_code == 409 and code(italian) == "phone_key_taken"
    assert italian.json()["error"]["message"] == phone_keys.PHONE_KEY_TAKEN["it-IT"]
    assert len(client.get("/v1/phone-keys", headers=auth(token)).json()["keys"]) == 1


def test_phone_key_taken_is_a_409_with_its_words() -> None:
    assert error_codes.PisaError("phone_key_taken", phone_keys.PHONE_KEY_TAKEN["en-US"]).http_status == 409
    assert phone_keys.PHONE_KEY_TAKEN == {
        "en-US": "This key id is already in use on this server: make a new key on the iPhone "
        "and register it.",
        "it-IT": "Questo identificativo di chiave è già in uso su questo server: crea una nuova chiave "
        "sull'iPhone e registrala.",
    }
    listed = {c for part in SCHEMAS["ErrorBody"]["properties"]["code"]["anyOf"] for c in part["enum"]}
    assert {"phone_key_taken", "not_implemented"} <= listed
    assert "409" in OPENAPI["paths"]["/v1/phone/keys"]["post"]["responses"]
    assert "phone_key_taken" in OPENAPI["paths"]["/v1/phone/keys"]["post"]["responses"]["409"]["description"]
    assert error_codes.PisaError("not_implemented", "x").http_status == 501


# -- readyz
def test_readyz_carries_no_gmail(client: Any) -> None:
    body = client.get("/readyz").json()
    assert "gmail" not in body and {"status", "checks", "push", "relay", "signing"} <= set(body)


# -- the client's contract on REST (`X-Pisa-Contract`) and the undo's class
def test_the_contract_header_is_documented_and_accepted_or_ignored(client: Any, device: Any) -> None:
    for path in ("/v1/questions", "/v1/perception/maybe_late"):
        params = {p["name"].lower(): p for p in OPENAPI["paths"][path]["get"]["parameters"]}
        said = params["x-pisa-contract"]["description"]
        assert params["x-pisa-contract"]["in"] == "header" and not params["x-pisa-contract"].get("required")
        assert "the lists are empty, as in 2.9" in said and "`applied` kind" in said
    assert "x-pisa-contract" not in {
        p["name"].lower() for p in OPENAPI["paths"]["/v1/data/export"]["post"].get("parameters", [])
    }
    _, token = device
    client.app.state.runtime.enabled = frozenset({"perception"})
    client.app.state.runtime.perception = _Unreached()
    for value in (None, "2.10", "2.9", "garbage", "2.", "x" * 80):
        headers = auth(token) | ({"X-Pisa-Contract": value} if value else {})
        for path in ("/v1/questions", "/v1/perception/maybe_late"):
            done = client.get(path, headers=headers)
            assert done.status_code == 200, (path, value)
            assert done.json().get("questions", done.json().get("items")) == []  # empty for everyone for now


def test_the_client_contract_helper_compares_minors_as_numbers() -> None:
    from starlette.requests import Request

    from pisa.api.deps import client_at_least, client_contract

    def request(value: str | None) -> Request:
        raw = [(b"x-pisa-contract", value.encode())] if value is not None else []
        return Request({"type": "http", "headers": raw})

    assert client_contract(request("2.10")) == "2.10"
    assert client_contract(request(" 2.9 ")) == "2.9"
    for bad in (None, "", "2", "2.", "a.b", "2.10.1", "2.-1"):
        assert client_contract(request(bad)) is None, bad
    assert client_at_least("2.10", "2.10") and client_at_least("2.11", "2.10")
    assert not client_at_least("2.9", "2.10") and not client_at_least(None, "2.10")


def test_an_undo_asks_the_class_of_the_approval_it_takes_back() -> None:
    from pisa.domain import signing

    policy = signing.Policy(minimum="device", floors={"send": "presence", "money": "biometric"}, version=2)
    for money, floor in ((False, "presence"), (True, "biometric")):
        approve = signing.class_of("approval", money=money)
        undo = signing.class_of("undo", money=money)
        assert undo == approve == ("money" if money else "send")
        assert policy.required(undo) == floor
    assert "undo" not in signing.ACTION_CLASSES
