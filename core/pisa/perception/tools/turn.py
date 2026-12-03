"""One model turn of the graph tools: its budget (spec 4.2 V2), what it showed (V3), its corroboration rule.

A **turn** is one extraction call (one observation under read), one chat turn, or the nightly pass on one
matter. `open_turn` writes its `perception.turn` row; `end_turn` deletes it with what hangs from it. Inside
it:

- `charge(conn, turn, counter)`: V2. One conditional UPDATE takes one unit of a counter (`nodes`, `edges`,
  `merges`, `reads`) if the turn's budget has one left; two calls of one turn running at once cannot both take
  the last unit. The nightly kind also has a cap per day over every nightly turn (`night.writes`), counted
  from the journal. Budgets are data: `catalog/budgets.toml`.
- `show_segments` / `seen_segment`: the segments the turn's context showed or a read returned (V3);
  `show_refs` / `seen_ref`: the node and edge ids it may name (the model never invents an id).

`corroboration()` is the one reader of the setting `perception_corroboration` for the tools: a turn takes
its rule when it opens, and every graph write of the turn passes it.
"""

import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field

from pisa.perception.store.grade import CORROBORATIONS, Corroboration
from pisa.settings import get_perception_settings

BUDGETS_FILE = Path(__file__).resolve().parents[2] / "catalog" / "budgets.toml"
Kind = Literal["extraction", "chat", "nightly"]
KINDS: tuple[Kind, ...] = ("extraction", "chat", "nightly")
Counter = Literal["nodes", "edges", "merges", "reads"]
COUNTERS: tuple[Counter, ...] = ("nodes", "edges", "merges", "reads")
# the agent recorded on every write of a turn of this kind (a component, never a model name)
AGENT: Mapping[Kind, str] = MappingProxyType(
    {"extraction": "perception.extraction", "chat": "perception.chat", "nightly": "perception.nightly"}
)
# the journal's ops of a nightly write call, for the cap per day
_NIGHT_OPS = ("create_node", "create_edge", "propose_same_as", "retract", "tool_refused")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Budget(_Model):
    nodes: int = Field(ge=0)
    edges: int = Field(ge=0)
    merges: int = Field(ge=0)
    reads: int = Field(ge=0)


class Night(_Model):
    writes: int = Field(ge=0)


class Extraction(_Model):
    """The live extraction's caps (design 3.3); amounts are exact decimals."""

    item_eur: Decimal = Field(gt=0)
    day_eur: Decimal = Field(gt=0)
    message_chars: int = Field(gt=0)
    items_per_tick: int = Field(gt=0)
    attempts: int = Field(gt=0)


class Live(_Model):
    extraction: Extraction


class Budgets(_Model):
    turn: dict[Kind, Budget]
    night: Night
    live: Live


@cache
def budgets() -> Budgets:
    """`catalog/budgets.toml`, checked; every kind of turn must have a budget."""
    loaded = Budgets.model_validate(tomllib.loads(BUDGETS_FILE.read_text(encoding="utf-8")))
    if set(loaded.turn) != set(KINDS):
        raise ValueError("budgets_kinds")
    return loaded


def corroboration() -> Corroboration:
    """The corroboration rule of the grade (spec 3.5), from the perception settings."""
    rule = get_perception_settings().perception_corroboration
    if rule not in CORROBORATIONS:
        raise ValueError("corroboration_unknown")
    return rule


@dataclass(frozen=True)
class Turn:
    id: UUID
    kind: Kind
    under_read: bytes | None  # the observation under read (an extraction call has one)
    outside: bool  # the turn's context holds outside text
    corroboration: Corroboration

    @property
    def extraction(self) -> bool:
        return self.kind == "extraction"

    @property
    def agent(self) -> str:
        return AGENT[self.kind]


def open_turn(
    conn: psycopg.Connection, kind: Kind, *, under_read: bytes | None = None, outside: bool = True
) -> Turn:
    """Start a turn. `outside` defaults to True: a context is taken to hold outside text unless the caller
    knows it does not (fail closed)."""
    if kind not in KINDS:
        raise ValueError("turn_kind_unknown")
    turn = Turn(uuid4(), kind, under_read, outside, corroboration())
    conn.execute(
        "INSERT INTO perception.turn (id, kind, observation_id, outside) VALUES (%s, %s, %s, %s)",
        (turn.id, kind, under_read, outside),
    )
    return turn


def end_turn(conn: psycopg.Connection, turn: Turn) -> None:
    conn.execute("DELETE FROM perception.turn WHERE id = %s", (turn.id,))


def remaining(conn: psycopg.Connection, turn: Turn) -> dict[str, int]:
    """What the turn has left of each counter (the tools' `budget` field)."""
    row = conn.execute(
        "SELECT nodes, edges, merges, reads FROM perception.turn WHERE id = %s", (turn.id,)
    ).fetchone()
    spent = dict(zip(COUNTERS, row, strict=True)) if row else dict.fromkeys(COUNTERS, 0)
    limit = budgets().turn[turn.kind]
    return {c: max(0, getattr(limit, c) - spent[c]) for c in COUNTERS}


def _night_left(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM perception.change_log WHERE agent = %s AND op = ANY(%s) "
        "AND at > clock_timestamp() - interval '1 day'",
        (AGENT["nightly"], list(_NIGHT_OPS)),
    ).fetchone()
    return (row[0] if row else 0) < budgets().night.writes


def charge(conn: psycopg.Connection, turn: Turn, counter: Counter) -> bool:
    """Take one unit of `counter`; False when the turn's budget (or the night's cap) has none left."""
    if counter not in COUNTERS:
        raise ValueError("counter_unknown")
    if turn.kind == "nightly" and counter != "reads" and not _night_left(conn):
        return False
    limit = getattr(budgets().turn[turn.kind], counter)
    query = sql.SQL("UPDATE perception.turn SET {c} = {c} + 1 WHERE id = %s AND {c} < %s RETURNING 1").format(
        c=sql.Identifier(counter)
    )
    return conn.execute(query, (turn.id, limit)).fetchone() is not None


def show_segments(conn: psycopg.Connection, turn: Turn, segment_ids: Iterable[bytes], how: str) -> None:
    """Record segments the turn showed (`shown`) or a read returned (`read`); a segment shown stays shown."""
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO perception.turn_segment (turn_id, segment_id, how) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            [(turn.id, s, how) for s in segment_ids],
        )


def seen_segment(conn: psycopg.Connection, turn: Turn, segment_id: bytes) -> bool:
    row = conn.execute(
        "SELECT 1 FROM perception.turn_segment WHERE turn_id = %s AND segment_id = %s", (turn.id, segment_id)
    ).fetchone()
    return row is not None


def show_refs(conn: psycopg.Connection, turn: Turn, kind: str, refs: Iterable[UUID]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO perception.turn_ref (turn_id, kind, ref) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            [(turn.id, kind, r) for r in refs],
        )


def seen_ref(conn: psycopg.Connection, turn: Turn, kind: str, ref: UUID) -> bool:
    row = conn.execute(
        "SELECT 1 FROM perception.turn_ref WHERE turn_id = %s AND kind = %s AND ref = %s",
        (turn.id, kind, ref),
    ).fetchone()
    return row is not None


__all__ = [
    "AGENT",
    "BUDGETS_FILE",
    "COUNTERS",
    "KINDS",
    "Budget",
    "Budgets",
    "Turn",
    "budgets",
    "charge",
    "corroboration",
    "end_turn",
    "open_turn",
    "remaining",
    "seen_ref",
    "seen_segment",
    "show_refs",
    "show_segments",
]
