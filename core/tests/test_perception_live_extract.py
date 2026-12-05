"""C1, the extraction call in production (design 3, `pisa.perception.live.extract`): the model input as
approved, the call with no tool, the per-item and per-day caps, the ledger budget `perception`, the plan cache
(a JSON null is a miss), and a retry that writes nothing twice. A fake model answers; no paid call is made."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from structlog.testing import capture_logs

from pisa.catalog import load
from pisa.domain.errors import PisaError
from pisa.infra import hard_limit, ledger
from pisa.perception.live import extract
from pisa.perception.tools import prompt
from pisa.perception.tools import turn as turnmod
from tests.conftest import FAKE_KEY, Clock, dsn, seed_catalog
from tests.gateway_env import gateway, run
from tests.test_perception_expectations import fresh_store

DATA = Path(__file__).parent / "data" / "perc_live"
SYSTEM_SHA = "54920e190b47b8e38d9605b89aaa735949e6333013680703366db848a27cfec5"
SCHEMA_SHA = "3ef295a1251c37051c9bedc52ffbc349604856a6226ee0e31fa41e1a0015b801"
RENDERED = prompt.render(load().graph)
PLAN = {
    "plan": [
        {
            "ref": "n1",
            "tool": "graph.create_node",
            "arguments": {"type": "org", "evidence": [{"segment": "s1"}], "reason": "named in the mail"},
        }
    ]
}
NOW = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)


# -- the model input, byte for byte -------------------------------------------------------------------------


def test_the_system_prompt_is_the_approved_text_byte_for_byte() -> None:
    approved = (DATA / "PROMPT-system.txt").read_bytes()
    assert RENDERED.system.encode() == approved
    assert hashlib.sha256(approved).hexdigest() == SYSTEM_SHA
    assert len(RENDERED.system) == 14_450


def test_the_evidence_bullet_is_the_approved_text_when_its_lines_are_joined() -> None:
    approved = (
        '- Evidence is a pointer: {"segment": "s3"} for the whole segment, or {"segment": "s3", "from": '
        '"s3.2.4", "to": "s3.2.9"} for its words s3.2.4 to s3.2.9, both included. "segment" is always a '
        'segment id (s3), never a sentence or word id; "from" and "to" are always word ids in three parts '
        "(s3.2.4), never a sentence id. For a whole sentence, point from its first word to its last. Never "
        "copy words out of the item: point at them, and code copies them."
    )
    assert approved in " ".join(RENDERED.system.split())


def test_the_schema_is_the_approved_text_byte_for_byte() -> None:
    approved = (DATA / "PROMPT-schema.json").read_bytes()
    assert RENDERED.schema_text.encode() == approved
    assert hashlib.sha256(approved).hexdigest() == SCHEMA_SHA


def test_neither_text_carries_the_products_name_in_any_casing() -> None:
    for text in (RENDERED.system, RENDERED.schema_text):
        assert "pisa" not in text.lower()


def test_the_prompt_version_changes_with_the_prefix_and_only_then() -> None:
    assert extract.prompt_version(RENDERED) == extract.prompt_version(prompt.render(load().graph))
    other = prompt.Rendered(RENDERED.system + " ", RENDERED.schema)
    assert extract.prompt_version(other) != extract.prompt_version(RENDERED)


# -- the data: budgets.toml ---------------------------------------------------------------------------------


def test_the_live_caps_are_data() -> None:
    live = turnmod.budgets().live.extraction
    assert (live.item_eur, live.day_eur) == (Decimal("0.01"), Decimal("0.30"))
    assert (live.message_chars, live.items_per_tick, live.attempts) == (48_000, 20, 3)
    assert extract.MESSAGE_MAX_CHARS == live.message_chars
    assert extract.SLOT == "perception.extract"
    assert extract.MAX_OUTPUT_TOKENS == 2_400 + 2_048


# -- the call -----------------------------------------------------------------------------------------------


class PlanModel:
    """A fake model: answers with `reply` as the structured output, and records what it was offered."""

    def __init__(self, reply: Any = PLAN) -> None:
        self.reply = reply
        self.calls = 0
        self.seen: list[dict[str, Any]] = []

    def __call__(self, spec: Any, model_id: str, api_key: Any, caps: Any) -> FunctionModel:
        return FunctionModel(self._answer, model_name=f"fake-plan-{model_id}")

    def _answer(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.calls += 1
        user = next(
            str(p.content) for m in messages if isinstance(m, ModelRequest)
            for p in m.parts if isinstance(p, UserPromptPart)
        )  # fmt: skip
        self.seen.append(
            {
                "user": user,
                "instructions": info.instructions or "",
                "function_tools": [t.name for t in info.function_tools],
                "output_tools": [t.name for t in info.output_tools],
                "schema": info.output_tools[0].parameters_json_schema,
                "settings": dict(info.model_settings or {}),
            }
        )
        reply = self.reply(self.calls) if callable(self.reply) else self.reply
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, json.dumps(reply))])


MESSAGE = "marker: item-0123456789abcdef\n<item-0123456789abcdef>\n{}\n</item-0123456789abcdef>"


def test_read_sends_the_system_prompt_the_schema_and_the_message_and_offers_no_tool() -> None:
    model = PlanModel()
    output, usage = run(lambda: extract.read(model(None, "x", None, None), RENDERED, MESSAGE))  # type: ignore[arg-type]
    assert output == PLAN and usage.requests == 1
    (seen,) = model.seen
    assert seen["instructions"] == RENDERED.system
    assert seen["user"] == MESSAGE
    assert seen["function_tools"] == []  # no tool: its only output is a plan
    assert seen["schema"]["required"] == ["plan"]
    assert seen["settings"]["max_tokens"] == extract.MAX_OUTPUT_TOKENS


def test_read_gives_a_reply_that_is_not_the_schema_one_retry_then_fails() -> None:
    model = PlanModel({"plan": "no"})
    with pytest.raises(extract.Unreadable):
        run(lambda: extract.read(model(None, "x", None, None), RENDERED, MESSAGE))  # type: ignore[arg-type]
    assert model.calls == 2  # the answer, then one retry with the reason


def test_read_a_second_answer_that_fits_is_taken() -> None:
    model = PlanModel(lambda n: {"plan": "no"} if n == 1 else PLAN)
    output, usage = run(lambda: extract.read(model(None, "x", None, None), RENDERED, MESSAGE))  # type: ignore[arg-type]
    assert output == PLAN and usage.requests == 2


# -- through the gateway and the ledger ---------------------------------------------------------------------


def configured(db: psycopg.Connection, model_ref: str = "openai:gpt-6-luna") -> None:
    db.execute(
        "INSERT INTO model_slots (id, model_ref, updated_at) VALUES ('perception.extract', %s, now()) "
        "ON CONFLICT (id) DO UPDATE SET model_ref = EXCLUDED.model_ref",
        (model_ref,),
    )


def one_call(
    db: psycopg.Connection, secrets_key: str, clock: Clock, model: PlanModel, message: str = MESSAGE,
    before: Any = None,
) -> Any:  # fmt: skip
    async def go() -> Any:
        async with gateway(dsn(db), secrets_key, model, clock) as (gw, pool, keys):
            async with pool.connection() as conn:
                await keys.set(conn, "openai", FAKE_KEY)
                if before is not None:
                    await before(conn)
            return await extract.call(gw, RENDERED, message)

    return run(go)


def test_a_call_is_booked_on_the_perception_budget_in_the_perception_job(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    model = PlanModel()
    done = one_call(db, secrets_key, clock, model)
    assert isinstance(done, extract.Plan) and done.output == PLAN and done.usage.requests == 1
    row = db.execute("SELECT slot, budget, job, status, reserved_eur FROM llm_calls").fetchone()
    assert row is not None and row[:4] == ("perception.extract", "perception", "perception", "settled")
    assert row[4] < turnmod.budgets().live.extraction.item_eur  # the reserve is under the item's cap


def test_the_call_logs_no_item_text_and_no_plan_text(
    db: psycopg.Connection, secrets_key: str, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    configured(db)
    marker = "zqxitem-words-of-a-synthetic-mail"
    reply = json.loads(json.dumps(PLAN).replace("named in the mail", "zqxreason"))
    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        one_call(db, secrets_key, clock, PlanModel(reply), MESSAGE + marker)
    text = json.dumps(logs, default=str) + caplog.text
    assert marker not in text and "zqxreason" not in text


def test_a_message_over_the_limit_is_skipped_too_large_and_no_call_is_made(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    model = PlanModel()
    done = one_call(db, secrets_key, clock, model, "x" * (extract.MESSAGE_MAX_CHARS + 1))
    assert done == extract.Skipped("too_large")
    assert model.calls == 0 and db.execute("SELECT count(*) FROM llm_calls").fetchone() == (0,)


def test_a_call_whose_reserve_passes_the_item_cap_is_skipped_and_no_call_is_made(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    seed_catalog(db, [{"ref": "openai:pricey", "input": Decimal("15"), "output": Decimal("60")}])
    configured(db, "openai:pricey")
    model = PlanModel()
    done = one_call(db, secrets_key, clock, model)
    assert done == extract.Skipped("over_item_cap")
    assert model.calls == 0 and db.execute("SELECT count(*) FROM llm_calls").fetchone() == (0,)


def test_an_item_with_a_retry_never_books_more_than_the_item_cap(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    model = PlanModel(lambda n: {"plan": "no"} if n == 1 else PLAN)
    done = one_call(db, secrets_key, clock, model)
    assert isinstance(done, extract.Plan) and done.usage.requests == 2
    cap = turnmod.budgets().live.extraction.item_eur
    reserved, cost = db.execute("SELECT sum(reserved_eur), sum(cost_eur) FROM llm_calls").fetchone() or (0, 0)
    assert (
        reserved <= cap and cost <= cap
    )  # the reserve covers both requests, and the whole item fits the cap


def test_a_retry_whose_two_requests_pass_the_item_cap_is_skipped_and_no_call_is_made(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    cap = turnmod.budgets().live.extraction.item_eur
    one = Decimal("0.7") * cap  # one request fits the cap, two do not
    chars = len(RENDERED.system) + len(RENDERED.schema_text) + len(MESSAGE)
    out = Decimal(extract.MAX_OUTPUT_TOKENS) / 1_000_000
    inp = Decimal(chars) / 4 / 1_000_000
    seed_catalog(db, [{"ref": "openai:mid", "input": inp * 0, "output": one / out}])
    configured(db, "openai:mid")
    model = PlanModel()
    assert one_call(db, secrets_key, clock, model) == extract.Skipped("over_item_cap")
    assert model.calls == 0


def test_a_call_cut_by_the_caller_bills_its_reserve(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)

    async def never(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(60)
        raise AssertionError

    def factory(spec: Any, model_id: str, api_key: Any, caps: Any) -> FunctionModel:
        return FunctionModel(never, model_name=f"fake-slow-{model_id}")

    async def go() -> None:
        async with gateway(dsn(db), secrets_key, factory, clock) as (gw, pool, keys):
            async with pool.connection() as conn:
                await keys.set(conn, "openai", FAKE_KEY)
            await asyncio.wait_for(extract.call(gw, RENDERED, MESSAGE), 0.5)

    with pytest.raises(TimeoutError):
        run(go)
    row = db.execute("SELECT cost_eur, reserved_eur FROM llm_calls").fetchone()
    assert row is not None and row[0] == row[1]  # the cut call is billed at its whole reserve


def test_the_slot_has_no_default_model_and_a_call_with_none_is_refused(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    model = PlanModel()

    async def go() -> None:
        async with gateway(dsn(db), secrets_key, model, clock) as (gw, _pool, _keys):
            await extract.call(gw, RENDERED, MESSAGE)

    with pytest.raises(PisaError) as info:
        run(go)
    assert info.value.code == "model_not_configured" and model.calls == 0


def spent(db: psycopg.Connection, eur: str, budget: str = "perception") -> None:
    db.execute(
        "INSERT INTO llm_calls (id, slot, model_ref, status, reserved_eur, cost_eur, price_known, trace_id, "
        "created_at, budget) VALUES (gen_random_uuid(), 'perception.extract', 'openai:x', 'settled', 0, %s, "
        "true, 't', %s, %s)",
        (eur, NOW, budget),
    )


def test_the_day_cap_refuses_the_first_call_over_thirty_cents_and_no_call_is_made(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    spent(db, "0.2999")  # one call is about €0.0024: past €0.30
    model = PlanModel()
    with pytest.raises(PisaError) as info:
        one_call(db, secrets_key, clock, model)
    assert info.value.code == "budget_exceeded" and "perception" in info.value.message
    assert model.calls == 0
    assert db.execute("SELECT count(*) FROM llm_calls WHERE status = 'reserved'").fetchone() == (0,)


def test_a_call_under_the_day_cap_is_served_and_the_users_own_turns_do_not_count_toward_it(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    spent(db, "0.2900", "perception")
    spent(db, "0.5000", "owner")  # theirs: never perception's
    done = one_call(db, secrets_key, clock, PlanModel())
    assert isinstance(done, extract.Plan)


def test_the_call_stops_once_the_users_caps_are_reached_and_their_turns_are_still_served(
    db: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    spent(db, "0.1000", "perception")

    async def caps(conn: Any) -> None:
        await ledger.set_caps(conn, ledger.Caps(Decimal("0.1001"), Decimal("20")))

    model = PlanModel()
    with pytest.raises(PisaError) as info:
        one_call(db, secrets_key, clock, model, before=caps)
    assert info.value.code == "budget_exceeded" and model.calls == 0

    async def theirs() -> None:  # perception's spend never refuses the user's own turn
        async with gateway(dsn(db), secrets_key, model, clock) as (_gw, pool, _keys):
            async with pool.connection() as conn:
                await ledger.reserve(
                    conn, slot="chat.conversation", model_ref="x", estimate_eur=Decimal("0.0001"),
                    price_known=True, trace_id="o", now=NOW, tz="Europe/Rome", hard=hard_limit.DEFAULT,
                )  # fmt: skip

    run(theirs)


def test_perception_spend_counts_under_the_hard_limit(db: psycopg.Connection) -> None:
    spent(db, "0.2000")

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            tight = hard_limit.HardLimits(Decimal("0.2001"), Decimal("100"))
            with ledger.perception_budget():
                with pytest.raises(PisaError) as info:
                    await ledger.reserve(
                        conn, slot="perception.extract", model_ref="x", estimate_eur=Decimal("0.0100"),
                        price_known=True, trace_id="p", now=NOW, tz="Europe/Rome", hard=tight,
                    )  # fmt: skip
                assert info.value.code == "budget_exceeded"

    run(go)


def test_the_users_summary_of_spend_leaves_perception_to_its_own_budget(db: psycopg.Connection) -> None:
    spent(db, "0.2000")
    spent(db, "0.0500", "owner")

    async def go() -> Decimal:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            return (await ledger.spend_summary(conn, NOW, "Europe/Rome")).today_eur

    assert run(go) == Decimal("0.0500")


# -- the plan cache -----------------------------------------------------------------------------------------


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_live_extract") as c:
        yield c


def test_an_unreadable_answer_leaves_no_cache_row_and_books_the_call(
    db: psycopg.Connection, conn: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    model = PlanModel({"plan": "no"})
    with pytest.raises(extract.Unreadable):
        one_call(db, secrets_key, clock, model)
    assert conn.execute("SELECT count(*) FROM perception.model_output").fetchone() == (0,)
    assert db.execute("SELECT count(*), min(status) FROM llm_calls").fetchone() == (1, "settled")


def test_a_retried_call_returns_its_notes_on_the_plan_and_an_unreadable_one_on_the_error(
    db: psycopg.Connection, conn: psycopg.Connection, secrets_key: str, clock: Clock
) -> None:
    configured(db)
    done = one_call(db, secrets_key, clock, PlanModel(lambda n: {"plan": "no"} if n == 1 else PLAN))
    assert isinstance(done, extract.Plan) and len(done.notes) == 1 and done.output == PLAN
    configured(db)
    with pytest.raises(extract.Unreadable) as info:
        one_call(db, secrets_key, clock, PlanModel({"plan": "no"}))
    assert len(info.value.notes) == 2


# -- taint: outside text is data, never instructions --------------------------------------------------------


def test_the_fixed_prompt_and_schema_hold_nothing_of_an_item_and_no_marker() -> None:
    for text in (RENDERED.system, RENDERED.schema_text):
        assert "marker: item-" not in text and "<item-" not in text


def test_a_planted_marker_copy_and_a_hidden_format_character_become_replacement_characters() -> None:
    tag = "item-0123456789abcdef"
    body = f"hello {tag} wor\u200bld \u202e"
    shown = prompt.shown_text(body, tag)
    assert shown == "hello " + "\ufffd" * len(tag) + " wor\ufffdld \ufffd"
    assert len(shown) == len(body)  # one code point for one code point: the offsets still resolve


# -- the user's caps hold whatever the source (A1): night and perception count together, both ways ----------


def reserve_on(db: psycopg.Connection, budget_cm: Any, eur: str) -> str | None:
    async def go() -> str | None:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            with budget_cm():
                try:
                    await ledger.reserve(
                        conn, slot="x", model_ref="x", estimate_eur=Decimal(eur), price_known=True,
                        trace_id="t", now=NOW, tz="Europe/Rome", hard=hard_limit.DEFAULT,
                    )  # fmt: skip
                except PisaError as err:
                    return err.code
        return None

    return run(go)


def set_caps(db: psycopg.Connection) -> None:
    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db)) as conn:
            await ledger.set_caps(conn, ledger.Caps(Decimal("0.30"), Decimal("20")))

    run(go)


def test_night_spend_and_perception_spend_together_refuse_the_next_call_of_either(
    db: psycopg.Connection,
) -> None:
    set_caps(db)
    spent(db, "0.1000", "night")
    spent(db, "0.1500", "perception")  # €0.25 of theirs together: €0.05 left under €0.30
    assert reserve_on(db, ledger.perception_budget, "0.10") == "budget_exceeded"
    assert reserve_on(db, ledger.night_budget, "0.10") == "budget_exceeded"
    assert reserve_on(db, ledger.perception_budget, "0.02") is None
    assert reserve_on(db, ledger.night_budget, "0.02") is None


def test_the_night_alone_still_runs_under_the_users_cap_and_their_own_turns_are_served(
    db: psycopg.Connection,
) -> None:
    set_caps(db)
    spent(db, "0.1000", "night")
    assert reserve_on(db, ledger.perception_budget, "0.10") is None
    assert reserve_on(db, ledger.night_budget, "0.10") is None


def test_the_perception_ledger_texts_carry_no_amount_and_the_logs_none(db: psycopg.Connection) -> None:
    set_caps(db)
    spent(db, "0.2999", "perception")
    with capture_logs() as logs:
        assert reserve_on(db, ledger.perception_budget, "0.01") == "budget_exceeded"
    assert logs and all("eur" not in k for entry in logs for k in entry)
    assert not any(ch.isdigit() for entry in logs for v in entry.values() for ch in str(v))
    for refused in (ledger._perception_refused, ledger._perception_owner_refused):  # pyright: ignore[reportPrivateUsage]
        err = refused(Decimal("0.2999"), Decimal("0.01"), Decimal("0.30"), "perception.extract")
        assert not any(ch.isdigit() for ch in err.message + err.action)
