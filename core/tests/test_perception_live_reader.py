# ruff: noqa: F811  # the loop tests' fixtures (`conn`, `deps`) are imported, and the tests take them by name
"""The live loop's reader (design 1.4 P2, 3): B2's `extract.call` bound to the slot `perception.extract`'s own
model and the deps' rendered prompt, through the model gateway and the ledger. No default model (D10); the
perception budget and the user's caps apply; a call refused at a cap pauses the loop and stores nothing.
A fake model answers; no paid call is made."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from pisa.infra import ledger
from pisa.perception import live
from pisa.perception.live import item
from pisa.services.perception_live import extract_reader
from tests.conftest import FAKE_KEY, Clock, dsn
from tests.gateway_env import gateway
from tests.test_perception_copass import opens
from tests.test_perception_live import T0, conn, deps, facade, runs, synced, tick  # noqa: F401
from tests.test_perception_live import on as turn_on
from tests.test_perception_live_extract import PlanModel, configured

PLAN = {"plan": opens("s2", "shipped")}


def spent(db: psycopg.Connection, eur: str, budget: str = "perception") -> None:
    db.execute(
        "INSERT INTO llm_calls (id, slot, model_ref, status, reserved_eur, cost_eur, price_known, trace_id, "
        "created_at, budget) VALUES (gen_random_uuid(), 'perception.extract', 'openai:x', 'settled', 0, %s, "
        "true, 't', %s, %s)",
        (eur, T0, budget),
    )


async def one_tick(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str, model: PlanModel, *, caps: Any = None
) -> tuple[dict[str, int], Any]:
    """One mail, one tick, the loop's reader bound to a gateway whose model factory is `model`."""
    turn_on(conn)
    synced(conn, "g1", fetched=T0)
    clock = [T0]
    async with gateway(dsn(conn), secrets_key, model, Clock(T0)) as (gw, pool, keys):
        async with pool.connection() as c:
            await keys.set(c, "openai", FAKE_KEY)
            if caps is not None:
                await caps(c)
        loop = facade(conn, deps, extract_reader(gw, lambda: deps), clock)
        done = await tick(loop, clock, T0 + timedelta(minutes=1))
        return done, await loop.state()


def stored(conn: psycopg.Connection) -> tuple[int, int, int]:
    one = lambda q: conn.execute(q).fetchone()[0]  # noqa: E731  # type: ignore[index]
    return (
        one("SELECT count(*) FROM perception.observation"),
        one("SELECT count(*) FROM perception.model_output"),
        one("SELECT count(*) FROM perception.intake WHERE state = 'done'"),
    )


@runs
async def test_with_no_model_on_the_slot_the_loop_pauses_and_makes_no_call(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    model = PlanModel(PLAN)
    done, state = await one_tick(conn, deps, secrets_key, model)  # the slot has no default model (D10)
    assert done["paused"] == 1 and state.paused_code == "model_not_configured"
    assert model.calls == 0 and stored(conn) == (0, 0, 0)
    assert conn.execute("SELECT state, attempts FROM perception.intake").fetchall() == [("pending", 0)]


@runs
async def test_with_a_model_on_the_slot_the_mail_is_read_booked_on_the_perception_budget_and_stored(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    configured(conn)
    model = PlanModel(PLAN)
    done, state = await one_tick(conn, deps, secrets_key, model)
    assert done["stored"] == 1 and state.paused_code is None and model.calls == 1
    (seen,) = model.seen
    assert seen["instructions"] == deps.rendered.system and seen["function_tools"] == []
    assert stored(conn)[0] == 1 and stored(conn)[2] == 1
    row = conn.execute("SELECT slot, budget, job, status FROM llm_calls").fetchone()
    assert row == ("perception.extract", "perception", "perception", "settled")


@runs
async def test_a_call_refused_at_the_perception_day_cap_pauses_the_loop_and_stores_nothing(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    configured(conn)
    spent(conn, "0.2999")  # one call is about €0.0024: past €0.30
    model = PlanModel(PLAN)
    done, state = await one_tick(conn, deps, secrets_key, model)
    assert done["paused"] == 1 and state.paused_code == "budget_exceeded"
    assert model.calls == 0 and stored(conn) == (0, 0, 0)
    assert conn.execute("SELECT state, attempts FROM perception.intake").fetchall() == [("pending", 0)]


@runs
async def test_a_call_refused_at_the_users_caps_pauses_the_loop_and_stores_nothing(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    configured(conn)
    spent(conn, "0.1000")

    async def caps(c: Any) -> None:
        await ledger.set_caps(c, ledger.Caps(Decimal("0.1001"), Decimal("20")))

    model = PlanModel(PLAN)
    _done, state = await one_tick(conn, deps, secrets_key, model, caps=caps)
    assert state.paused_code == "budget_exceeded" and model.calls == 0 and stored(conn) == (0, 0, 0)


@runs
async def test_a_message_the_call_declines_is_declined_by_the_reader_and_no_call_is_made(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    configured(conn)
    model = PlanModel(PLAN)
    async with gateway(dsn(conn), secrets_key, model, Clock(T0)) as (gw, pool, keys):
        async with pool.connection() as c:
            await keys.set(c, "openai", FAKE_KEY)
        read = extract_reader(gw, lambda: deps)
        prepared = item.Prepared("mail", "g1", T0, {}, (), "x" * 60_000, "00" * 32)
        with pytest.raises(item.Declined) as declined:
            await read(prepared)
    assert declined.value.code == "too_large" and model.calls == 0


@runs
async def test_an_item_the_reader_declines_is_skipped_with_its_code_and_the_tick_goes_on(
    conn: psycopg.Connection, deps: live.Deps
) -> None:
    async def declining(_: item.Prepared) -> Any:
        raise item.Declined("over_item_cap")

    turn_on(conn)
    synced(conn, "g1", fetched=T0)
    clock = [T0]
    loop = facade(conn, deps, declining, clock)
    done = await tick(loop, clock, T0 + timedelta(minutes=1))
    assert done["skipped"] == 1 and stored(conn) == (0, 0, 0)
    assert conn.execute("SELECT state, code, attempts FROM perception.intake").fetchall() == [
        ("skipped", "over_item_cap", 0)
    ]


@runs
async def test_an_answer_that_is_not_the_schema_is_a_plan_invalid_try(
    conn: psycopg.Connection, deps: live.Deps, secrets_key: str
) -> None:
    configured(conn)
    model = PlanModel({"plan": "no"})
    _done, state = await one_tick(conn, deps, secrets_key, model)
    assert state.paused_code is None and stored(conn) == (0, 0, 0)
    assert conn.execute("SELECT state, code, attempts FROM perception.intake").fetchall() == [
        ("pending", "plan_invalid", 1)
    ]
