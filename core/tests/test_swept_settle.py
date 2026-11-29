"""A swept ghost counts at its estimate until the end of its local day, then settles (p90 or the floor)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from structlog.testing import capture_logs

from pisa.infra import ledger
from tests.conftest import dsn
from tests.gateway_env import run

TZ = "Europe/Rome"
# 10:00 local on the 20th (CEST, UTC+2)
T0 = datetime(2026, 10, 20, 8, 0, tzinfo=UTC)
NEXT_DAY = datetime(2026, 10, 20, 22, 0, tzinfo=UTC)  # 00:00 local on the 21st


def _call(
    db: psycopg.Connection, slot: str, status: str, reserved: str, cost: str | None, at: datetime
) -> None:
    db.execute(
        "INSERT INTO llm_calls (id, slot, model_ref, status, reserved_eur, cost_eur, price_known, trace_id, "
        "created_at) VALUES (gen_random_uuid(), %s, 'openai:x', %s, %s, %s, true, 't', %s)",
        (slot, status, reserved, cost, at),
    )


def _settled(db: psycopg.Connection, slot: str, costs: list[str]) -> None:
    for c in costs:
        _call(db, slot, "settled", "1", c, T0 - timedelta(days=3))


def _settle(db: psycopg.Connection, now: datetime) -> int:
    async def go() -> int:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return await ledger.settle_swept(conn, now, TZ)

    return run(go)


def _month(db: psycopg.Connection) -> Decimal:
    async def go() -> Decimal:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return await ledger.spent_since(conn, T0 - timedelta(days=30))

    return run(go)


def _ghost(db: psycopg.Connection, slot: str = "chat.conversation") -> None:
    _call(db, slot, "swept", "2.50", None, T0)


def test_a_swept_row_counts_at_its_estimate_the_same_day(db: psycopg.Connection) -> None:
    _settled(db, "chat.conversation", ["0.01"] * 6)
    _ghost(db)
    before = _month(db)
    assert _settle(db, NEXT_DAY - timedelta(minutes=1)) == 0
    assert db.execute("SELECT status FROM llm_calls WHERE status <> 'settled'").fetchall() == [("swept",)]
    assert _month(db) == before == Decimal("2.56")


def test_after_the_day_it_settles_at_the_slots_p90(db: psycopg.Connection) -> None:
    _settled(
        db,
        "chat.conversation",
        ["0.01", "0.02", "0.03", "0.04", "0.05", "0.06", "0.07", "0.08", "0.09", "0.10"],
    )
    _settled(db, "other.slot", ["0.90"] * 6)
    _ghost(db)
    assert _settle(db, NEXT_DAY) == 1
    row = db.execute(
        "SELECT status, cost_eur, settle_basis FROM llm_calls WHERE status = 'swept_settled'"
    ).fetchone()
    assert row == ("swept_settled", Decimal("0.091000"), "slot_p90")  # p90 of 0.01..0.10, not 2.50
    assert _month(db) == Decimal("0.55") + Decimal("5.40") + Decimal(
        "0.091"
    )  # the abandoned estimate is gone
    assert db.execute(
        "SELECT coalesce(sum(cost_eur), 0) FROM llm_calls WHERE status = 'settled'"
    ).fetchone() == (Decimal("5.95"),)  # settled-from-swept is not "paid"


def test_with_too_few_calls_it_settles_at_the_floor(db: psycopg.Connection) -> None:
    _settled(db, "chat.conversation", ["0.30"] * (ledger.SETTLE_MIN_CALLS - 1))
    _ghost(db)
    assert _settle(db, NEXT_DAY) == 1
    assert db.execute(
        "SELECT cost_eur, settle_basis FROM llm_calls WHERE status = 'swept_settled'"
    ).fetchone() == (
        ledger.SETTLE_FLOOR_EUR,
        "floor",
    )


def test_the_floor_never_exceeds_the_estimate(db: psycopg.Connection) -> None:
    _call(db, "s", "swept", "0.001", None, T0)
    assert _settle(db, NEXT_DAY) == 1
    assert db.execute("SELECT cost_eur FROM llm_calls WHERE status = 'swept_settled'").fetchone() == (
        Decimal("0.001"),
    )


def test_a_second_run_changes_nothing_and_logs_numbers_only(db: psycopg.Connection) -> None:
    _settled(db, "chat.conversation", ["0.01"] * 6)
    _ghost(db)
    _ghost(db)
    with capture_logs() as logs:
        assert _settle(db, NEXT_DAY) == 2
    rows = db.execute("SELECT id, status, cost_eur, settle_basis FROM llm_calls ORDER BY id").fetchall()
    with capture_logs() as again:
        assert _settle(db, NEXT_DAY + timedelta(days=2)) == 0
    assert (
        db.execute("SELECT id, status, cost_eur, settle_basis FROM llm_calls ORDER BY id").fetchall() == rows
    )
    assert again == []
    assert len(logs) == 1
    assert logs[0]["event"] == "ledger_swept_settled"
    fields = {k: v for k, v in logs[0].items() if k not in ("event", "log_level")}
    assert fields == {"count": 2, "eur_before": 5.0, "eur_after": 0.02}
