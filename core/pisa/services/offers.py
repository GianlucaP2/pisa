"""Which kinds of row exist, once as a turn starts: the state the tools' `when=` conditions read
(`pisa.domain.offers`). One query, an `EXISTS` for each kind; nothing but whether a row is there is read, and
nothing of it is kept.
"""

from collections.abc import Awaitable, Callable

from psycopg_pool import AsyncConnectionPool

from pisa.domain.offers import ROWS

# one `EXISTS` for each kind of row that counts, in this order (see `ROWS` for what each one is)
_KINDS = (
    "reminders",
    "intentions_open",
    "views",
    "documents",
    "storylines_open",
    "autonomy_proposal_pending",
    "autonomy_raised",
    "courses",
    "explore",
    "people_zone",
)
_QUERY = """
SELECT
  EXISTS (SELECT 1 FROM pisa_promises WHERE fired_at IS NULL AND cancelled_at IS NULL),
  EXISTS (SELECT 1 FROM intentions WHERE state IN ('proposed', 'open')),
  EXISTS (SELECT 1 FROM pisa_views),
  EXISTS (SELECT 1 FROM vault_documents)
    OR EXISTS (SELECT 1 FROM money_seen WHERE kind IN ('bill', 'receipt')),
  EXISTS (SELECT 1 FROM storyline WHERE state IN ('open', 'waiting')),
  EXISTS (SELECT 1 FROM autonomy_levels WHERE proposed_level IS NOT NULL),
  EXISTS (SELECT 1 FROM autonomy_levels WHERE level <> 'ask'),
  EXISTS (SELECT 1 FROM learn_sources),
  EXISTS (SELECT 1 FROM stays) OR EXISTS (SELECT 1 FROM device_locations),
  EXISTS (SELECT 1 FROM people WHERE tz IS NOT NULL AND NOT hidden)
"""
# the kind a table does not tell: a service says (the AIRE question Pisa asked)
_ASKED = "aire_asked"
_PERCEPTION = "perception_on"
if {*_KINDS, _ASKED, _PERCEPTION} != set(ROWS):
    raise RuntimeError("the kinds of row and their queries differ")


class OfferFacts:
    """The kinds of row that hold at least one."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        aire_asked: Callable[[], Awaitable[bool]],
        *,
        perception_on: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._pool = pool
        self._aire_asked = aire_asked
        self._perception_on = perception_on

    async def rows(self) -> frozenset[str]:
        async with self._pool.connection() as conn:
            row = await (await conn.execute(_QUERY)).fetchone()
        assert row is not None
        present = {kind for kind, here in zip(_KINDS, row, strict=True) if here}
        if await self._aire_asked():
            present.add(_ASKED)
        if self._perception_on is not None and await self._perception_on():
            present.add(_PERCEPTION)
        return frozenset(present)
