"""PK-2 (E1, 0.1.15): a presence key held is no presence proved. Under a policy stricter than `device` an
unsigned approve (a tap, a typed yes, a spoken yes) never counts, even from the iPhone that holds a presence
key: the signing sheet opens (`signature_needed`), or the resume is 403 `signature_kind_required`. A signed
yes passes. Every approve records the key kind that justified it (`decided_key_kind`; `device` for an
unsigned one at the device policy) and the policy in force (`decided_policy`);
migration 0045 makes the database refuse an
approved row without a signature under a recorded policy above `device`. Saying no stays unsigned."""

import uuid
from typing import Any

import psycopg
import pytest

from tests.phone_signing import decide, resume, signed_approval
from tests.test_signing_policy import set_policy
from tests.test_unsigned_approvals import email_card, status, told_states
from tests.test_unsigned_approvals import google as google  # the fixtures
from tests.test_unsigned_approvals import phone as phone


def decided(db: psycopg.Connection, approval_id: str) -> tuple[Any, ...]:
    return db.execute(
        "SELECT status, decided_auth, decided_key_kind, decided_policy FROM approvals WHERE id = %s",
        (uuid.UUID(approval_id),),
    ).fetchone()  # type: ignore[return-value]


def test_at_presence_the_phone_s_unsigned_tap_is_refused(client, db, google, phone) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    approval_id = email_card(client, db, google, phone_id)
    refused = decide(client, phone_auth, approval_id)
    assert refused.status_code == 403, refused.text
    error = refused.json()["error"]
    assert (error["code"], error["required"]) == ("signature_kind_required", "presence")
    assert status(db, approval_id) == "pending" and not google.sent


@pytest.mark.parametrize("spoken", [False, True])
def test_at_presence_the_phone_s_typed_or_spoken_yes_opens_the_signing_sheet(  # type: ignore[no-untyped-def]
    client, db, google, phone, monkeypatch, spoken
) -> None:
    set_policy(db, "presence")
    phone_id, _ = phone
    approval_id = email_card(client, db, google, phone_id)
    db.execute(  # read out whole just now, so a spoken yes is heard (and only the policy refuses it)
        "UPDATE approvals SET read_out_at = now(), payload = payload || '{\"heard\": true}' WHERE id = %s",
        (uuid.UUID(approval_id),),
    )
    told = told_states(client, monkeypatch)
    actions = client.app.state.runtime.actions
    client.portal.call(actions.answer, uuid.UUID(phone_id), "sì", "it-IT", [approval_id], None, None, spoken)
    assert told == [("signature_needed", {"required": "presence"})]
    assert status(db, approval_id) == "pending" and not google.sent


def test_at_presence_the_signed_yes_passes_and_records_kind_and_policy(client, db, google) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import pair_v2_key
    from tests.test_signing_policy import stored_key

    set_policy(db, "presence")
    phone_id, token, _ = pair_v2_key(db, "iPhone", "ios")
    private = stored_key(db, phone_id, "face", "presence")
    approval_id = email_card(client, db, google, phone_id)
    headers = {"Authorization": f"Bearer {token}"}
    body = signed_approval(client, headers, private, approval_id, "face")
    done = resume(client, headers, approval_id, body)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done" and len(google.sent) == 1
    assert decided(db, approval_id)[1:] == ("signed", "presence", "presence")


def test_at_device_the_unsigned_tap_keeps_working_and_records_device(client, db, google, phone) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "device")
    phone_id, phone_auth = phone
    approval_id = email_card(client, db, google, phone_id)
    done = decide(client, phone_auth, approval_id)
    assert done.status_code == 200, done.text
    assert decided(db, approval_id)[1:] == ("tap", "device", "device")


def test_at_presence_an_unsigned_reject_still_works_and_records_the_policy(client, db, google, phone) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "presence")
    phone_id, phone_auth = phone
    approval_id = email_card(client, db, google, phone_id)
    rejected = decide(client, phone_auth, approval_id, "reject")
    assert rejected.status_code == 200, rejected.text
    assert decided(db, approval_id) == ("rejected", "tap", None, "presence")


def test_the_database_refuses_an_unsigned_approval_under_a_recorded_policy_above_device(  # type: ignore[no-untyped-def]
    client, db, google, phone
) -> None:
    phone_id, _ = phone
    approval_id = uuid.UUID(email_card(client, db, google, phone_id))
    for policy in ("presence", "biometric"):
        with pytest.raises(psycopg.errors.CheckViolation):
            with db.transaction():
                db.execute(
                    "UPDATE approvals SET status = 'approved', decided_auth = 'tap', "
                    "decided_policy = %s WHERE id = %s",
                    (policy, approval_id),
                )
    with db.transaction():  # a policy of device, or none recorded, is not refused
        db.execute(
            "UPDATE approvals SET status = 'approved', decided_auth = 'tap', decided_policy = 'device' "
            "WHERE id = %s",
            (approval_id,),
        )
