"""Contract 2.8's signing policy (security review SG-1, SG-1b, SG-2): every signed action has a class, the
policy asks a kind of key for each, kinds are proven (App Attest or a vouch, never declared), the policy is
read
when the signature is checked, a lowering waits 24 hours, the keys' rules keep a stolen computer from getting
around any of it, and a server without a phone keeps working at `device`.

- The route table: every route that verifies a signature, with its class (a route that signs and is not in it,
  or an op with no class, fails).
- Properties: no key below a floor verifies; a change of the policy refuses every challenge issued before it;
  a vouched kind never exceeds its voucher's; a device may always leave; a headless-only server migrates to
  `device` and keeps signing.
- Scenarios E1 asked for: replacing every key one by one does not get around the 24 hours; lower, cancel,
  lower again; the last strong key is not revocable while the minimum is above `device`; the idle expiry
  spares
  the only strong key's device; SG-2; `challenge_subject` binds the signing device.
"""

import ast
import hashlib
import inspect
import textwrap
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import psycopg
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.routing import APIRoute
from hypothesis import given, settings
from hypothesis import strategies as st
from psycopg.types.json import Jsonb

from pisa.db import migrate as runner
from pisa.domain import app_attest, signing
from pisa.domain import pairing as pairing_rules
from pisa.domain.errors import PisaError
from pisa.services import phone_keys, signing_policy
from pisa.services.approvals import Outcome
from pisa.services.phone_keys import DeviceOp
from tests.app_attest_fake import FakeApple
from tests.conftest import pair_v2_key
from tests.phone_signing import attested, challenge, device_headers, new_key, sign
from tests.test_migrate import own_database_url  # noqa: F401  # pyright: ignore[reportUnusedImport]

KINDS = signing.KINDS
PAYLOAD = {"calendar": "primary", "title": "Lunch", "start": "2026-10-21T12:30:00+02:00", "lang": "en-US"}


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def own(device_id: str) -> str:
    return f"device-{device_id}"


def code(response: Any) -> str:
    return response.json()["error"]["code"]


def set_policy(db: psycopg.Connection, minimum: str, **floors: str) -> None:
    """The policy as a test needs it: the minimum, each floor at the minimum unless named, the next
    version."""
    values = {c: floors.get(c, minimum) for c in signing.FLOORED}
    db.execute(
        "UPDATE signing_policy SET minimum = %s, floors = %s, version = version + 1 WHERE id = 1",
        (minimum, Jsonb(values)),
    )


def stored_key(db: psycopg.Connection, device_id: str, key_id: str, kind: str) -> ec.EllipticCurvePrivateKey:
    """A stored key of `kind` on a device, as the migration leaves a Face ID key (`proof = 'migrated'`)."""
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    db.execute(
        "INSERT INTO phone_keys (key_id, public_key, label, device_id, created_at, kind, proof) "
        "VALUES (%s, %s, 'test', %s, now(), %s, 'migrated')",
        (key_id, point, uuid.UUID(device_id), kind),
    )
    return private


def erase(client: Any, token: str, key: Any, key_id: str, family: str = "messages") -> Any:
    headers = device_headers(client, auth(token), key, "erase", f"{family}:2026-10-01", key_id=key_id)
    return client.post("/v1/data/erase", json={"family": family, "before": "2026-10-01"}, headers=headers)


def change(client: Any, token: str, key: Any, key_id: str, body: dict[str, Any]) -> Any:
    wanted = signing.parse_change(body.get("minimum"), body.get("floors"))
    headers = device_headers(client, auth(token), key, "signing_policy", signing.change_text(wanted), key_id)
    return client.put("/v1/signing/policy", json=body, headers=headers)


def cancel(client: Any, token: str, key: Any, key_id: str, pending_id: str) -> Any:
    headers = device_headers(client, auth(token), key, "signing_policy_cancel", pending_id, key_id)
    return client.delete(f"/v1/signing/policy/pending/{pending_id}", headers=headers)


def revoke(client: Any, token: str, key: Any, key_id: str, target: str) -> Any:
    headers = device_headers(client, auth(token), key, "revoke_device", target, key_id)
    return client.delete(f"/v1/devices/{target}", headers=headers)


def policy(client: Any, token: str) -> dict[str, Any]:
    got = client.get("/v1/signing/policy", headers=auth(token))
    assert got.status_code == 200, got.text
    return got.json()


@pytest.fixture
def ran(client: Any) -> list[dict[str, Any]]:
    done: list[dict[str, Any]] = []

    async def execute(payload: dict[str, Any]) -> Outcome:
        done.append(payload)
        return Outcome("Added Lunch on Wednesday at 12:30.")

    async def verify(payload: dict[str, Any], outcome: Outcome) -> bool:
        return True

    client.app.state.runtime.approvals.register("calendar_create", execute, verify=verify)
    return done


def make_approval(client: Any, device_id: str) -> str:
    approvals = client.app.state.runtime.approvals
    view = client.portal.call(
        lambda: approvals.create(
            # each its own act (an event's own id, as Pisa's are): the same act asked again is the same card
            "calendar_create", "Add «Lunch» on Wednesday?", ["Wednesday 12:30"],
            PAYLOAD | {"event": str(uuid.uuid4())}, requires_biometric=True, device_id=uuid.UUID(device_id),
            lang="en-US",
        )
    )  # fmt: skip
    return str(view["id"])


def approve(client: Any, token: str, key: Any, key_id: str, approval_id: str) -> Any:
    made = challenge(
        client, auth(token), action="approval", approval_id=approval_id, interrupt_id=f"int-{approval_id}"
    )
    digest = made["canonical"].split("digest=")[1].split("\n")[0]
    body = {"decision": "approve", "auth": "biometric", "digest": digest, "nonce": made["nonce"],
            "signature": sign(key, made["canonical"]), "keyId": key_id}  # fmt: skip
    return client.post(f"/v1/approvals/{approval_id}/resume", headers=auth(token), json=body)


# --- the route table ------------------------------------------------------------------------------------
# Every route that verifies a signature, and the classes of what it signs (an approval: `send`, or `money`
# when it pays or changes Pisa's own code; the voice guard: `caps_raise` when turned off, else `account`).
ROUTE_CLASSES: dict[tuple[str, str], frozenset[str]] = {
    ("POST", "/v1/pair/offers"): frozenset({"keys"}),
    ("POST", "/v1/pair/offers/{offerId}/confirm"): frozenset({"keys"}),
    ("PUT", "/v1/ai/providers/{provider_id}/key"): frozenset({"egress"}),
    ("POST", "/v1/ai/providers"): frozenset({"egress"}),
    ("PATCH", "/v1/ai/providers/{provider_id}"): frozenset({"egress"}),
    ("PUT", "/v1/ai/slots/{slot_id}"): frozenset({"egress"}),
    ("PUT", "/v1/ai/google-tier"): frozenset({"ai_tier"}),
    ("PUT", "/v1/ai/caps"): frozenset({"caps_raise"}),
    ("DELETE", "/v1/devices/{device_id}"): frozenset({"keys"}),
    ("PUT", "/v1/signing/policy"): frozenset({"policy"}),
    ("DELETE", "/v1/signing/policy/pending/{pendingId}"): frozenset({"account"}),
    ("PUT", "/v1/connectors/google/credentials"): frozenset({"egress"}),
    ("POST", "/v1/connectors/google/start"): frozenset({"egress"}),
    ("POST", "/v1/connectors/google/prompts/{prompt_id}"): frozenset({"saved_approval"}),
    ("POST", "/v1/connectors/google/confirm"): frozenset({"egress"}),
    ("POST", "/v1/connectors/google/cancel"): frozenset({"egress"}),
    ("DELETE", "/v1/connectors/google"): frozenset({"account"}),
    ("PATCH", "/v1/connectors/{connector_id}"): frozenset({"egress"}),
    ("PUT", "/v1/connectors/{connector_id}/credential"): frozenset({"egress"}),
    ("DELETE", "/v1/connectors/{connector_id}/credential"): frozenset({"egress"}),
    ("POST", "/v1/connectors/{connector_id}/consent"): frozenset({"egress"}),
    ("POST", "/v1/connectors/{connector_id}/consent/code"): frozenset({"egress"}),
    ("PATCH", "/v1/settings"): frozenset({"erase", "caps_raise", "account"}),
    ("POST", "/v1/data/erase"): frozenset({"erase"}),
    ("POST", "/v1/data/export"): frozenset({"egress"}),
    # contract 2.9: perception's opt-in (on: egress; off: account; off and delete: the erase) and its answers
    ("POST", "/v1/perception"): frozenset(
        {"egress", "account", "erase", "saved_approval"}
    ),  # 2.10: key promotion
    ("POST", "/v1/perception/backfill"): frozenset({"egress"}),  # 2.12: the past-days read, its own act
    ("POST", "/v1/questions/{question_id}/answer"): frozenset({"account"}),
    ("POST", "/v1/questions/{question_id}/undo"): frozenset({"account"}),
    ("DELETE", "/v1/conversations/{thread_id}"): frozenset({"erase"}),
    ("PUT", "/v1/places/providers/{provider_id}/key"): frozenset({"egress"}),
    ("PUT", "/v1/connections/paid/{provider}"): frozenset({"money"}),
    ("POST", "/v1/owner/aliases/{address}/confirm"): frozenset({"account"}),
    ("POST", "/v1/approvals/{approval_id}/resume"): frozenset({"send", "money"}),
    ("POST", "/v1/autonomy/{action_type}"): frozenset({"send"}),  # SG-4: a standing yes includes sends
    ("POST", "/v1/phone/keys"): frozenset({"keys"}),
    ("POST", "/v1/skills/{skill_id}/enable"): frozenset({"account"}),
}
# what signs outside a REST route: an approval's resume on the live socket and on `POST /v2/runs` (both
# through `approval_runs.decide`, as `POST /v1/approvals/{id}/resume`)
SOCKET_CLASSES = {
    ("WS", "/v2/live"): frozenset({"send", "money"}),
    ("POST", "/v2/runs"): frozenset({"send", "money"}),
}
# plain reads: device-authenticated, no signature (contract 2.16: a drawing read again by its id)
PLAIN_READS = {("GET", "/v1/drawings/{drawing_id}")}
# a signing call in a route's body, and the action it signs (a device op names its op in the call)
SIGNERS = {
    "runtime.autopilot.keys.guard": "device",
    "runtime.autopilot.keys.guard_verified": "device",
    "runtime.autopilot.autonomy.set_signed": "autonomy",
    "runtime.autopilot.keys.register": "add_key",
    "runtime.autopilot.skills.enable": "skill",
    "approval_runs.decide": "approval",
}


def _routes(routes: Any) -> Iterator[APIRoute]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _routes(route.original_router.routes)


def _classes(action: str, op: str | None) -> frozenset[str]:
    if action == "approval":
        return frozenset({signing.class_of("approval"), signing.class_of("approval", money=True)})
    if op == "voice_budget_guard":
        return frozenset(signing.class_of("device", op, t) for t in ("on", "off"))
    return frozenset({signing.class_of(action, op)})


def _constant(name: str, scope: dict[str, Any]) -> Any:
    """A module constant a route signs with: a global (`OP`) or an imported module's (`promotion.OP`)."""
    head, *rest = name.split(".")
    value = scope[head]
    for part in rest:
        value = getattr(value, part)
    return value


def test_every_route_that_signs_has_its_class(client: Any) -> None:
    """Every REST route whose body verifies a signature (a `guard`, a signed level, a key, a skill, an
    approval's resume) is in `ROUTE_CLASSES`, and its op's class is the table's: a new signing route, or an op
    with no class, fails here."""
    found: dict[tuple[str, str], frozenset[str]] = {}
    for route in _routes(client.app.routes):
        tree = ast.parse(textwrap.dedent(inspect.getsource(route.endpoint)))
        classes: set[str] = set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            action = SIGNERS.get(ast.unparse(node.func))
            if action is None:
                continue
            op = None
            if action == "device":
                first = node.args[0]
                op = (
                    first.value
                    if isinstance(first, ast.Constant)
                    else _constant(ast.unparse(first), route.endpoint.__globals__)  # `OP`, or `module.OP`
                )
            classes |= _classes(action, str(op) if op is not None else None)
        if classes:
            for method in route.methods or ():
                found[(method, route.path)] = frozenset(classes)
    assert found == ROUTE_CLASSES
    assert {c for cs in (*found.values(), *SOCKET_CLASSES.values()) for c in cs} == set(signing.CLASSES)


def test_the_plain_reads_need_a_device_and_no_signature(client: Any) -> None:
    served = {(method, r.path) for r in _routes(client.app.routes) for method in r.methods or ()}
    assert PLAIN_READS <= served and not PLAIN_READS & set(ROUTE_CLASSES)
    for method, path in PLAIN_READS:
        assert code(client.request(method, path.format(drawing_id=uuid.uuid4()))) == "auth_failed"


def test_every_device_op_and_signed_action_has_one_class() -> None:
    assert set(get_args(DeviceOp)) == set(signing.DEVICE_OP_CLASSES)
    for action in get_args(phone_keys.Action):
        if action in ("device", "approval", "undo", "attest"):  # an undo has its approval's class
            continue
        assert signing.ACTION_CLASSES[action] in signing.CLASSES
    with pytest.raises(KeyError):
        signing.class_of("device", "an_op_with_no_class")


# --- properties (pure) ----------------------------------------------------------------------------------
kinds = st.sampled_from(KINDS)
policies = st.builds(
    lambda minimum, floors, version: signing.Policy(minimum, floors, version),
    kinds,
    st.fixed_dictionaries({c: kinds for c in signing.FLOORED}),
    st.integers(min_value=1, max_value=10_000),
)
changes = st.dictionaries(st.sampled_from(("minimum", *signing.FLOORED)), kinds, min_size=1, max_size=4).map(
    lambda d: tuple(sorted(d.items()))
)


def _spent(policy: signing.Policy, needs: str, version: int) -> Any:
    return phone_keys._Spent(  # pyright: ignore[reportPrivateUsage]
        ("device", "", {}, None, version, needs), None, None, policy, signing.as_kind(needs)
    )


def _key(kind: str) -> Any:
    return phone_keys._Key(b"", kind)  # pyright: ignore[reportPrivateUsage]


@settings(max_examples=300, deadline=None)
@given(policy=policies, cls=st.sampled_from(signing.CLASSES), kind=kinds)
def test_property_no_key_below_a_floor_verifies(policy: signing.Policy, cls: Any, kind: str) -> None:
    """Whatever the policy and the class, a signature that holds is accepted exactly when the key's kind
    reaches what the class asks: never below the minimum, never below the class's floor."""
    needs = policy.required(cls)
    assert signing.at_least(needs, policy.minimum)
    if cls != "account":
        assert signing.at_least(needs, policy.floors[cls])
    spent = _spent(policy, needs, policy.version)
    if signing.at_least(kind, needs):
        assert phone_keys._policy_check(spent, _key(kind), "device").kind == kind  # pyright: ignore[reportPrivateUsage]
    else:
        with pytest.raises(PisaError) as refused:
            phone_keys._policy_check(spent, _key(kind), "device")  # pyright: ignore[reportPrivateUsage]
        assert refused.value.code == "signature_kind_required"
        assert refused.value.extra == {"required": needs}


@settings(max_examples=300, deadline=None)
@given(policy=policies, wanted=changes, now=st.datetimes(timezones=st.just(UTC)))
def test_property_any_change_refuses_the_challenges_issued_before_it(
    policy: signing.Policy, wanted: signing.Change, now: datetime
) -> None:
    """A raise, a lowering once it applies, anything that changes the policy: the version grows, and a
    challenge issued under the old version is refused even by the strongest key (`policy_changed`)."""
    after = signing.apply(policy, wanted)
    assert after.version == policy.version + 1
    with pytest.raises(PisaError) as refused:
        phone_keys._policy_check(_spent(after, "device", policy.version), _key("biometric"), "device")  # pyright: ignore[reportPrivateUsage]
    assert refused.value.code == "policy_changed"
    pending = signing.Pending("p", wanted, None, now, now + signing.LOWER_DELAY)
    waiting = signing.Policy(policy.minimum, policy.floors, policy.version, pending)
    assert signing.effective(waiting, now).version == policy.version  # still waiting: nothing changed yet
    if now <= datetime.max.replace(tzinfo=UTC) - signing.LOWER_DELAY:
        assert signing.effective(waiting, now + signing.LOWER_DELAY).version == policy.version + 1


@settings(max_examples=300, deadline=None)
@given(policy=policies, wanted=changes)
def test_property_a_change_is_signed_at_least_at_what_it_changes(
    policy: signing.Policy, wanted: signing.Change
) -> None:
    """The key that signs a change reaches the `policy` floor and what each changed value asks now: a
    lowering is never signed below the minimum in force, so a `device` key lowers nothing above `device`."""
    needs = signing.signer_needs(policy, wanted)
    assert signing.at_least(needs, policy.required("policy"))
    for name, _ in wanted:
        assert signing.at_least(needs, policy.in_force(name))
    if signing.direction(policy, wanted) == "lower":
        assert signing.at_least(needs, policy.minimum)


# --- the server: kinds, floors, the version ----------------------------------------------------------------
def test_a_cli_signs_nothing_under_presence_but_still_reads(client: Any, db: psycopg.Connection) -> None:
    """SG-1: on a server at `presence`, a paired computer's own key (a file on disk) signs no account
    change and approves nothing; its token still reads; the phone's presence key signs."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "presence")
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "presence")
    refused = erase(client, cli_token, cli_key, own(cli_id))
    assert refused.status_code == 403 and code(refused) == "signature_kind_required"
    assert refused.json()["error"]["required"] == "presence"
    assert client.get("/v1/signing/policy", headers=auth(cli_token)).status_code == 200  # it still reads
    assert erase(client, phone_token, face, "face").status_code == 202


def test_no_key_below_a_floor_verifies_on_the_server(client: Any, db: psycopg.Connection) -> None:
    """Each key kind against each floor of `erase` (the minimum at `device`): accepted exactly at or above."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    for i, (kind, floor) in enumerate((k, f) for k in KINDS for f in KINDS):
        key_id = f"k-{i}"
        private = stored_key(db, phone_id, key_id, kind)
        set_policy(db, "device", erase=floor)
        made = erase(client, phone_token, private, key_id, ("messages", "mail", "places")[i % 3])
        if signing.at_least(kind, floor):
            assert made.status_code == 202, (kind, floor, made.text)
        else:
            assert made.status_code == 403 and code(made) == "signature_kind_required", (kind, floor)
        db.execute("DELETE FROM phone_keys WHERE key_id = %s", (key_id,))


def test_a_raise_refuses_the_challenges_issued_before_it(client: Any, db: psycopg.Connection) -> None:
    """A challenge issued at `device` is refused after the raise to `presence`, even signed by the phone's
    biometric key (409 `policy_changed`); a new challenge then works."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "biometric")
    before = challenge(client, auth(phone_token), action="device", op="erase", target="messages:2026-10-01")
    assert (
        "\nfloor=device\n" in before["canonical"] and f"\npolicy={before['policy']}\n" in before["canonical"]
    )
    raised = change(client, phone_token, face, "face", {"minimum": "presence"})
    assert raised.status_code == 200, raised.text
    assert raised.json()["version"] == before["policy"] + 1
    headers = auth(phone_token) | {"X-Pisa-Nonce": before["nonce"], "X-Pisa-Key-Id": "face",
                                   "X-Pisa-Signature": sign(face, before["canonical"])}  # fmt: skip
    late = client.post("/v1/data/erase", json={"family": "messages", "before": "2026-10-01"}, headers=headers)
    assert late.status_code == 409 and code(late) == "policy_changed"
    assert erase(client, phone_token, face, "face").status_code == 202


def test_a_raise_above_the_strongest_key_is_refused(client: Any, db: psycopg.Connection) -> None:
    """Nobody could sign after it: with presence keys only, `biometric` is refused (400), `presence` works."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "presence")
    refused = change(client, phone_token, face, "face", {"minimum": "biometric"})
    assert (
        refused.status_code == 400
        and "No key on this server is biometric" in refused.json()["error"]["message"]
    )
    refused = change(client, phone_token, face, "face", {"floors": {"send": "biometric"}})
    assert refused.status_code == 400
    assert change(client, phone_token, face, "face", {"minimum": "presence"}).status_code == 200


def test_a_change_that_raises_and_lowers_is_refused(client: Any, db: psycopg.Connection) -> None:
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "biometric")
    set_policy(db, "presence", send="biometric")
    mixed = change(
        client, phone_token, face, "face", {"minimum": "biometric", "floors": {"send": "presence"}}
    )
    assert mixed.status_code == 400 and "apart" in mixed.json()["error"]["message"]


def test_a_device_key_lowers_nothing_and_raises_nothing_above_itself(
    client: Any, db: psycopg.Connection
) -> None:
    """A stolen computer at `device` cannot lower a `presence` policy, nor sign the raise of a floor it does
    not reach."""
    phone_id, _, _ = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, phone_id, "face", "presence")
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "presence")
    lower = change(client, cli_token, cli_key, own(cli_id), {"minimum": "device"})
    assert lower.status_code == 403 and code(lower) == "signature_kind_required"
    assert policy(client, cli_token)["pending"] is None


# --- lowering: 24 hours, cancel, notices ----------------------------------------------------------------
def test_a_lowering_waits_24_hours_then_applies_and_every_device_is_told(
    client: Any, db: psycopg.Connection, clock: Any
) -> None:
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "presence")
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "presence")
    asked = change(client, phone_token, face, "face", {"minimum": "device"})
    assert asked.status_code == 200, asked.text
    pending = asked.json()["pending"]
    assert pending["change"] == {"minimum": "device"} and pending["requested_by"] == phone_id
    assert asked.json()["minimum"] == "presence"  # not yet
    assert code(erase(client, cli_token, cli_key, own(cli_id))) == "signature_kind_required"
    told = [r[0] for r in db.execute("SELECT text FROM notifications ORDER BY created_at").fetchall()]
    assert any(phone_id in t and "iPhone" in t and "24" in t for t in told), told
    clock.now += timedelta(hours=23, minutes=59)
    assert policy(client, phone_token)["minimum"] == "presence"
    clock.now += timedelta(minutes=2)
    after = policy(client, phone_token)
    assert after["minimum"] == "device" and after["pending"] is None
    # sends, money, egress, keys, erasure and the policy keep their own presence floor: only the rest opened
    assert after["required"]["send"] == "presence" and after["required"]["account"] == "device"
    assert after["required"]["egress"] == "presence"  # SG-3
    told = [r[0] for r in db.execute("SELECT text FROM notifications ORDER BY created_at").fetchall()]
    assert any("abbassate" in t or "lowered" in t for t in told), told
    assert erase(client, cli_token, cli_key, own(cli_id)).status_code == 403  # erasure keeps its floor
    key_target = f"openai:{hashlib.sha256(b'x').hexdigest()}"
    headers = device_headers(client, auth(cli_token), cli_key, "provider_key", key_target, own(cli_id))
    egress = client.put("/v1/ai/providers/openai/key", json={"key": "x"}, headers=headers)
    assert code(egress) == "signature_kind_required"  # SG-3: a provider key is egress, still at presence
    place_target = f"tavily:{hashlib.sha256(b'x').hexdigest()}"
    headers = device_headers(client, auth(cli_token), cli_key, "place_key", place_target, own(cli_id))
    places = client.put("/v1/places/providers/tavily/key", json={"key": "x"}, headers=headers)
    assert code(places) == "signature_kind_required"  # a places provider gets locations: egress too
    headers = device_headers(client, auth(cli_token), cli_key, "alias_confirm", "me@example.org", own(cli_id))
    account = client.post("/v1/owner/aliases/me@example.org/confirm", headers=headers)
    assert account.status_code != 403  # an `account` change opened with the minimum


def test_lower_cancel_lower_again(client: Any, db: psycopg.Connection, clock: Any) -> None:
    """One pending lowering at a time (409 `policy_pending`); a key at the minimum cancels it (a device key
    cannot); then a new one can be asked, and it waits its own 24 hours."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "presence")
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "presence")
    first = change(client, phone_token, face, "face", {"minimum": "device"}).json()["pending"]
    second = change(client, phone_token, face, "face", {"floors": {"caps_raise": "device"}})
    assert second.status_code == 409 and code(second) == "policy_pending"
    by_cli = cancel(client, cli_token, cli_key, own(cli_id), first["id"])
    assert by_cli.status_code == 403 and code(by_cli) == "signature_kind_required"
    clock.now += timedelta(hours=12)
    kept = cancel(client, phone_token, face, "face", first["id"])
    assert kept.status_code == 200 and kept.json()["pending"] is None and kept.json()["minimum"] == "presence"
    assert cancel(client, phone_token, face, "face", first["id"]).status_code == 404
    again = change(client, phone_token, face, "face", {"minimum": "device"}).json()["pending"]
    assert again["id"] != first["id"]
    clock.now += timedelta(hours=12, minutes=1)  # the first one's 24 hours: nothing applies
    assert policy(client, phone_token)["minimum"] == "presence"
    clock.now += timedelta(hours=12)
    assert policy(client, phone_token)["minimum"] == "device"


def test_a_raise_drops_a_pending_lowering(client: Any, db: psycopg.Connection, clock: Any) -> None:
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "biometric")
    set_policy(db, "presence")
    assert change(client, phone_token, face, "face", {"minimum": "device"}).json()["pending"] is not None
    raised = change(client, phone_token, face, "face", {"floors": {"send": "biometric"}})
    assert raised.status_code == 200 and raised.json()["pending"] is None
    clock.now += timedelta(days=2)
    assert policy(client, phone_token)["minimum"] == "presence"


def test_replacing_every_key_one_by_one_cannot_get_around_the_24_hours(
    client: Any, db: psycopg.Connection
) -> None:
    """The phone's presence key vouches for a new one and the old one goes, again and again; nothing of that
    lowers the policy, a device key never joins at presence, and the last strong key stays."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    current, current_id = stored_key(db, phone_id, "face-0", "presence"), "face-0"
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "presence")
    version = policy(client, phone_token)["version"]
    for n in range(1, 4):
        private, public = new_key()
        made = challenge(client, auth(phone_token), action="add_key", key_id=f"face-{n}", public_key=public,
                         kind="presence")  # fmt: skip
        body = {"key_id": f"face-{n}", "public_key": public, "kind": "presence", "nonce": made["nonce"],
                "signature": sign(current, made["canonical"]), "signer_key_id": current_id}  # fmt: skip
        assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 201
        db.execute("DELETE FROM phone_keys WHERE key_id = %s", (current_id,))
        current, current_id = private, f"face-{n}"
    # the computer asks to be vouched at presence by its own key: refused, it is no stronger than device
    _, public = new_key()
    made = challenge(
        client, auth(cli_token), action="add_key", key_id="cli-p", public_key=public, kind="presence"
    )
    body = {"key_id": "cli-p", "public_key": public, "kind": "presence", "nonce": made["nonce"],
            "signature": sign(cli_key, made["canonical"]), "signer_key_id": own(cli_id)}  # fmt: skip
    assert client.post("/v1/phone/keys", json=body, headers=auth(cli_token)).status_code == 403
    after = policy(client, phone_token)
    assert after["version"] == version and after["minimum"] == "presence" and after["pending"] is None
    refused = revoke(client, cli_token, cli_key, own(cli_id), phone_id)
    assert refused.status_code == 403  # the computer's key is below the phone's key
    assert code(erase(client, cli_token, cli_key, own(cli_id))) == "signature_kind_required"


# --- keys: vouches, revocation, idle expiry ------------------------------------------------------------
def test_property_a_vouched_kind_never_exceeds_the_voucher(client: Any, db: psycopg.Connection) -> None:
    """Every voucher kind against every asked kind: registered exactly when the asked kind is at most the
    voucher's, and stored with that kind and `proof = vouch:<voucher>`. A `device` voucher is a device's own
    key (a stored device key never vouches, M5-2)."""
    phone_id, _, phone_device_key = pair_v2_key(db, "iPhone", "ios")
    for i, (voucher_kind, wanted) in enumerate((v, w) for v in KINDS for w in KINDS):
        if voucher_kind == "device":
            voucher, voucher_id = phone_device_key, own(phone_id)
        else:
            voucher, voucher_id = stored_key(db, phone_id, f"v-{i}", voucher_kind), f"v-{i}"
        _, new_token, _ = pair_v2_key(db, f"Tablet {i}", "ios")
        _, public = new_key()
        made = challenge(
            client, auth(new_token), action="add_key", key_id=f"n-{i}", public_key=public, kind=wanted
        )
        assert f"\nkind={wanted}\n" in made["canonical"]
        body = {"key_id": f"n-{i}", "public_key": public, "kind": wanted, "nonce": made["nonce"],
                "signature": sign(voucher, made["canonical"]), "signer_key_id": voucher_id}  # fmt: skip
        answer = client.post("/v1/phone/keys", json=body, headers=auth(new_token))
        if signing.at_least(voucher_kind, wanted):
            assert answer.status_code == 201, (voucher_kind, wanted, answer.text)
            stored = db.execute(
                "SELECT kind, proof FROM phone_keys WHERE key_id = %s", (f"n-{i}",)
            ).fetchone()
            assert stored == (wanted, f"vouch:{voucher_id}")
        else:
            assert answer.status_code == 403 and code(answer) == "signature_kind_required", (
                voucher_kind,
                wanted,
            )
        # a kind the request claims beyond what was signed is refused: the subject names the kind
        if wanted != "biometric":
            _, public = new_key()
            made = challenge(
                client, auth(new_token), action="add_key", key_id=f"x-{i}", public_key=public, kind=wanted
            )
            body = {"key_id": f"x-{i}", "public_key": public, "kind": "biometric", "nonce": made["nonce"],
                    "signature": sign(voucher, made["canonical"]), "signer_key_id": voucher_id}  # fmt: skip
            assert client.post("/v1/phone/keys", json=body, headers=auth(new_token)).status_code == 403


@pytest.mark.parametrize("minimum", KINDS)
def test_property_a_device_may_always_leave(client: Any, db: psycopg.Connection, minimum: str) -> None:
    """Whatever the policy, and even holding the only presence-or-better key, a device leaves by itself
    (`DELETE /v1/devices/me`) with its token alone."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, phone_id, "face", "biometric")
    cli_id, cli_token, _ = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, minimum, **dict.fromkeys(signing.FLOORED, "biometric"))
    assert client.delete("/v1/devices/me", headers=auth(cli_token)).status_code == 204
    assert client.delete("/v1/devices/me", headers=auth(phone_token)).status_code == 204
    revoked = db.execute("SELECT count(*) FROM devices WHERE revoked_at IS NOT NULL").fetchone()
    assert revoked == (2,) and cli_id


def vouched_key(
    db: psycopg.Connection, device_id: str, key_id: str, kind: str, voucher: str
) -> ec.EllipticCurvePrivateKey:
    """`stored_key`, vouched for by the device `voucher` (its end deletes this key)."""
    private = stored_key(db, device_id, key_id, kind)
    db.execute(
        "UPDATE phone_keys SET vouched_by = %s, proof = 'vouch:x' WHERE key_id = %s",
        (uuid.UUID(voucher), key_id),
    )
    return private


def test_revoking_a_device_needs_a_key_at_least_as_strong_as_its_keys(
    client: Any, db: psycopg.Connection
) -> None:
    """The iPhone's biometric key is revoked only by a biometric key: a presence key and a computer's device
    key are refused (403 `signature_kind_required`), whatever the `keys` floor; another biometric key may."""
    phone_id, _, _ = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, phone_id, "face", "biometric")
    ipad_id, ipad_token, _ = pair_v2_key(db, "iPad", "ios")
    ipad = stored_key(db, ipad_id, "ipad-face", "presence")
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    weaker = revoke(client, ipad_token, ipad, "ipad-face", phone_id)
    assert weaker.status_code == 403 and code(weaker) == "signature_kind_required"
    assert weaker.json()["error"]["required"] == "biometric"
    assert code(revoke(client, cli_token, cli_key, own(cli_id), phone_id)) == "signature_kind_required"
    other_id, other_token, _ = pair_v2_key(db, "Other iPhone", "ios")
    other = stored_key(db, other_id, "other-face", "biometric")
    assert revoke(client, other_token, other, "other-face", phone_id).status_code == 204
    told = [r[0] for r in db.execute("SELECT text FROM notifications").fetchall()]
    assert any(phone_id in t and "iPhone" in t for t in told), told


def test_the_last_strong_key_is_not_revocable_while_the_minimum_is_above_device(
    client: Any, db: psycopg.Connection
) -> None:
    """The iPhone vouched for the iPad's biometric key: revoking the iPhone deletes it too, so with the
    minimum
    at `presence` the iPad's revocation of the iPhone would leave no strong key (409 `last_strong_key`); at
    `device` everywhere it goes through; with a third, independent strong key it goes through too."""
    phone_id, _, _ = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, phone_id, "face", "biometric")
    ipad_id, ipad_token, _ = pair_v2_key(db, "iPad", "ios")
    ipad = vouched_key(db, ipad_id, "ipad-face", "biometric", phone_id)
    set_policy(db, "presence")
    last = revoke(client, ipad_token, ipad, "ipad-face", phone_id)
    assert last.status_code == 409 and code(last) == "last_strong_key", last.text
    assert db.execute("SELECT revoked_at FROM devices WHERE id = %s", (uuid.UUID(phone_id),)).fetchone() == (
        None,
    )
    set_policy(db, "device", send="presence")  # a floor above device: still refused
    assert code(revoke(client, ipad_token, ipad, "ipad-face", phone_id)) == "last_strong_key"
    third_id, _, _ = pair_v2_key(db, "Old iPhone", "ios")
    stored_key(db, third_id, "old-face", "presence")
    set_policy(db, "presence")
    assert revoke(client, ipad_token, ipad, "ipad-face", phone_id).status_code == 204
    assert db.execute("SELECT count(*) FROM phone_keys WHERE key_id = 'ipad-face'").fetchone() == (0,)


def test_at_device_everywhere_the_last_strong_key_may_go(client: Any, db: psycopg.Connection) -> None:
    phone_id, _, _ = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, phone_id, "face", "biometric")
    ipad_id, ipad_token, _ = pair_v2_key(db, "iPad", "ios")
    ipad = vouched_key(db, ipad_id, "ipad-face", "biometric", phone_id)
    set_policy(db, "device")
    assert revoke(client, ipad_token, ipad, "ipad-face", phone_id).status_code == 204


def test_last_strong_key_inside_the_revocation(client: Any, db: psycopg.Connection) -> None:
    """The check itself, in the revocation's transaction: the only strong key's device is refused while the
    policy asks more than `device`; a device that vouched for the only strong key is refused too (its end
    deletes it); another strong key left lets both go."""
    import asyncio

    from tests.conftest import dsn

    phone_id, _, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "biometric")
    set_policy(db, "presence")
    now = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)

    def check(device_id: str) -> None:
        async def go() -> None:
            async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
                async with conn.transaction():
                    await signing_policy.refuse_last_strong(conn, uuid.UUID(device_id), now)

        asyncio.run(go())

    with pytest.raises(PisaError) as refused:
        check(phone_id)
    assert refused.value.code == "last_strong_key" and refused.value.http_status == 409
    voucher_id, _, _ = pair_v2_key(
        db, "Old iPhone", "ios"
    )  # it vouched for the iPhone's key, then lost its own
    db.execute("UPDATE phone_keys SET vouched_by = %s WHERE key_id = 'face'", (uuid.UUID(voucher_id),))
    with pytest.raises(PisaError):
        check(voucher_id)
    ipad_id, _, _ = pair_v2_key(db, "iPad", "ios")
    stored_key(db, ipad_id, "ipad", "presence")
    check(phone_id)
    check(voucher_id)
    assert face


def test_idle_expiry_signs_out_a_computer_and_spares_the_only_strong_key(
    client: Any, db: psycopg.Connection, clock: Any
) -> None:
    """30 days unseen: a computer is signed out at its next session (401 `device_revoked`, every device told
    by its name and id); a phone never; a computer that holds the only presence-or-better key never."""
    laptop_id, _, laptop = pair_v2_key(db, "Laptop", "cli")
    keeper_id, _, keeper = pair_v2_key(db, "Desktop", "cli")
    phone_id, _, phone = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, keeper_id, "desk-face", "presence")  # vouched once by a phone that is gone
    real = datetime.now(UTC)  # sessions run on the wall clock, as their hour does
    old = real - timedelta(days=31)
    db.execute("UPDATE devices SET last_seen_at = %s", (old,))

    def session(device_id: str, key: Any) -> Any:
        nonce = client.get("/v1/devices/session/nonce", params={"deviceId": device_id}).json()["nonce"]
        signature = key.sign(pairing_rules.session_text(device_id, nonce), ec.ECDSA(hashes.SHA256()))
        body = {"deviceId": device_id, "nonce": nonce, "signature": pairing_rules.b64url(signature)}
        return client.post("/v1/devices/session", json=body)

    gone = session(laptop_id, laptop)
    assert gone.status_code == 401 and code(gone) == "device_revoked", gone.text
    assert "30 days" in gone.json()["error"]["message"]
    assert session(keeper_id, keeper).status_code == 200  # the only strong key's device: spared
    assert session(phone_id, phone).status_code == 200  # a phone: never
    told = [r[0] for r in db.execute("SELECT text FROM notifications").fetchall()]
    assert any(laptop_id in t and "Laptop" in t for t in told), told
    fresh_id, _, fresh = pair_v2_key(db, "Fresh", "cli")
    db.execute(
        "UPDATE devices SET last_seen_at = %s WHERE id = %s",
        (real - timedelta(days=29), uuid.UUID(fresh_id)),
    )
    assert session(fresh_id, fresh).status_code == 200


# --- SG-2, challenge_subject, SG-1b -------------------------------------------------------------------
def test_sg2_another_device_s_key_id_is_refused_even_with_its_private_key(
    client: Any, db: psycopg.Connection
) -> None:
    """A stored key is bound to the device that holds it: device B presenting A's stored key (or A's signer
    row, `device-<A>`), even signed with A's private key, is refused on B's session."""
    a_id, a_token, a_device = pair_v2_key(db, "Phone A", "ios")
    a_face = stored_key(db, a_id, "a-face", "biometric")
    db.execute(
        "INSERT INTO phone_keys (key_id, public_key, device_id, created_at, kind, proof) SELECT %s, "
        "public_key, %s, now(), 'device', 'signer' FROM phone_keys WHERE key_id = 'a-face'",
        (own(a_id), uuid.UUID(a_id)),
    )  # A's signer row, as `pisa pair --signer` left one
    b_id, b_token, _ = pair_v2_key(db, "Laptop B", "cli")
    assert code(erase(client, b_token, a_face, "a-face")) == "biometric_required"
    assert code(erase(client, b_token, a_device, own(a_id))) == "biometric_required"
    assert erase(client, a_token, a_face, "a-face").status_code == 202  # on its own device it signs
    assert b_id


def test_challenge_subject_binds_the_device_that_signs(client: Any, db: psycopg.Connection, ran: Any) -> None:
    """E1: an approval is the user's, not a device's; its challenge binds the device that asks for it and will
    sign. Another device's challenge cannot be spent on this device, and the phone that asks signs its own."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "biometric")
    ipad_id, ipad_token, _ = pair_v2_key(db, "iPad", "ios")
    ipad = stored_key(db, ipad_id, "ipad-face", "biometric")
    approval_id = make_approval(client, phone_id)  # raised on the iPhone
    made = challenge(client, auth(ipad_token), action="approval", approval_id=approval_id,
                     interrupt_id=f"int-{approval_id}")  # fmt: skip
    assert f"\ndevice={ipad_id}\n" in made["canonical"]  # the iPad asked: it binds the iPad
    digest = made["canonical"].split("digest=")[1].split("\n")[0]
    body = {"decision": "approve", "auth": "biometric", "digest": digest, "nonce": made["nonce"],
            "signature": sign(ipad, made["canonical"]), "keyId": "ipad-face"}  # fmt: skip
    on_phone = client.post(f"/v1/approvals/{approval_id}/resume", headers=auth(phone_token), json=body)
    assert on_phone.status_code == 401  # the iPad's challenge, resumed on the iPhone: refused, nonce spent
    signed_by_ipad = approve(client, ipad_token, ipad, "ipad-face", approval_id)
    assert signed_by_ipad.status_code == 200, signed_by_ipad.text  # the iPad's own: accepted
    assert face and len(ran) == 1


def test_a_signed_approval_records_the_key_s_kind(client: Any, db: psycopg.Connection, ran: Any) -> None:
    """SG-1b: `decided_auth = 'signed'` and the signing key's real kind, never a blanket biometric."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    presence = stored_key(db, phone_id, "face", "presence")
    first = make_approval(client, phone_id)
    assert approve(client, phone_token, presence, "face", first).status_code == 200
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    second = make_approval(client, cli_id)
    assert approve(client, cli_token, cli_key, own(cli_id), second).status_code == 200
    rows = dict(
        db.execute(
            "SELECT id::text, (decided_auth, decided_key_kind) FROM approvals WHERE id = ANY(%s)",
            ([uuid.UUID(first), uuid.UUID(second)],),
        ).fetchall()
    )
    assert rows[first] == ("signed", "presence") and rows[second] == ("signed", "device")
    third = make_approval(client, cli_id)
    set_policy(db, "presence")
    refused = approve(client, cli_token, cli_key, own(cli_id), third)
    assert refused.status_code == 403 and code(refused) == "signature_kind_required"


# --- App Attest -----------------------------------------------------------------------------------------
def test_app_attest_proves_presence_and_biometric(client: Any, db: psycopg.Connection) -> None:
    apple = FakeApple()
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    _, made = attested(client, auth(phone_token), apple, "se-bio", "biometric")
    assert made.status_code == 201, made.text
    assert made.json()["kind"] == "biometric" and made.json()["proof"] == "attest"
    row = db.execute(
        "SELECT kind, proof, attested_at IS NOT NULL, attest_receipt FROM phone_keys WHERE key_id = 'se-bio'"
    ).fetchone()
    assert row == ("biometric", "attest", True, b"synthetic-receipt")
    told = [r[0] for r in db.execute("SELECT text FROM notifications").fetchall()]
    assert any(phone_id in t for t in told), told
    # the one-time offer to raise (the server is at device): once only
    offers = [t for t in told if "Firma" in t or "Signing" in t]
    assert len(offers) == 1, told
    assert policy(client, phone_token)["suggest_raise"] is True
    assert policy(client, phone_token)["minimum"] == "device"  # never raised for them


def test_a_first_strong_key_needs_app_attest(client: Any, db: psycopg.Connection) -> None:
    """A client's claim alone never raises a kind: `biometric` without App Attest or a vouch is refused, and
    with no proof the first key is `device`."""
    _, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    _, public = new_key()
    claimed = client.post("/v1/phone/keys", json={"key_id": "k1", "public_key": public, "kind": "biometric"},
                          headers=auth(phone_token))  # fmt: skip
    assert claimed.status_code == 400 and "needs a proof" in claimed.json()["error"]["message"]
    plain = client.post(
        "/v1/phone/keys", json={"key_id": "k1", "public_key": public}, headers=auth(phone_token)
    )
    assert plain.status_code == 201 and plain.json()["kind"] == "device" and plain.json()["proof"] == "none"


@pytest.mark.parametrize(
    ("broken", "why"),
    [
        ({"counter": 1}, "counter"),
        ({"aaguid": app_attest.AAGUID_DEVELOPMENT}, "aaguid"),
        ({"category": 3}, "category"),
        ({"receipt": b""}, "receipt"),
        ({"nonce": b"\x00" * 32}, "nonce"),
        ({"app_id": "OTHERTEAM.com.example.other"}, "rp_id"),
        ({"key_identifier": b"\x01" * 32}, "credential_id"),
    ],
)
def test_an_attestation_that_breaks_one_of_apple_s_checks_is_refused(
    client: Any, db: psycopg.Connection, broken: dict[str, Any], why: str
) -> None:
    apple = FakeApple()
    _, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    client.app.state.runtime.autopilot.keys._attest = apple.config()
    _, public = new_key()
    made = challenge(
        client, auth(phone_token), action="attest", key_id="se", public_key=public, kind="presence"
    )
    attestation, attest_key_id = apple.attest(made["canonical"], **broken)
    body = {"key_id": "se", "public_key": public, "kind": "presence", "attestation": attestation,
            "attest_key_id": attest_key_id, "attest_nonce": made["nonce"]}  # fmt: skip
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 400, (why, refused.text)
    assert db.execute("SELECT count(*) FROM phone_keys").fetchone() == (0,)


def test_an_attestation_binds_the_declared_kind_the_key_and_one_use(
    client: Any, db: psycopg.Connection
) -> None:
    """The declared kind and the key are in the client data App Attest signs: registering another kind, or
    another key, over it is refused; the challenge works once; another device cannot use it; a root other than
    the trusted one is refused."""
    apple = FakeApple()
    _, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    _, other_token, _ = pair_v2_key(db, "iPad", "ios")
    keys = client.app.state.runtime.autopilot.keys
    keys._attest = apple.config()
    _, public = new_key()
    made = challenge(
        client, auth(phone_token), action="attest", key_id="se", public_key=public, kind="presence"
    )
    assert "\nkind=presence\n" in made["canonical"] and made["canonical"].startswith("pisa-attest/1\n")
    attestation, attest_key_id = apple.attest(made["canonical"])
    body = {"key_id": "se", "public_key": public, "kind": "biometric", "attestation": attestation,
            "attest_key_id": attest_key_id, "attest_nonce": made["nonce"]}  # fmt: skip
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 400  # kind
    made = challenge(
        client, auth(phone_token), action="attest", key_id="se", public_key=public, kind="presence"
    )
    attestation, attest_key_id = apple.attest(made["canonical"])
    body |= {"kind": "presence", "attestation": attestation, "attest_key_id": attest_key_id,
             "attest_nonce": made["nonce"]}  # fmt: skip
    assert client.post("/v1/phone/keys", json=body, headers=auth(other_token)).status_code == 400  # device
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 400  # spent
    made = challenge(
        client, auth(phone_token), action="attest", key_id="se", public_key=public, kind="presence"
    )
    attestation, attest_key_id = FakeApple().attest(made["canonical"])  # another root
    body |= {"attestation": attestation, "attest_key_id": attest_key_id, "attest_nonce": made["nonce"]}
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 400
    made = challenge(
        client, auth(phone_token), action="attest", key_id="se", public_key=public, kind="presence"
    )
    attestation, attest_key_id = apple.attest(made["canonical"])
    body |= {"attestation": attestation, "attest_key_id": attest_key_id, "attest_nonce": made["nonce"]}
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 201


def test_attestations_are_rate_limited(client: Any, db: psycopg.Connection) -> None:
    _, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    _, public = new_key()
    body = {"action": "attest", "key_id": "se", "public_key": public, "kind": "presence"}
    for _ in range(phone_keys.ATTEST_PER_HOUR):
        assert client.post("/v1/phone/challenge", json=body, headers=auth(phone_token)).status_code == 200
    limited = client.post("/v1/phone/challenge", json=body, headers=auth(phone_token))
    assert limited.status_code == 429 and code(limited) == "rate_limited"


def test_a_server_without_the_app_s_id_attests_nothing(client: Any, db: psycopg.Connection) -> None:
    apple = FakeApple()
    _, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    _, made = attested(client, auth(phone_token), apple, "se", "presence")
    assert made.status_code == 201
    client.app.state.runtime.autopilot.keys._attest = None
    _, public = new_key()
    c = challenge(
        client, auth(phone_token), action="attest", key_id="se2", public_key=public, kind="presence"
    )
    attestation, attest_key_id = apple.attest(c["canonical"])
    body = {"key_id": "se2", "public_key": public, "kind": "presence", "attestation": attestation,
            "attest_key_id": attest_key_id, "attest_nonce": c["nonce"]}  # fmt: skip
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 400 and "PISA_APNS_TEAM_ID" in refused.json()["error"]["message"]


# --- the fresh install, migration, discovery ------------------------------------------------------------
def test_an_empty_store_lets_an_unsigned_op_through_only_at_device(
    client: Any, db: psycopg.Connection
) -> None:
    """Before any key: unsigned account changes pass while the policy asks `device` (today's fresh install),
    and are refused when it asks more (a store emptied under a raised policy fails closed)."""
    cli_id, cli_token, _ = pair_v2_key(db, "Laptop", "cli")
    keys = client.app.state.runtime.autopilot.keys
    target = f"openai:{'0' * 64}"
    assert (
        client.portal.call(
            lambda: keys.guard("provider_key", target, None, None, None, device_id=uuid.UUID(cli_id))
        )
        is None
    )
    set_policy(db, "presence")
    with pytest.raises(PisaError) as refused:
        client.portal.call(
            lambda: keys.guard("provider_key", target, None, None, None, device_id=uuid.UUID(cli_id))
        )
    assert refused.value.code == "biometric_required"
    assert cli_token


@pytest.mark.parametrize("strong", [False, True])
def test_the_migration_keeps_a_headless_server_at_device(
    own_database_url: str,  # noqa: F811 (the fixture)
    strong: bool,
    monkeypatch: Any,
) -> None:
    """0042 on a server with no Face ID key: `device` everywhere (no lockout, signing keeps working); with
    one:
    `presence`, and sends, money, keys, the policy and erasure at `presence`. Signer rows become `device`,
    Face
    ID keys `biometric` (`migrated`), signed approvals `signed`."""
    every = runner.load_migrations()
    before = [m for m in every if m.version < 42]
    monkeypatch.setattr(runner, "load_migrations", lambda: before)
    runner.migrate(own_database_url)
    with psycopg.connect(own_database_url, autocommit=True) as conn:
        phone, cli = uuid.uuid4(), uuid.uuid4()
        for device, platform in ((phone, "ios"), (cli, "cli")):
            conn.execute(
                "INSERT INTO devices (id, name, platform, created_at, paired_via) VALUES "
                "(%s, 'x', %s, now(), 'host')",
                (device, platform),
            )
        conn.execute(
            "INSERT INTO phone_keys (key_id, public_key, device_id, created_at, kind) VALUES "
            "(%s, '\\x04', %s, now(), 'signer')",
            (own(str(cli)), cli),
        )
        if strong:
            conn.execute(
                "INSERT INTO phone_keys (key_id, public_key, device_id, created_at, kind) VALUES "
                "('face', '\\x04', %s, now(), 'biometric')",
                (phone,),
            )
    monkeypatch.setattr(runner, "load_migrations", lambda: every)
    assert runner.migrate(own_database_url) == [m.name for m in every if m.version >= 42]
    with psycopg.connect(own_database_url) as conn:
        minimum, floors, version = conn.execute(
            "SELECT minimum, floors, version FROM signing_policy"
        ).fetchone()  # type: ignore[misc]
        keys = dict(conn.execute("SELECT key_id, (kind, proof) FROM phone_keys").fetchall())
    assert version == 1
    if strong:
        assert minimum == "presence"
        assert floors == {
            "send": "presence", "money": "presence", "egress": "presence", "caps_raise": "device",
            "ai_tier": "device", "saved_approval": "device", "keys": "presence", "policy": "presence",
            "erase": "presence",
        }  # fmt: skip
        assert keys["face"] == ("biometric", "migrated")
    else:
        assert minimum == "device" and set(floors.values()) == {"device"}
    assert keys[own(str(cli))] == ("device", "migrated")


def test_policy_route_readyz_and_discovery(client: Any, db: psycopg.Connection) -> None:
    _, token, _ = pair_v2_key(db, "Laptop", "cli")
    got = policy(client, token)
    assert got["minimum"] == "device" and got["version"] >= 1 and got["pending"] is None
    assert set(got["required"]) == set(signing.CLASSES) and got["strongest_enrolled"] == "device"
    assert client.get("/readyz").json()["signing"] == "device"
    features = client.get("/v1/server").json()["features"]
    assert {"id": "signing.policy", "version": 1} in features


# --- SG-3, SG-4: egress and autonomy -----------------------------------------------------------------
def test_lowering_the_minimum_to_device_leaves_egress_at_presence() -> None:
    """SG-3: a server with a Face ID key starts with `egress` at presence; lowering the minimum to `device`
    opens `account` changes only, never where the user's words go. A headless server is at `device`."""
    strong = signing.initial(True)
    lowered = signing.apply(strong, signing.parse_change("device", None))
    assert lowered.required("account") == "device" and lowered.required("egress") == "presence"
    for op in ("model_server", "ai_slot", "provider_key", "place_key", "connector", "connector_credential",
               "connector_consent", "google_connect", "google_credentials"):  # fmt: skip
        assert lowered.required(signing.class_of("device", op)) == "presence", op
    assert signing.initial(False).required("egress") == "device"


def test_a_device_key_cannot_add_a_model_server_under_the_default_floors(
    client: Any, db: psycopg.Connection
) -> None:
    """SG-3: the default floors with the minimum lowered to `device` (the way back for a computer): a stolen
    computer still cannot add a model server, set a slot's model or store a provider key, so it copies no
    conversation out. The phone's presence key can."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face = stored_key(db, phone_id, "face", "presence")
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "device", **{c: "presence" for c in signing.STRONG_FLOORS})
    body = '{"type":"openai_compatible","id":"lab-gpu","base_url":"http://192.0.2.20:8000/v1"}'
    target = f"lab-gpu:{hashlib.sha256(body.encode()).hexdigest()}"

    def add(token: str, key: Any, key_id: str) -> Any:
        headers = device_headers(client, auth(token), key, "model_server", target, key_id)
        return client.post(
            "/v1/ai/providers", content=body, headers=headers | {"content-type": "application/json"}
        )

    refused = add(cli_token, cli_key, own(cli_id))
    assert refused.status_code == 403 and code(refused) == "signature_kind_required", refused.text
    assert refused.json()["error"]["required"] == "presence"
    assert add(phone_token, face, "face").status_code in (200, 201)


def test_an_autonomy_level_is_a_send_and_google_s_saved_read_is_floored_at_presence(
    client: Any, db: psycopg.Connection
) -> None:
    """SG-4: a standing yes to act includes sends, so an autonomy level needs the `send` floor; Google's
    read-only saved approval stays `saved_approval`, at the minimum."""
    assert signing.class_of("autonomy") == "send"
    assert signing.class_of("device", "google_saved_approval") == "saved_approval"
    strong = signing.apply(signing.initial(True), signing.parse_change("device", None))
    assert strong.required("send") == "presence" and strong.required("saved_approval") == "device"
    cli_id, cli_token, cli_key = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "device", send="presence")
    made = challenge(client, auth(cli_token), action="autonomy", type="calendar_move", level="tell")
    assert made["floor"] == "presence"
    body = {"level": "tell", "nonce": made["nonce"], "signature": sign(cli_key, made["canonical"]),
            "key_id": own(cli_id)}  # fmt: skip
    refused = client.post("/v1/autonomy/calendar_move", json=body, headers=auth(cli_token))
    assert refused.status_code == 403 and code(refused) == "signature_kind_required"
    saved = challenge(
        client, auth(cli_token), action="device", op="google_saved_approval", target="gmail:p-1"
    )
    assert saved["floor"] == "presence"  # Google's saved approval alone is floored at presence (below)
    promotion = challenge(
        client, auth(cli_token), action="device", op="perception_key_promotion", target="on"
    )
    assert promotion["floor"] == "device"  # the class shares `saved_approval`, and keeps the minimum


def test_google_s_saved_approval_needs_presence_whatever_the_policy_and_the_promotion_does_not(
    client: Any, db: psycopg.Connection
) -> None:
    """Only the op `google_saved_approval` asks at least `presence`, even with every value at `device`; the
    class `saved_approval` is not raised, so `perception_key_promotion` keeps the minimum."""
    _, cli_token, _ = pair_v2_key(db, "Laptop", "cli")
    set_policy(db, "device")
    for op, target, floor in (
        ("google_saved_approval", "gmail:p-1", "presence"),
        ("perception_key_promotion", "on", "device"),
    ):
        made = challenge(client, auth(cli_token), action="device", op=op, target=target)
        assert made["floor"] == floor, op
    assert signing.class_of("device", "google_saved_approval") == "saved_approval"
    assert signing.class_of("device", "perception_key_promotion") == "saved_approval"
    assert signing.OP_FLOORS == {"google_saved_approval": "presence"}


# --- every new key is told -----------------------------------------------------------------------------
def _told(db: psycopg.Connection, device_id: str) -> list[str]:
    rows = db.execute("SELECT text FROM notifications ORDER BY created_at").fetchall()
    return [t for (t,) in rows if device_id in t and ("key was added" in t or "aggiunta una chiave" in t)]


def test_every_new_key_is_told_to_every_device(client: Any, db: psycopg.Connection) -> None:
    """`key_added` on every registration path: an unproven first key, an attested first strong key, a vouched
    key (the signer pairing's is in `test_pairing_review_fixes`)."""
    first_id, first_token, _ = pair_v2_key(db, "Old iPhone", "ios")
    _, public = new_key()
    made = client.post(
        "/v1/phone/keys", json={"key_id": "plain", "public_key": public}, headers=auth(first_token)
    )
    assert made.status_code == 201 and len(_told(db, first_id)) == 1
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    face, attested_made = attested(client, auth(phone_token), FakeApple(), "se", "biometric")
    assert attested_made.status_code == 201 and len(_told(db, phone_id)) == 1
    ipad_id, ipad_token, _ = pair_v2_key(db, "iPad", "ios")
    _, public = new_key()
    c = challenge(
        client, auth(ipad_token), action="add_key", key_id="ipad", public_key=public, kind="presence"
    )
    body = {"key_id": "ipad", "public_key": public, "kind": "presence", "nonce": c["nonce"],
            "signature": sign(face, c["canonical"]), "signer_key_id": "se"}  # fmt: skip
    assert client.post("/v1/phone/keys", json=body, headers=auth(ipad_token)).status_code == 201
    told = _told(db, ipad_id)
    assert len(told) == 1 and "iPad" in told[0]
    delivered_to_all = db.execute("SELECT count(*) FROM notifications WHERE device_id IS NOT NULL").fetchone()
    assert delivered_to_all == (0,)  # addressed to every device, none singled out


# --- a phone replaces its migrated Face ID key (0.1.12) --------------------------------------------------
# The rule (`phone_keys.register`, the locked step): a device that holds a key of `proof = 'migrated'` at
# presence or better registers one attested key with no vouch, once, in place of it. Each test below is a
# state the rule must not open (D-0112 section 2); every one is refused as before (403 `biometric_required`,
# 400 for a missing or broken proof).
def attest_body(
    client: Any, token: str, apple: FakeApple, key_id: str = "se", kind: str = "presence"
) -> tuple[ec.EllipticCurvePrivateKey, dict[str, Any]]:
    """What build 74 sends: the `attest` challenge, App Attest over it, the key. No vouch."""
    client.app.state.runtime.autopilot.keys._attest = apple.config()
    private, public = new_key()
    made = challenge(client, auth(token), action="attest", key_id=key_id, public_key=public, kind=kind)
    attestation, attest_key_id = apple.attest(made["canonical"])
    body = {"key_id": key_id, "public_key": public, "kind": kind, "attestation": attestation,
            "attest_key_id": attest_key_id, "attest_nonce": made["nonce"]}  # fmt: skip
    return private, body


def migrated_phone(db: psycopg.Connection, kind: str = "biometric") -> tuple[str, str]:
    """A host-paired iPhone with a Face ID key as the 0.1.10 migration left it, on a server at `presence`."""
    phone_id, phone_token, _ = pair_v2_key(db, "iPhone", "ios")
    stored_key(db, phone_id, "face-id", kind)
    set_policy(db, "presence")
    return phone_id, phone_token


def keys_of(db: psycopg.Connection, device_id: str) -> list[tuple[str, str, str]]:
    return db.execute(
        "SELECT key_id, kind, proof FROM phone_keys WHERE device_id = %s ORDER BY key_id",
        (uuid.UUID(device_id),),
    ).fetchall()


def test_a_phone_replaces_its_migrated_keys_once(client: Any, db: psycopg.Connection) -> None:
    phone_id, phone_token = migrated_phone(db, "biometric")
    stored_key(db, phone_id, "face-id-2", "presence")
    other_id, _, _ = pair_v2_key(db, "iPad", "ios")
    stored_key(db, other_id, "ipad-face", "biometric")
    before = db.execute("SELECT minimum, floors, version FROM signing_policy").fetchone()
    private, body = attest_body(client, phone_token, FakeApple())
    made = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert made.status_code == 201, made.text
    assert made.json()["kind"] == "presence" and made.json()["proof"] == "attest"
    assert keys_of(db, phone_id) == [("se", "presence", "attest")]  # both migrated keys are gone
    assert keys_of(db, other_id) == [("ipad-face", "biometric", "migrated")]  # another device's stays
    assert db.execute("SELECT minimum, floors, version FROM signing_policy").fetchone() == before
    assert db.execute("SELECT count(*) FROM signing_policy WHERE pending_id IS NOT NULL").fetchone() == (0,)
    assert erase(client, phone_token, private, "se").status_code == 202  # the new key signs
    _, again = attest_body(client, phone_token, FakeApple(), "se-2")
    second = client.post("/v1/phone/keys", json=again, headers=auth(phone_token))
    assert second.status_code == 403 and code(second) == "biometric_required"  # the door closed


def test_the_replacement_is_told_to_every_device(client: Any, db: psycopg.Connection) -> None:
    phone_id, phone_token = migrated_phone(db)
    _, body = attest_body(client, phone_token, FakeApple())
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 201
    told = [r[0] for r in db.execute("SELECT text FROM notifications").fetchall()]
    replaced = [
        t for t in told if phone_id in t and ("from before 0.1.10" in t or "precedente alla 0.1.10" in t)
    ]
    assert len(replaced) == 1 and "chiave che richiede la tua presenza, attestata" in replaced[0], (
        told
    )  # the suite's user is Italian
    assert not any("key was added" in t or "aggiunta una chiave" in t for t in told), (
        told
    )  # one notice, not two
    assert db.execute("SELECT count(*) FROM notifications WHERE device_id IS NOT NULL").fetchone() == (0,)


def test_the_replacement_takes_no_key_without_an_attestation_and_no_device_key(
    client: Any, db: psycopg.Connection
) -> None:
    phone_id, phone_token = migrated_phone(db)
    _, public = new_key()
    claimed = client.post("/v1/phone/keys", json={"key_id": "se", "public_key": public, "kind": "presence"},
                          headers=auth(phone_token))  # fmt: skip
    assert claimed.status_code == 400  # a kind with no proof
    plain = client.post(
        "/v1/phone/keys", json={"key_id": "se", "public_key": public}, headers=auth(phone_token)
    )
    assert plain.status_code == 403 and code(plain) == "biometric_required"  # a device key, no proof
    asked = client.post("/v1/phone/challenge", headers=auth(phone_token), json={
        "action": "attest", "key_id": "se", "public_key": public, "kind": "device"})  # fmt: skip
    assert asked.status_code == 400  # App Attest never proves a device key
    _, body = attest_body(client, phone_token, FakeApple(), "se2", "presence")
    broken = client.post("/v1/phone/keys", json=body | {"attest_nonce": "x"}, headers=auth(phone_token))
    assert broken.status_code == 400
    assert keys_of(db, phone_id) == [("face-id", "biometric", "migrated")]


def test_the_replacement_is_for_a_device_that_holds_a_migrated_strong_key(
    client: Any, db: psycopg.Connection
) -> None:
    migrated_phone(db)
    ipad_id, ipad_token, _ = pair_v2_key(db, "iPad", "ios")  # holds no key
    attested_id, attested_token, _ = pair_v2_key(db, "iPhone 2", "ios")
    stored_key(db, attested_id, "se-old", "presence")
    db.execute("UPDATE phone_keys SET proof = 'attest' WHERE key_id = 'se-old'")  # a proven key, not migrated
    weak_id, weak_token, _ = pair_v2_key(db, "iPhone 3", "ios")
    stored_key(db, weak_id, "weak", "device")  # a migrated key that is no stronger than a device key
    for who, token in ((ipad_id, ipad_token), (attested_id, attested_token), (weak_id, weak_token)):
        _, body = attest_body(client, token, FakeApple(), f"new-{who[:8]}")
        refused = client.post("/v1/phone/keys", json=body, headers=auth(token))
        assert refused.status_code == 403 and code(refused) == "biometric_required", who
    assert keys_of(db, ipad_id) == [] and keys_of(db, attested_id) == [("se-old", "presence", "attest")]
    assert keys_of(db, weak_id) == [("weak", "device", "migrated")]


def test_a_computer_gets_nothing_from_a_phone_s_migrated_key(client: Any, db: psycopg.Connection) -> None:
    phone_id, _ = migrated_phone(db)
    cli_id, cli_token, _ = pair_v2_key(db, "Laptop", "cli")
    _, body = attest_body(client, cli_token, FakeApple())
    refused = client.post("/v1/phone/keys", json=body, headers=auth(cli_token))
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert keys_of(db, cli_id) == [] and keys_of(db, phone_id) == [("face-id", "biometric", "migrated")]


def test_the_replacement_never_raises_a_kind(client: Any, db: psycopg.Connection) -> None:
    phone_id, phone_token = migrated_phone(db, "presence")
    stored_key(db, phone_id, "extra", "presence")
    _, body = attest_body(client, phone_token, FakeApple(), "se", "biometric")
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert [k[0] for k in keys_of(db, phone_id)] == ["extra", "face-id"]


@pytest.mark.parametrize(
    "policy_at",
    [{"floors": {"send": "biometric"}}, {"minimum": "biometric"}],
    ids=["a biometric floor", "a biometric minimum"],
)
def test_the_replacement_is_never_below_what_the_policy_asks(
    client: Any, db: psycopg.Connection, policy_at: dict[str, Any]
) -> None:
    phone_id, phone_token = migrated_phone(db, "biometric")
    set_policy(db, policy_at.get("minimum", "presence"), **policy_at.get("floors", {}))
    _, body = attest_body(client, phone_token, FakeApple(), "se", "presence")
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert keys_of(db, phone_id) == [("face-id", "biometric", "migrated")]
    _, body = attest_body(client, phone_token, FakeApple(), "se-bio", "biometric")  # as strong as it asks
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 201
    assert keys_of(db, phone_id) == [("se-bio", "biometric", "attest")]


def test_nothing_when_the_migrated_key_s_voucher_chain_has_a_revoked_device(
    client: Any, db: psycopg.Connection
) -> None:
    phone_id, phone_token = migrated_phone(db)
    gone_id, _, _ = pair_v2_key(db, "Old iPad", "ios")
    db.execute("UPDATE phone_keys SET vouched_by = %s WHERE key_id = 'face-id'", (uuid.UUID(gone_id),))
    db.execute("UPDATE devices SET revoked_at = now() WHERE id = %s", (uuid.UUID(gone_id),))
    _, body = attest_body(client, phone_token, FakeApple())
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert [k[0] for k in keys_of(db, phone_id)] == ["face-id"]


def test_nothing_when_the_migrated_keys_have_different_vouchers(client: Any, db: psycopg.Connection) -> None:
    phone_id, phone_token = migrated_phone(db)
    stored_key(db, phone_id, "face-id-2", "presence")
    voucher_id, _, _ = pair_v2_key(db, "iPad", "ios")
    db.execute("UPDATE phone_keys SET vouched_by = %s WHERE key_id = 'face-id-2'", (uuid.UUID(voucher_id),))
    _, body = attest_body(client, phone_token, FakeApple())
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert [k[0] for k in keys_of(db, phone_id)] == ["face-id", "face-id-2"]


def test_a_watch_and_a_review_device_get_no_replacement(client: Any, db: psycopg.Connection) -> None:
    migrated_phone(db)
    watch_id, watch_token, _ = pair_v2_key(db, "Watch", "watchos")
    stored_key(db, watch_id, "watch-face", "biometric")
    ios_id, ios_token, _ = pair_v2_key(db, "iPad", "ios")  # a watch can't ask for a challenge: an iPad does
    _, body = attest_body(client, ios_token, FakeApple(), "w")
    db.execute("UPDATE phone_challenges SET device_id = %s WHERE nonce = %s",
               (uuid.UUID(watch_id), body["attest_nonce"]))  # fmt: skip
    assert ios_id
    watch = client.post(
        "/v1/phone/keys", json=body, headers=auth(watch_token)
    )  # valid attestation: only the gate
    assert watch.status_code == 403 and code(watch) == "biometric_required"
    assert db.execute(
        "SELECT used_at IS NULL FROM phone_challenges WHERE nonce = %s", (body["attest_nonce"],)
    ).fetchone() == (True,)  # refused before the attestation was read
    review_id, review_token, _ = pair_v2_key(db, "Reviewer", "ios")
    stored_key(db, review_id, "review-face", "biometric")
    _, body = attest_body(client, review_token, FakeApple())
    db.execute("UPDATE devices SET review = true WHERE id = %s", (uuid.UUID(review_id),))
    review = client.post("/v1/phone/keys", json=body, headers=auth(review_token))
    assert review.status_code == 403 and code(review) == "biometric_required"
    assert keys_of(db, watch_id) == [("watch-face", "biometric", "migrated")]
    assert keys_of(db, review_id) == [("review-face", "biometric", "migrated")]


def test_two_replacements_at_once_let_exactly_one_through(client: Any, db: psycopg.Connection) -> None:
    from concurrent.futures import ThreadPoolExecutor

    phone_id, phone_token = migrated_phone(db)
    apple = FakeApple()
    bodies = [attest_body(client, phone_token, apple, f"se-{n}")[1] for n in range(2)]
    with ThreadPoolExecutor(2) as pool:
        answers = list(
            pool.map(lambda b: client.post("/v1/phone/keys", json=b, headers=auth(phone_token)), bodies)
        )
    assert sorted(a.status_code for a in answers) == [201, 403], [a.text for a in answers]
    assert [k[1:] for k in keys_of(db, phone_id)] == [("presence", "attest")]


def test_a_voucher_chain_two_levels_deep_with_a_revoked_device_gets_no_replacement(
    client: Any, db: psycopg.Connection
) -> None:
    """A's migrated key was vouched by B's device, whose key was vouched by C's device; C is revoked."""
    phone_id, phone_token = migrated_phone(db)
    b_id, _, _ = pair_v2_key(db, "iPad B", "ios")
    c_id, _, _ = pair_v2_key(db, "iPad C", "ios")
    stored_key(db, b_id, "b-face", "biometric")
    db.execute("UPDATE phone_keys SET vouched_by = %s WHERE key_id = 'b-face'", (uuid.UUID(c_id),))
    db.execute("UPDATE phone_keys SET vouched_by = %s WHERE key_id = 'face-id'", (uuid.UUID(b_id),))
    db.execute("UPDATE devices SET revoked_at = now() WHERE id = %s", (uuid.UUID(c_id),))
    _, body = attest_body(client, phone_token, FakeApple())
    refused = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert refused.status_code == 403 and code(refused) == "biometric_required"
    assert [k[0] for k in keys_of(db, phone_id)] == ["face-id"]


def test_the_new_key_inherits_the_voucher_and_dies_with_it(client: Any, db: psycopg.Connection) -> None:
    _, phone_token = migrated_phone(db)
    voucher_id, _, _ = pair_v2_key(db, "iPad", "ios")
    db.execute("UPDATE phone_keys SET vouched_by = %s WHERE key_id = 'face-id'", (uuid.UUID(voucher_id),))
    private, body = attest_body(client, phone_token, FakeApple())
    assert client.post("/v1/phone/keys", json=body, headers=auth(phone_token)).status_code == 201
    assert db.execute("SELECT vouched_by FROM phone_keys WHERE key_id = 'se'").fetchone() == (
        uuid.UUID(voucher_id),
    )
    assert erase(client, phone_token, private, "se").status_code == 202
    db.execute("UPDATE devices SET revoked_at = now() WHERE id = %s", (uuid.UUID(voucher_id),))
    refused = erase(client, phone_token, private, "se")  # its voucher is revoked: it signs nothing
    assert refused.status_code == 403 and code(refused) == "biometric_required"


def test_the_new_key_may_reuse_the_old_key_s_id(client: Any, db: psycopg.Connection) -> None:
    phone_id, phone_token = migrated_phone(db)
    _, body = attest_body(client, phone_token, FakeApple(), "face-id")
    made = client.post("/v1/phone/keys", json=body, headers=auth(phone_token))
    assert made.status_code == 201, made.text
    assert keys_of(db, phone_id) == [("face-id", "presence", "attest")]
