"""Natural voice and the budget: a free Gemini talk is never stopped by paid spending and books €0 on its own
budget; `conversation.budget_guard` (signed, either way) governs a paid talker's half-cap guard; raising an AI
cap is a signed device op. Synthetic data and keys only."""

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from psycopg.types.json import Jsonb
from pydantic import SecretStr

from pisa.domain.errors import PisaError
from pisa.infra.keys import KeyStore
from tests.conftest import FAKE_KEY, pair, pair_v2_key, talk_naturally
from tests.phone_signing import device_headers, register
from tests.test_live_talk import FakeLink, FakeTalker, Kind, Thought, _service

NOW = datetime(2026, 11, 4, 10, tzinfo=UTC)


class FakeGemini(FakeTalker):
    id = "gemini"
    name = "Gemini Live"
    key_provider = "google"
    default_voice = "Aoede"
    voices = ("Aoede",)
    usd_per_min = 0.023


def _spend_over_half_the_month(db: Any) -> None:
    db.execute(
        "INSERT INTO llm_calls (id, slot, model_ref, status, reserved_eur, cost_eur, price_known, trace_id, "
        "created_at) VALUES (gen_random_uuid(), 'chat.conversation', 'x:y', 'settled', 0, 15, true, 't', %s)",
        (datetime(2026, 11, 2, 10, tzinfo=UTC),),
    )  # €15 of the default €20 month, nothing today


def _setting(db: Any, **patch: Any) -> None:
    from pisa.domain import settings as rules

    row = db.execute("SELECT value FROM app_settings WHERE key = 'settings'").fetchone()
    current = rules.with_defaults(row[0] if row else None, language="it-IT")
    updated = rules.apply_patch(current, patch)
    db.execute(
        "INSERT INTO app_settings (key, value) VALUES ('settings', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (Jsonb(updated),),
    )


def _talk(db: Any, secrets_key: str, tier: str, **conversation: Any) -> str:
    """Open a Gemini Live talk (and end it) on a Google tier: "opened" or the refusal's code and reason."""
    device = uuid.UUID(pair(db)[0])
    talk_naturally(db, "gemini")
    _setting(db, google_ai_tier=tier, conversation=conversation)
    talker = FakeGemini()
    make, service_for = _service(db, talker, NOW)

    async def go() -> str:
        pool = await make()
        try:
            async with pool.connection() as conn:
                await KeyStore(SecretStr(secrets_key)).set(conn, "google", FAKE_KEY)
            service = service_for(pool, SecretStr(secrets_key))
            service._talkers = {"gemini": talker}

            async def link_for(rate: int) -> Any:
                return FakeLink()

            async def think(words: str, trace: str, yes_by_code: bool) -> Thought:
                return Thought("", Kind.SAY)

            try:
                session_id, _ = await service.open(
                    device, trigger="press", lang="it-IT", link_for=link_for, think=think
                )
            except PisaError as err:
                return str(err.extra.get("economy_reason") or err.code)
            assert service.end(session_id, device)
            await asyncio.gather(*service._tasks)
            return "opened"
        finally:
            await pool.close()

    return asyncio.run(go())


def test_a_free_gemini_talk_opens_over_half_the_month_and_books_nothing(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    _spend_over_half_the_month(db)
    assert _talk(db, secrets_key, "free_eea_own_use") == "opened"
    row = db.execute(
        "SELECT budget, reserved_eur, cost_eur, status FROM llm_calls WHERE slot = 'voice.talk'"
    ).fetchone()
    assert row == ("free", Decimal(0), Decimal(0), "settled")
    assert db.execute("SELECT cost_eur FROM talk_sessions").fetchone() == (Decimal(0),)
    # neither tripped nor fed: the user's spend is what it was
    assert db.execute("SELECT sum(cost_eur) FROM llm_calls WHERE budget = 'owner'").fetchone() == (15,)


def test_a_paid_talker_is_still_stopped_at_half_the_month(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    _spend_over_half_the_month(db)
    assert _talk(db, secrets_key, "paid") == "month_guard"
    assert db.execute("SELECT count(*) FROM llm_calls WHERE slot = 'voice.talk'").fetchone() == (0,)


def test_with_the_guard_off_a_paid_talker_opens_over_half(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    _spend_over_half_the_month(db)
    assert _talk(db, secrets_key, "paid", budget_guard="off") == "opened"
    assert db.execute("SELECT budget FROM llm_calls WHERE slot = 'voice.talk'").fetchone() == ("owner",)


# --- the setting is signed to turn off ------------------------------------------------------------------


def _session(db: Any) -> tuple[dict[str, str], Any]:
    _, token, _ = pair_v2_key(db, "iPhone", "ios")
    return {"Authorization": f"Bearer {token}"}, None


def test_changing_the_guard_either_way_is_signed_to_its_new_value(client, db) -> None:  # type: ignore[no-untyped-def]
    auth, _ = _session(db)
    private = register(client, auth)  # a Face ID key: the signed ops now need it
    assert client.get("/v1/settings", headers=auth).json()["conversation"]["budget_guard"] == "on"
    off = {"conversation": {"budget_guard": "off"}}
    on = {"conversation": {"budget_guard": "on"}}
    refused = client.patch("/v1/settings", headers=auth, json=off)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "biometric_required"
    wrong = device_headers(client, auth, private, "voice_budget_guard", "on")
    assert client.patch("/v1/settings", headers=wrong, json=off).status_code == 403
    signed = device_headers(client, auth, private, "voice_budget_guard", "off")
    done = client.patch("/v1/settings", headers=signed, json=off)
    assert done.status_code == 200, done.text
    assert done.json()["conversation"]["budget_guard"] == "off"
    # back on: signed too, with target `on`
    unsigned_back = client.patch("/v1/settings", headers=auth, json=on)
    assert unsigned_back.status_code == 403 and unsigned_back.json()["error"]["code"] == "biometric_required"
    wrong_back = device_headers(client, auth, private, "voice_budget_guard", "off")
    assert client.patch("/v1/settings", headers=wrong_back, json=on).status_code == 403
    signed_back = device_headers(client, auth, private, "voice_budget_guard", "on")
    back = client.patch("/v1/settings", headers=signed_back, json=on)
    assert back.status_code == 200 and back.json()["conversation"]["budget_guard"] == "on"
    bad = client.patch("/v1/settings", headers=auth, json={"conversation": {"budget_guard": "sometimes"}})
    assert bad.status_code == 422 or bad.status_code == 400


def test_a_patch_that_leaves_the_guard_as_it_is_needs_no_signature(client, db) -> None:  # type: ignore[no-untyped-def]
    auth, _ = _session(db)
    register(client, auth)
    same = client.patch("/v1/settings", headers=auth, json={"conversation": {"budget_guard": "on"}})
    assert same.status_code == 200 and same.json()["conversation"]["budget_guard"] == "on"
    other = client.patch("/v1/settings", headers=auth, json={"conversation": {"mode": "economy"}})
    assert other.status_code == 200


def test_changing_the_guard_is_signed_even_on_a_fresh_install(client, db) -> None:  # type: ignore[no-untyped-def]
    auth, _ = _session(db)
    assert db.execute("SELECT count(*) FROM phone_keys").fetchone() == (0,)
    off = client.patch("/v1/settings", headers=auth, json={"conversation": {"budget_guard": "off"}})
    assert off.status_code == 403 and off.json()["error"]["code"] == "biometric_required"
    assert client.get("/v1/settings", headers=auth).json()["conversation"]["budget_guard"] == "on"


# --- raising an AI cap is signed ------------------------------------------------------------------------


def _caps(client: Any, headers: dict[str, str], daily: float, monthly: float) -> Any:
    return client.put("/v1/ai/caps", headers=headers, json={"daily_eur": daily, "monthly_eur": monthly})


def test_raising_a_cap_is_signed_lowering_is_not(client, db) -> None:  # type: ignore[no-untyped-def]
    auth, _ = _session(db)
    private = register(client, auth)
    assert client.get("/v1/ai/spend", headers=auth).status_code == 200
    # the defaults are €1.00 a day and €20.00 a month
    refused = _caps(client, auth, 2.0, 20.0)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "biometric_required"
    wrong = device_headers(client, auth, private, "ai_caps_raise", "3.00:20.00")
    assert _caps(client, wrong, 2.0, 20.0).status_code == 403
    signed = device_headers(client, auth, private, "ai_caps_raise", "2.00:20.00")
    assert _caps(client, signed, 2.0, 20.0).status_code == 200
    # lowering either, or both, needs nothing
    assert _caps(client, auth, 1.5, 20.0).status_code == 200
    assert _caps(client, auth, 1.0, 10.0).status_code == 200
    # one raised and the other lowered is a raise
    assert _caps(client, auth, 2.0, 5.0).status_code == 403
    mixed = device_headers(client, auth, private, "ai_caps_raise", "2.00:5.00")
    assert _caps(client, mixed, 2.0, 5.0).status_code == 200
    # the same caps again is no raise
    assert _caps(client, auth, 2.0, 5.0).status_code == 200


def test_raising_a_cap_is_signed_even_on_a_fresh_install(client, db) -> None:  # type: ignore[no-untyped-def]
    auth, _ = _session(db)
    assert db.execute("SELECT count(*) FROM phone_keys").fetchone() == (0,)
    assert _caps(client, auth, 2.0, 20.0).status_code == 403
    assert _caps(client, auth, 0.5, 10.0).status_code == 200
