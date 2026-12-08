"""Unsigned approvals bound to the signing policy (contract 2.8, security review SG-5): a yes that carries no
signature (a tap on the card over `POST /v1/approvals/{id}/resume`, `/v2/live` or `POST /v2/runs`, a tap in a
talk, a typed or spoken yes decided by code) approves only from a device that holds a key of at least the kind
the policy asks for the approval's class (`send`, or `money`); a weaker device gets 403
`signature_kind_required` with `required`, or the signing sheet (`signature_needed`), and nothing runs. Saying
no stays open to every device.

The first two fail on the line before it: at `presence`, a computer with only its device key approved a send
with a tap, and with a typed yes. The voice session's own-echo rule (`DeviceSession.said_by_pisa` →
`yes_by_code`) is pinned last."""

import uuid
from typing import Any

import psycopg
import pytest

from pisa.domain.talk import TAP_FACE_ID
from pisa.services import session as session_module
from pisa.services.talk_turns import tap_decision
from tests.actions_fake import ActionsGoogle, connect
from tests.assistant_env import set_settings
from tests.conftest import FakeModels, pair_v2_key, set_key
from tests.live_app import live
from tests.phone_signing import decide, resume, shown_digest, signed_approval
from tests.test_approvals import pending, run, thread
from tests.test_signing_policy import set_policy, stored_key


@pytest.fixture
def google(http_handler, db, secrets_key) -> ActionsGoogle:  # type: ignore[no-untyped-def]
    fake = ActionsGoogle()
    http_handler["handler"] = fake
    set_settings(db, {"language": "it-IT"})
    connect(db, secrets_key)
    return fake


PHONE_KEYS: dict[str, Any] = {}  # the iPhone's private key by device id, for a test that must sign (PK-2)


@pytest.fixture
def phone(db: psycopg.Connection) -> tuple[str, dict[str, str]]:
    """The user's iPhone, holding a presence key."""
    device_id, token, _ = pair_v2_key(db, "iPhone", "ios")
    PHONE_KEYS.clear()
    PHONE_KEYS[device_id] = stored_key(db, device_id, "face", "presence")
    return device_id, {"Authorization": f"Bearer {token}"}


@pytest.fixture
def cli(db: psycopg.Connection) -> tuple[str, dict[str, str]]:
    """A paired computer: its own device key only (a file on disk)."""
    device_id, token, _ = pair_v2_key(db, "Laptop", "cli")
    return device_id, {"Authorization": f"Bearer {token}"}


def email_card(client: Any, db: psycopg.Connection, google: ActionsGoogle, device_id: str) -> str:
    """A reply's send card (inside the thread: no signature of its own), asked in `device_id`'s
    conversation."""
    thread(google, db)
    run(client, client.app.state.runtime.actions.draft_reply, "Claudio", "Ciao, ci sono.")
    approval_id, requires_biometric = db.execute(
        "SELECT id, requires_biometric FROM approvals WHERE kind = 'email_send' AND status = 'pending'"
    ).fetchone()  # type: ignore[misc]
    assert requires_biometric is False
    db.execute("UPDATE approvals SET device_id = %s WHERE id = %s", (uuid.UUID(device_id), approval_id))
    return str(approval_id)


def status(db: psycopg.Connection, approval_id: str) -> str:
    return db.execute("SELECT status FROM approvals WHERE id = %s", (uuid.UUID(approval_id),)).fetchone()[0]  # type: ignore[index]


def typed(client: Any, device_id: str, words: str, approval_id: str) -> Any:
    """Their typed words in the conversation of `device_id`, read by code (`ActionsService.answer`)."""
    actions = client.app.state.runtime.actions
    return client.portal.call(
        actions.answer, uuid.UUID(device_id), words, "it-IT", [approval_id], None, None, False
    )


def told_states(client: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    told: list[tuple[str, dict[str, Any]]] = []

    async def state(key: Any, device_id: Any, state: str, by: str, **more: Any) -> None:
        told.append((state, more))

    monkeypatch.setattr(client.app.state.runtime.approvals, "_state", state)
    return told


# --- (1) a computer's tap at presence (fails first) --------------------------------------------------------


def test_at_presence_a_device_key_only_tap_approves_no_send(client, db, google, phone, cli) -> None:  # type: ignore[no-untyped-def]
    """SG-5: the card needs no signature of its own, but the policy asks `presence` for sends: a computer
    that holds only its device key taps Approve over the REST resume, `POST /v2/runs` and a talk, and is
    refused each time; nothing is sent and the card still waits."""
    set_policy(db, "presence")
    cli_id, cli_auth = cli
    approval_id = email_card(client, db, google, cli_id)
    refused = decide(client, cli_auth, approval_id)
    assert refused.status_code == 403, refused.text
    error = refused.json()["error"]
    assert (error["code"], error["required"]) == ("signature_kind_required", "presence")
    tap = {"decision": "approve", "auth": "tap", "digest": shown_digest(client, cli_auth, approval_id)}
    entry = {"interruptId": f"int-{approval_id}", "status": "resolved", "payload": tap}
    body = {"threadId": f"pisa-approval:{approval_id}", "runId": "run-sg5", "messages": [], "resume": [entry]}
    over_http = client.post("/v2/runs", headers=cli_auth, json=body)
    assert over_http.status_code == 200, over_http.text
    last = over_http.json()["events"][-1]
    assert (last["type"], last["code"]) == ("RUN_ERROR", "biometric_required")
    runtime = client.app.state.runtime
    line, done = client.portal.call(tap_decision, runtime, uuid.UUID(cli_id), approval_id, True, "it-IT")
    assert (line, done) == (TAP_FACE_ID["it-IT"], False)
    assert status(db, approval_id) == "pending" and not google.sent


def test_a_retry_is_checked_against_the_policy_now(client, db, google, cli) -> None:  # type: ignore[no-untyped-def]
    """The retry reuses the yes given under the policy of that day: after the policy is raised, an unsigned
    yes (decided at `device`) no longer counts, so the retry is refused and nothing is sent."""
    cli_id, cli_auth = cli
    approval_id = email_card(client, db, google, cli_id)
    google.send_refused = True
    failed = decide(client, cli_auth, approval_id).json()
    assert (failed["end_state"], failed["failure_code"], failed["retry_available"]) == (
        "failed",
        "not_done",
        True,
    )
    google.send_refused = False
    set_policy(db, "presence")
    refused = client.post(f"/v1/approvals/{approval_id}/retry", headers=cli_auth)
    assert refused.status_code == 403, refused.text
    error = refused.json()["error"]
    assert (error["code"], error["required"]) == ("signature_kind_required", "presence")
    assert not google.sent
    set_policy(db, "device")  # lowered again: the same retry now runs
    done = client.post(f"/v1/approvals/{approval_id}/retry", headers=cli_auth).json()
    assert done["end_state"] == "done" and len(google.sent) == 1


# --- (2) a computer's typed yes at presence (fails first) --------------------------------------------------


def test_at_presence_a_device_key_only_typed_yes_opens_the_signing_sheet(  # type: ignore[no-untyped-def]
    client, db, google, phone, cli, monkeypatch
) -> None:
    """The only card waiting, and the user's typed "sì" on the computer: decided by code, it would send. At
    `presence` the computer's key is too weak: nothing is decided, the card goes to `signature_needed` with
    the kind the policy asks, and nothing is sent."""
    set_policy(db, "presence")
    cli_id, _ = cli
    approval_id = email_card(client, db, google, cli_id)
    told = told_states(client, monkeypatch)
    said = typed(client, cli_id, "sì", approval_id)
    assert said == "Serve un sì firmato in pisa: è sul telefono."
    assert told == [("signature_needed", {"required": "presence"})]
    assert status(db, approval_id) == "pending" and not google.sent


# --- (3) the phone's tap at presence ----------------------------------------------------------------------


def test_at_presence_the_phone_holding_a_presence_key_needs_the_signature_not_a_tap(
    client, db, google, phone
) -> None:  # type: ignore[no-untyped-def]
    """PK-2 (was: one tap approved, as a presence key was held; SG-5 as accepted in 0.1.10): a key held
    proves nothing about this yes. The bare tap is refused, the signed yes sends."""
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    approval_id = email_card(client, db, google, phone_id)
    refused = decide(client, phone_auth, approval_id)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "signature_kind_required"
    body = signed_approval(client, phone_auth, PHONE_KEYS[phone_id], approval_id, "face")
    done = resume(client, phone_auth, approval_id, body)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done" and len(google.sent) == 1


# --- (4) a headless server at device -----------------------------------------------------------------------


def test_at_device_the_computer_s_tap_and_typed_yes_approve(client, db, google, cli) -> None:  # type: ignore[no-untyped-def]
    """A headless server (no presence key; the policy at `device` everywhere): the computer's own key is
    enough, so its tap and its typed yes each send."""
    set_policy(db, "device")
    cli_id, cli_auth = cli
    first = email_card(client, db, google, cli_id)
    tapped = decide(client, cli_auth, first)
    assert tapped.status_code == 200, tapped.text
    assert tapped.json()["status"] == "done" and len(google.sent) == 1
    run(client, client.app.state.runtime.actions.draft_reply, "Claudio", "Ciao, arrivo alle 9.")
    (second,) = [
        str(i) for (i,) in db.execute("SELECT id FROM approvals WHERE status = 'pending'").fetchall()
    ]
    db.execute("UPDATE approvals SET device_id = %s WHERE id = %s", (uuid.UUID(cli_id), uuid.UUID(second)))
    typed(client, cli_id, "sì", second)
    assert status(db, second) == "done" and len(google.sent) == 2


# --- (5) a no from any device -------------------------------------------------------------------------------


def test_at_presence_any_device_may_reject(client, db, google, phone, cli) -> None:  # type: ignore[no-untyped-def]
    """Saying no needs no key: the computer rejects with a tap, and with a typed "no"."""
    set_policy(db, "presence")
    cli_id, cli_auth = cli
    first = email_card(client, db, google, cli_id)
    rejected = decide(client, cli_auth, first, "reject")
    assert rejected.status_code == 200, rejected.text
    assert status(db, first) == "rejected"
    run(client, client.app.state.runtime.actions.draft_reply, "Claudio", "Ciao, arrivo alle 9.")
    (second,) = [
        str(i) for (i,) in db.execute("SELECT id FROM approvals WHERE status = 'pending'").fetchall()
    ]
    db.execute("UPDATE approvals SET device_id = %s WHERE id = %s", (uuid.UUID(cli_id), uuid.UUID(second)))
    typed(client, cli_id, "no", second)
    assert status(db, second) == "rejected" and not google.sent
    assert pending(client, cli_auth) == []


# --- the voice session: Pisa's own word heard back is never a yes by code -----------------------------------


def test_the_voice_session_passes_no_yes_by_code_for_pisa_s_own_word(  # type: ignore[no-untyped-def]
    client, db, secrets_key, fake_models: FakeModels, monkeypatch
) -> None:
    """On `/v2/live`, Pisa said "Va bene, …" and the microphone heard "va bene" back: the turn goes on with
    `yes_by_code` False (`DeviceSession.said_by_pisa`), so no approval is decided by it. The user's own
    spoken "sì", and a typed "va bene", are theirs: `yes_by_code` True."""
    device_id, token, _ = pair_v2_key(db, "iPhone", "ios", health=True)
    set_key(db, secrets_key)
    fake_models.default = "Va bene, ho preparato la risposta a Marco. La scheda è sul telefono."
    seen: list[tuple[str, bool]] = []
    answer = session_module.turns.answer

    async def spy(runtime: Any, device: Any, text: str, *args: Any, **kwargs: Any) -> Any:
        seen.append((text, kwargs["yes_by_code"]))
        return await answer(runtime, device, text, *args, **kwargs)

    monkeypatch.setattr(session_module.turns, "answer", spy)
    with live(client, token, device_id) as app:
        for words, source in (
            ("scrivi a Marco che arrivo", "phone_mic"),
            ("va bene", "phone_mic"),  # Pisa's own words, heard back
            ("sì", "phone_mic"),  # the user's own yes
            ("va bene", "typed"),  # typed: never an echo
        ):
            turn = app.say(words, source=source)
            app.reply()
            app.run_ends(turn["runId"])
    assert seen == [
        ("scrivi a Marco che arrivo", True),
        ("va bene", False),
        ("sì", True),
        ("va bene", True),
    ]
