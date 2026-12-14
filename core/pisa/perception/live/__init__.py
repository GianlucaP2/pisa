"""The live loop (design 1): perception's per-item, hourly and nightly passes over a user's mail, run by the
worker and by the simulator through the same functions (D2).

Everything here is sync (psycopg) and runs inside one open transaction of the caller, who holds the
`PERCEPTION` advisory lock (`pisa.infra.locks`). The async façade is `pisa.services.perception_live`.

- `deps`: what the loop is built from, once per process (`Deps`, `build`);
- `passes`: `after_item`, `hour`, `night`, `after_answer` (the orders the simulator measured);
- `item`: `prepare`, `cached_plan`, `keep_plan`, `store` (one mail, one transaction to store it);
- `extract`: the model read (one call per item, the slot's configured model);
- `queue`: the queue's rows (`perception.intake`); `state`: the opt-in row (`perception.live`).

Nothing here logs text: counts, codes and ids only.
"""

from typing import Any, Protocol

from pisa.perception.live.deps import Deps, NotStrict, build
from pisa.perception.live.item import (
    Declined,
    Paused,
    PlanInvalid,
    Prepared,
    Reader,
    Skip,
    Stored,
    cached_plan,
    keep_plan,
    prepare,
    store,
)
from pisa.perception.live.passes import Night, after_answer, after_item, hour, night
from pisa.perception.live.state import Backfill, State, read_state, set_off, set_on

SENSE_MAIL = "mail"
MAX_ATTEMPTS = 3  # at most this many tries per item, then `failed` (design 1.7)
BATCH = 20  # pending rows read per tick


class Live(Protocol):
    """The async façade, `runtime.perception` (`pisa.services.perception_live.PerceptionLive`)."""

    async def tick(self) -> dict[str, int]: ...
    async def hour(self) -> dict[str, int]: ...
    async def night(self) -> dict[str, int]: ...
    async def retention(self) -> dict[str, int]: ...
    async def state(self) -> State: ...
    async def turn_on(self) -> State: ...
    async def start_backfill(self, days: int) -> State: ...
    async def stop_backfill(self) -> State: ...
    async def turn_off(self) -> State: ...
    async def maybe_late(self, lang: str) -> list[dict[str, Any]]: ...
    async def open_matters(self, lang: str) -> dict[str, Any]: ...
    async def backfill_preview(self, days: int) -> dict[str, Any]: ...
    async def backfill(self, days: int) -> dict[str, Any]: ...
    async def questions(self, lang: str) -> dict[str, Any]: ...
    async def undo(self, question: str, device: str, op_id: str, lang: str) -> dict[str, Any]: ...
    async def answer(
        self,
        question: str,
        reply: str,
        choice: str | None,
        answer_id: str,
        device: str,
        op_id: str,
        lang: str,
    ) -> dict[str, Any]: ...


__all__ = [
    "BATCH",
    "MAX_ATTEMPTS",
    "SENSE_MAIL",
    "Backfill",
    "Declined",
    "Deps",
    "Live",
    "Night",
    "NotStrict",
    "Paused",
    "PlanInvalid",
    "Prepared",
    "Reader",
    "Skip",
    "State",
    "Stored",
    "after_answer",
    "after_item",
    "build",
    "cached_plan",
    "hour",
    "keep_plan",
    "night",
    "prepare",
    "read_state",
    "set_off",
    "set_on",
    "store",
]
