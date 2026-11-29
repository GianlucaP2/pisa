"""Contract 2.6 on the server: the Google AI tier and the slot as signed device ops, the notices routes, the
`secrets_key_missing` code and `docsUrl` in discovery. Synthetic data and keys only."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg import sql

from pisa.db.pool import open_pool
from pisa.services import notifications, phone_notify
from tests.conftest import FAKE_KEY, dsn, pair_v2_key, seed_catalog, set_key
from tests.owner import owner_at
from tests.phone_signing import device_headers, register

TIER_LOG = "SELECT tier, previous, via, device_name FROM google_ai_tier_log ORDER BY id"


def _session(db: psycopg.Connection) -> tuple[str, dict[str, str], Any]:
    device_id, token, key = pair_v2_key(db, "iPhone", "ios")
    return device_id, {"Authorization": f"Bearer {token}"}, key


def _refused(response: Any) -> bool:
    return response.status_code == 403 and response.json()["error"]["code"] == "biometric_required"


# --- the Google AI tier is a signed declaration ----------------------------------------------------------


def test_widening_the_google_tier_is_signed_even_on_a_fresh_install(client, db) -> None:  # type: ignore[no-untyped-def]
    device_id, auth, key = _session(db)
    assert db.execute("SELECT count(*) FROM phone_keys").fetchone() == (0,)  # no Face ID key yet
    assert client.get("/v1/ai/google-tier", headers=auth).json() == {"tier": "unknown", "declared": None}
    assert _refused(client.put("/v1/ai/google-tier", headers=auth, json={"tier": "paid"}))
    assert db.execute(TIER_LOG).fetchall() == []
    # this device's own key signs it, for the tier it names and no other
    own = f"device-{device_id}"
    other = device_headers(client, auth, key, "google_ai_tier", "free_eea_own_use", key_id=own)
    assert _refused(client.put("/v1/ai/google-tier", headers=other, json={"tier": "paid"}))
    signed = device_headers(client, auth, key, "google_ai_tier", "paid", key_id=own)
    done = client.put("/v1/ai/google-tier", headers=signed, json={"tier": "paid"})
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["tier"] == "paid" and body["declared"]["previous"] == "unknown"
    assert body["declared"]["by"] == {"device_id": device_id, "device_name": "iPhone", "via": "device_key"}
    assert datetime.fromisoformat(body["declared"]["at"]).tzinfo is not None
    assert client.get("/v1/ai/google-tier", headers=auth).json() == body
    assert client.get("/v1/settings", headers=auth).json()["google_ai_tier"] == "paid"
    assert db.execute(TIER_LOG).fetchall() == [("paid", "unknown", "device_key", "iPhone")]


def test_lowering_the_google_tier_needs_no_signature_and_is_recorded(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    private = register(client, auth)  # a Face ID key: every signed op now needs it
    assert _refused(client.put("/v1/ai/google-tier", headers=auth, json={"tier": "paid"}))
    paid = client.put(
        "/v1/ai/google-tier",
        headers=device_headers(client, auth, private, "google_ai_tier", "paid"),
        json={"tier": "paid"},
    )
    assert paid.status_code == 200 and paid.json()["declared"]["by"]["via"] == "face_id"
    low = client.put("/v1/ai/google-tier", headers=auth, json={"tier": "free"})  # unsigned
    assert low.status_code == 200 and low.json()["tier"] == "free"
    assert low.json()["declared"]["by"]["via"] == "session"
    assert low.json()["declared"]["previous"] == "paid"
    assert client.put("/v1/ai/google-tier", headers=auth, json={"tier": "unknown"}).status_code == 200
    # unknown and free are both nothing: neither widens the other
    assert client.put("/v1/ai/google-tier", headers=auth, json={"tier": "free"}).status_code == 200
    # the same tier again changes and records nothing
    count = db.execute("SELECT count(*) FROM google_ai_tier_log").fetchone()
    assert client.put("/v1/ai/google-tier", headers=auth, json={"tier": "free"}).status_code == 200
    assert db.execute("SELECT count(*) FROM google_ai_tier_log").fetchone() == count
    assert [r[:2] for r in db.execute(TIER_LOG).fetchall()] == [
        ("paid", "unknown"), ("free", "paid"), ("unknown", "free"), ("free", "unknown"),
    ]  # fmt: skip


def test_the_own_use_tier_needs_both_answers_and_paid_over_it_is_signed(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    private = register(client, auth)

    def put(tier: str, body: dict[str, Any], signed: bool = True) -> Any:
        headers = device_headers(client, auth, private, "google_ai_tier", tier) if signed else auth
        return client.put("/v1/ai/google-tier", headers=headers, json=body)

    for declaration in (
        None,
        {"in_eea_ch_uk": True, "sole_user": False},
        {"in_eea_ch_uk": False, "sole_user": True},
    ):
        body = {"tier": "free_eea_own_use", **({"declaration": declaration} if declaration else {})}
        refused = put("free_eea_own_use", body)
        assert refused.status_code == 400 and refused.json()["error"]["code"] == "validation_failed"
    assert client.put("/v1/ai/google-tier", headers=auth, json={"tier": "maybe"}).status_code == 400
    own = put("free_eea_own_use", {"tier": "free_eea_own_use",
                                   "declaration": {"in_eea_ch_uk": True, "sole_user": True}})  # fmt: skip
    assert own.status_code == 200 and own.json()["tier"] == "free_eea_own_use"
    assert _refused(put("paid", {"tier": "paid"}, signed=False))  # own use to paid is signed
    assert put("paid", {"tier": "paid"}).status_code == 200
    own_use = {"tier": "free_eea_own_use", "declaration": {"in_eea_ch_uk": True, "sole_user": True}}
    # any change to the own-use tier is a declaration, `paid` included: unsigned is 403, signed is 200
    assert _refused(put("free_eea_own_use", own_use, signed=False))
    assert put("free_eea_own_use", own_use).status_code == 200
    assert (
        client.put("/v1/ai/google-tier", headers=auth, json={"tier": "free"}).status_code == 200
    )  # unsigned


def test_patch_settings_refuses_the_google_tier(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    refused = client.patch("/v1/settings", headers=auth, json={"google_ai_tier": "paid"})
    assert refused.status_code == 400
    error = refused.json()["error"]
    assert error["code"] == "validation_failed" and error["action"] == "Use PUT /v1/ai/google-tier"
    assert client.get("/v1/settings", headers=auth).json()["google_ai_tier"] == "unknown"
    assert client.patch("/v1/settings", headers=auth, json={"language": "en-US"}).status_code == 200


def test_the_tier_log_is_append_only(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    private = register(client, auth)
    headers = device_headers(client, auth, private, "google_ai_tier", "paid")
    assert client.put("/v1/ai/google-tier", headers=headers, json={"tier": "paid"}).status_code == 200
    for statement in ("UPDATE google_ai_tier_log SET tier = 'free'", "DELETE FROM google_ai_tier_log"):
        with pytest.raises(psycopg.errors.RestrictViolation):
            db.execute(statement)  # type: ignore[arg-type]


def test_the_google_connection_entry_carries_the_tier(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    private = register(client, auth)
    headers = device_headers(client, auth, private, "google_ai_tier", "paid")
    client.put("/v1/ai/google-tier", headers=headers, json={"tier": "paid"})
    entries = [
        e for c in client.get("/v1/connections", headers=auth).json()["categories"] for e in c["entries"]
    ]
    google = next(e for e in entries if e["id"] == "ai.google")
    assert google["tier"]["value"] == "paid" and google["tier"]["declared"]["by"]["via"] == "face_id"
    assert all(e.get("tier") is None for e in entries if e["id"] != "ai.google")


# --- a slot is signed ------------------------------------------------------------------------------------


def test_a_slot_change_is_signed_over_the_body_as_sent(client, db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    import hashlib

    _, auth, _ = _session(db)
    for provider in ("openai", "anthropic"):
        set_key(db, secrets_key, provider)
    seed_catalog(
        db,
        [
            {"ref": "openai:gpt-6-luna", "capabilities": ["tools"], "input": Decimal(1),
             "output": Decimal(1)},
            {"ref": "anthropic:claude-haiku-5-5", "capabilities": ["tools"], "input": Decimal(1),
             "output": Decimal(1)},
        ],
    )  # fmt: skip
    body = '{"model":"anthropic:claude-haiku-5-5","fallback":null}'

    def put(headers: dict[str, str], text: str = body, slot: str = "chat.conversation") -> Any:
        return client.put(
            f"/v1/ai/slots/{slot}", headers=headers | {"Content-Type": "application/json"}, content=text
        )

    # a fresh install: no Face ID key yet, so it works as it did
    assert put(auth).status_code == 200
    private = register(client, auth)
    assert _refused(put(auth))  # unsigned
    digest = hashlib.sha256(body.encode()).hexdigest()
    ok = put(device_headers(client, auth, private, "ai_slot", f"chat.conversation:{digest}"))
    assert ok.status_code == 200 and ok.json()["model"] == "anthropic:claude-haiku-5-5"
    # signed for the same slot and other bytes (the same JSON, spaced differently): refused
    spaced = '{"model": "anthropic:claude-haiku-5-5", "fallback": null}'
    assert _refused(
        put(device_headers(client, auth, private, "ai_slot", f"chat.conversation:{digest}"), spaced)
    )
    # signed for another slot, or for another op: refused
    assert _refused(put(device_headers(client, auth, private, "ai_slot", f"memory.embed:{digest}")))
    assert _refused(put(device_headers(client, auth, private, "model_server", f"chat.conversation:{digest}")))


def test_an_unknown_slot_is_refused_before_the_signature_is_spent(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    private = register(client, auth)
    body = '{"model":"openai:gpt-6-luna","fallback":null}'
    headers = device_headers(client, auth, private, "ai_slot", "no.such:" + "0" * 64)
    missing = client.put(
        "/v1/ai/slots/no.such", headers=headers | {"Content-Type": "application/json"}, content=body
    )
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    # the nonce was not spent: it still opens a signed request for that target
    nonce = headers["X-Pisa-Nonce"]
    assert db.execute("SELECT count(*) FROM phone_challenges WHERE nonce = %s", (nonce,)).fetchone() == (1,)


# --- notices ---------------------------------------------------------------------------------------------


def _notification(db: psycopg.Connection, **fields: Any) -> uuid.UUID:
    ident = uuid.uuid4()
    now = datetime.now(UTC)
    row: dict[str, Any] = {
        "id": ident, "kind": "reminder", "text": "Call the dentist", "lang": "en-US", "priority": "normal",
        "created_at": now, "queued_at": now,
    }  # fmt: skip
    row.update(fields)
    columns = sql.SQL(", ").join(sql.Identifier(k) for k in row)
    marks = sql.SQL(", ").join(sql.Placeholder() for _ in row)
    db.execute(
        sql.SQL("INSERT INTO notifications ({}) VALUES ({})").format(columns, marks), list(row.values())
    )
    return ident


def test_notices_list_the_queued_and_the_held_and_cancel_them(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    now = datetime.now(UTC)
    queued = _notification(db, text="Queued one", not_before=now + timedelta(hours=2))
    held = _notification(db, text="Held one", delivered_via="held", queued_at=now + timedelta(minutes=1))
    _notification(db, text="Delivered one", delivered_via="apns", delivered_at=now)
    pending = client.get("/v1/notices", headers=auth).json()
    assert [n["id"] for n in pending["notices"]] == [str(queued)] and pending["next_cursor"] is None
    notice = pending["notices"][0]
    assert notice["state"] == "queued" and notice["text"] == "Queued one" and notice["kind"] == "reminder"
    assert notice["source"] is None and notice["device_id"] is None
    assert abs(datetime.fromisoformat(notice["fire_at"]) - (now + timedelta(hours=2))) < timedelta(seconds=1)
    assert [n["id"] for n in client.get("/v1/notices?state=held", headers=auth).json()["notices"]] == [
        str(held)
    ]
    both = client.get("/v1/notices?state=all", headers=auth).json()["notices"]
    assert {n["id"] for n in both} == {str(queued), str(held)}

    # cancel the queued one: closed as never delivered, gone from the list, repeatable
    assert client.delete(f"/v1/notices/{queued}", headers=auth).status_code == 204
    row = db.execute(
        "SELECT delivered_via, delivered_at IS NOT NULL, cancelled_at IS NOT NULL FROM notifications "
        "WHERE id = %s", (queued,),
    ).fetchone()  # fmt: skip
    assert row == ("none", True, True)
    assert client.delete(f"/v1/notices/{queued}", headers=auth).status_code == 204
    assert client.get("/v1/notices", headers=auth).json()["notices"] == []
    # a held one goes the same way, and the quiet release no longer sees it
    assert client.delete(f"/v1/notices/{held}", headers=auth).status_code == 204
    assert db.execute(
        "SELECT count(*) FROM notifications WHERE delivered_via = 'held' AND delivered_at IS NULL"
    ).fetchone() == (0,)  # fmt: skip


def test_a_delivered_or_unknown_notice_cannot_be_cancelled(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    delivered = _notification(db, delivered_via="apns", delivered_at=datetime.now(UTC))
    gone = client.delete(f"/v1/notices/{delivered}", headers=auth)
    assert gone.status_code == 409 and gone.json()["error"]["code"] == "notice_delivered"
    assert db.execute("SELECT cancelled_at FROM notifications WHERE id = %s", (delivered,)).fetchone() == (
        None,
    )
    for ident in (str(uuid.uuid4()), "not-an-id", "local:rem-" + "0" * 32, "local:bad id"):
        missing = client.delete(f"/v1/notices/{ident}", headers=auth)
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found", ident
    assert client.get("/v1/notices", headers={}).status_code == 401


def test_notices_come_in_pages(client, db) -> None:  # type: ignore[no-untyped-def]
    _, auth, _ = _session(db)
    now = datetime.now(UTC)
    ids = [_notification(db, queued_at=now + timedelta(minutes=i)) for i in range(5)]
    first = client.get("/v1/notices?limit=2", headers=auth).json()
    second = client.get(f"/v1/notices?limit=2&cursor={first['next_cursor']}", headers=auth).json()
    last = client.get(f"/v1/notices?limit=2&cursor={second['next_cursor']}", headers=auth).json()
    got = [n["id"] for page in (first, second, last) for n in page["notices"]]
    assert got == [str(i) for i in ids] and last["next_cursor"] is None
    assert client.get("/v1/notices?cursor=%21%21", headers=auth).status_code == 400


def test_an_alert_on_the_phone_is_cancelled_by_a_mute(client, db) -> None:  # type: ignore[no-untyped-def]
    device_id, auth, _ = _session(db)
    due = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)  # a day after the suite's clock
    promise = uuid.uuid4()
    db.execute(
        "INSERT INTO pisa_promises (id, what, condition, due_at, lang, provenance, created_at) "
        "VALUES (%s, 'Call the dentist', 'time', %s, 'en-US', 'owner', %s)",
        (promise, due, datetime(2026, 10, 20, 10, 0, tzinfo=UTC)),
    )
    local = phone_notify.rules.reminder_id(promise)
    db.execute(
        "INSERT INTO device_notify_items (device_id, id, kind, fire_at, sig, revision, state, updated_at) "
        "VALUES (%s, %s, 'reminder', %s, 'sig', 1, 'scheduled', %s)",
        (device_id, local, due, datetime(2026, 10, 20, 10, 0, tzinfo=UTC)),
    )
    shown = client.get("/v1/notices?state=scheduled", headers=auth).json()["notices"]
    assert [n["id"] for n in shown] == [f"local:{local}"]
    assert shown[0]["state"] == "scheduled_on_phone" and shown[0]["kind"] == "reminder"
    assert (
        shown[0]["source"] == {"kind": "reminder", "id": str(promise)} and shown[0]["device_id"] == device_id
    )
    assert client.get("/v1/notices", headers=auth).json()["notices"] == []  # not a stored notice

    assert client.delete(f"/v1/notices/local:{local}", headers=auth).status_code == 204
    assert db.execute("SELECT id FROM notice_mutes").fetchall() == [(local,)]
    assert client.delete(f"/v1/notices/local:{local}", headers=auth).status_code == 204  # a repeat
    assert client.get("/v1/notices?state=scheduled", headers=auth).json()["notices"] == []
    # the reminder behind it is untouched
    assert db.execute("SELECT cancelled_at FROM pisa_promises WHERE id = %s", (promise,)).fetchone() == (
        None,
    )

    async def schedule() -> list[str]:
        async with await open_pool(dsn(db), max_size=2) as pool, pool.connection() as conn:
            items, _ = await phone_notify.desired(conn, datetime(2026, 10, 20, 11, 0, tzinfo=UTC), owner_at())
            return [i.id for i in items]

    assert local not in asyncio.run(schedule())  # the next schedule leaves it out: the phone gets a cancel

    # and a notice the server would send for it is stored already cancelled, never delivered
    async def enqueue() -> uuid.UUID:
        async with await open_pool(dsn(db), max_size=2) as pool, pool.connection() as conn:
            made, held = await notifications.enqueue(
                conn, kind="reminder", text="Call the dentist", lang="en-US",
                now=datetime(2026, 10, 20, 11, 0, tzinfo=UTC), timezone="Europe/Rome", local_id=local,
            )  # fmt: skip
            assert held is False
            return made

    made = asyncio.run(enqueue())
    row = db.execute(
        "SELECT delivered_via, cancelled_at IS NOT NULL FROM notifications WHERE id = %s", (made,)
    ).fetchone()
    assert row == ("none", True)


def test_a_phone_alert_that_already_fired_cannot_be_cancelled(client, db) -> None:  # type: ignore[no-untyped-def]
    device_id, auth, _ = _session(db)
    db.execute(
        "INSERT INTO device_notify_items (device_id, id, kind, fire_at, sig, revision, state, updated_at) "
        "VALUES (%s, 'rem-aa', 'reminder', %s, 'sig', 1, 'scheduled', now())",
        (device_id, datetime(2026, 10, 20, 10, 55, tzinfo=UTC)),  # the suite's clock is 11:00
    )
    late = client.delete("/v1/notices/local:rem-aa", headers=auth)
    assert late.status_code == 409 and late.json()["error"]["code"] == "notice_delivered"


# --- secrets_key_missing and docsUrl ---------------------------------------------------------------------


def test_a_route_that_seals_a_secret_says_so_without_the_secrets_key(  # type: ignore[no-untyped-def]
    app_settings, db, fake_models, clock
) -> None:
    from fastapi.testclient import TestClient

    from pisa.api.app import create_app
    from pisa.services.runtime import Runtime
    from tests.conftest import pair

    _, token = pair(db)
    auth = {"Authorization": f"Bearer {token}"}
    settings = app_settings.model_copy(update={"secrets_key": None})

    async def factory(s):  # type: ignore[no-untyped-def]
        return await Runtime.start(s, model_factory=fake_models, clock=clock)

    with TestClient(create_app(settings, runtime_factory=factory)) as c:
        got = c.put("/v1/ai/providers/openai/key", headers=auth, json={"key": FAKE_KEY})
    error = got.json()["error"]
    assert got.status_code == 409 and error["code"] == "secrets_key_missing"
    assert error["message"] == "PISA_SECRETS_KEY is not set on the server, so keys can't be stored encrypted."
    assert error["action"] == "Set PISA_SECRETS_KEY (see .env.example) and restart Pisa"


def test_discovery_carries_docs_url_only_when_the_operator_set_one(  # type: ignore[no-untyped-def]
    app_settings, db, fake_models, clock
) -> None:
    from fastapi.testclient import TestClient

    from pisa.api.app import create_app
    from pisa.services.runtime import Runtime

    def discovery(url: str | None) -> dict[str, Any]:
        settings = app_settings.model_copy(update={"docs_url": url})

        async def factory(s):  # type: ignore[no-untyped-def]
            return await Runtime.start(s, model_factory=fake_models, clock=clock)

        with TestClient(create_app(settings, runtime_factory=factory)) as c:
            return c.get("/v1/server").json()  # type: ignore[no-any-return]

    assert "docsUrl" not in discovery(None)
    assert discovery("https://docs.example.org/pisa/")["docsUrl"] == "https://docs.example.org/pisa/"


def test_docs_url_must_be_https(app_settings) -> None:  # type: ignore[no-untyped-def]
    base = app_settings.model_dump()
    kind = type(app_settings)
    assert kind.model_validate(base | {"docs_url": "  "}).docs_url is None
    assert kind.model_validate(base | {"docs_url": "https://docs.example.org/"}).docs_url
    for bad in ("http://docs.example.org", "docs.example.org", "https://" + "a" * 200):
        with pytest.raises(ValueError, match="PISA_DOCS_URL"):
            kind.model_validate(base | {"docs_url": bad})
