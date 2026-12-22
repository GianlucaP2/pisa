"""The nightly consolidation (`pisa.domain.consolidation`): three night steps, inside the one night (its 03:30
in their zone, its "ferma tutto", its ledger budget `night` and the hard limits), each through the frame's
`NightStep` (its stop, its own € cap, one ledger row a call):

- `k1_tastes`: the day's candidate tastes and exclusions in his profile (`profile_claims`, the store the
  night's memory writes), one call; code makes the lasting ones active.
- `k2_tidy`: his active tastes and exclusions, one call; code retires the weaker of two that say the same.
- `k3_recipes`: the day's turns read from his conversations' records: a kept recipe's runs recorded; a good
  run no skill guided is a gap (`no_skill`) and, at most two a night, a recipe drafted from it (one call for
  its words, its steps code's); then every recipe judged by its six checks (`RecipesService.judge`).

Every change is logged in `consolidation_changes` (kind, id, what undoing it puts back; codes and ids only)
and `undo` puts it back. Logs carry ids, codes and counts, never his words.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.brain import consolidate as brain
from pisa.domain import consolidation as rules
from pisa.domain import recipes as recipe_rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.domain.tools import REGISTRY
from pisa.infra import locks
from pisa.logging import get_logger
from pisa.services.night_step import NightStep
from pisa.services.recipes import RecipesService

_log = get_logger("pisa.consolidation")
TRACE = "consolidate"  # the calls' trace prefix: `consolidate-<night>-<task>`
_CLAIM = (
    "SELECT id, kind, statement, state, sensitive, owner_edited, provenance, confidence, created_at, hard, "
    "retired_by, retired_from FROM profile_claims"
)

# what the night left a claim as, by the change's kind (state, retired_by): undone only while still so
_LEFT: dict[str, tuple[str, str | None]] = {
    "taste_kept": ("active", None),
    "exclusion_kept": ("active", None),
    "memory_merged": ("retired", "pisa"),
}
_SUPERSEDED = "This changed after that night, so it wasn't undone: it stays as it is."
# what the night left a recipe as, by the change's kind: its undo removes it only while it still is
_LEFT_RECIPE: dict[str, tuple[str, ...]] = {
    "recipe_drafted": ("draft", "kept"),  # kept by a later night's checks: still the night's recipe
    "recipe_kept": ("kept",),
    "recipe_removed": (),  # nothing to put back: a removed recipe is never loaded again
}


def _left(provenance: str, at: datetime) -> dict[str, str]:
    """A claim as the night left it, beyond its state: undone only while it still is (his yes or edit since
    sets another provenance or time)."""
    return {"provenance": provenance, "updated_at": at.isoformat()}


@dataclass(frozen=True)
class Turn:
    message_id: int
    at: datetime
    words: str  # his request: the user message before the reply
    calls: tuple[recipe_rules.Call, ...]


class ConsolidationService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        recipes: RecipesService,
        *,
        owner: Owner,
        clock: Callable[[], datetime],
        think: brain.Think | None = None,
        library: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._pool = pool
        self._recipes = recipes
        self._owner = owner
        self._clock = clock
        self._think = think
        # the turn's skill index (`SkillsService.current`: the catalog's skills and the kept recipes)
        self._library = library
        self.step = NightStep(pool, name="consolidate", trace=TRACE, owner=owner)

    def steps(self) -> dict[str, Callable[[date], Any]]:
        return {
            "k1_tastes": self.step.guarded(self.tastes),
            "k2_tidy": self.step.guarded(self.tidy),
            "k3_recipes": self.step.guarded(self.recipes),
        }

    # --- the frame -------------------------------------------------------------------------------------

    async def _worst(self, task: str, prompt_chars: int) -> Decimal:
        """The task's call at its worst (its whole token cap at the slot's price), before it is made; the
        assumed cost when the model can't say."""
        if isinstance(self._think, brain.Priced):
            worst = await self._think.worst(task, prompt_chars)
            if worst is not None:
                return worst
        return rules.EST_CALL_EUR

    async def _ask[T](
        self, night: date, task: str, instructions: str, prompt: str, out: type[T], *, run: str = ""
    ) -> T | None:
        """One call of `task` (its token cap is the task's), traced per run (`run`: the drafted run's id);
        never made when its worst cost could pass the step's cap."""
        trace = f"{TRACE}-{night.isoformat()}-{task}{run}"
        if self._think is None:
            return None
        cap = (
            self.step.tonight(night),
            rules.NIGHT_EUR,
            await self._worst(task, len(instructions) + len(prompt)),
        )
        return await self.step.ask(self._think, task, instructions, prompt, out, trace=trace, cap=cap)

    def _day(self, night: date) -> tuple[datetime, datetime]:
        """What the night consolidates: from the local day before it up to now (tonight's own memory step
        included); what a later night reads again is never counted twice (runs, gaps and drafts are once)."""
        start = datetime.combine(night - timedelta(days=1), time(0), tzinfo=self._owner.zone)
        return start, self._clock()

    async def _log(self, conn: AsyncConnection, kind: str, ref: str, before: dict[str, Any]) -> None:
        """One change, logged with what undoing it puts back (codes and ids only)."""
        await conn.execute(
            "INSERT INTO consolidation_changes (id, night, kind, ref, before, at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (uuid.uuid4(), self._clock().astimezone(self._owner.zone).date(), kind, ref, Jsonb(before),
             self._clock()),
        )  # fmt: skip

    # --- k1: tastes and exclusions ---------------------------------------------------------------------

    async def tastes(self, night: date) -> int:
        """The day's candidate tastes and exclusions: one call; the lasting ones made active."""
        start, end = self._day(night)
        async with self._pool.connection() as conn:
            rows = await (
                await conn.cursor(row_factory=dict_row).execute(
                    f"{_CLAIM} WHERE state = 'candidate' AND provenance = %s AND created_at >= %s "
                    "AND created_at < %s ORDER BY created_at, id LIMIT %s",
                    (rules.KEPT_FROM, start, end, rules.TASTES_MAX),
                )
            ).fetchall()
        claims = [c for c in rows if rules.eligible(c)]
        if not claims:
            return 0
        lines = [str(c["statement"])[: rules.STATEMENT_CHARS] for c in claims]
        weighed = await self._ask(night, "tastes", brain.TASTES, brain.numbered(lines), brain.Weighed)
        if weighed is None:
            return 0
        changed = 0
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (locks.PROFILE,))
            for n, verdict in dict(weighed.items).items():
                if not 0 <= n < len(claims):
                    continue
                claim = claims[n]
                kind = rules.kept_as(claim, verdict)
                if kind is None:
                    continue
                now = self._clock()
                cur = await conn.execute(
                    "UPDATE profile_claims SET state = 'active', updated_at = %s WHERE id = %s "
                    "AND state = 'candidate' AND provenance = %s AND NOT owner_edited",
                    (now, claim["id"], rules.KEPT_FROM),
                )
                if cur.rowcount:
                    before = {"state": "candidate", "left": _left(rules.KEPT_FROM, now)}
                    await self._log(conn, kind, str(claim["id"]), before)
                    changed += 1
        _log.info("consolidated_tastes", read=len(claims), kept=changed)
        return changed

    # --- k2: tidy memory -------------------------------------------------------------------------------

    async def tidy(self, night: date) -> int:
        """His active tastes and exclusions: one call names pairs that say the same; code retires the
        weaker."""
        kinds = [*rules.TASTE_KINDS, *rules.EXCLUSION_KINDS]
        async with self._pool.connection() as conn:
            claims = await (
                await conn.cursor(row_factory=dict_row).execute(
                    f"{_CLAIM} WHERE state = 'active' AND kind = ANY(%s) AND NOT sensitive "
                    "ORDER BY created_at, id LIMIT %s",
                    (kinds, rules.TIDY_MAX),
                )
            ).fetchall()
        if len(claims) < 2:
            return 0
        lines = [f"[{c['kind']}] {str(c['statement'])[: rules.STATEMENT_CHARS]}" for c in claims]
        same = await self._ask(night, "tidy", brain.TIDY, brain.numbered(lines), brain.Same)
        if same is None:
            return 0
        merged = 0
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (locks.PROFILE,))
            for keep, drop in rules.tidy(claims, same.pairs):
                claim = claims[drop]
                now = self._clock()
                cur = await conn.execute(
                    "UPDATE profile_claims SET state = 'retired', retired_by = 'pisa', "
                    "retired_from = 'active', updated_at = %s WHERE id = %s AND state = 'active' "
                    "AND NOT owner_edited",
                    (now, claim["id"]),
                )
                if cur.rowcount:
                    before = {"state": "active", "retired_by": claim["retired_by"],
                              "retired_from": claim["retired_from"],
                              "left": _left(str(claim["provenance"]), now),
                              "kept": str(claims[keep]["id"])}  # fmt: skip
                    await self._log(conn, "memory_merged", str(claim["id"]), before)
                    merged += 1
        _log.info("consolidated_memory", read=len(claims), merged=merged)
        return merged

    # --- k3: recipes -----------------------------------------------------------------------------------

    async def _turns(self, night: date) -> list[Turn]:
        """The day's replies that called tools, each with his request before it; never a reply that read
        outside text (as the turn marked it, or as its calls show: `recipes.read_outside`)."""
        start, end = self._day(night)
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT m.id, m.created_at, m.model_messages, (SELECT u.content FROM messages u WHERE "
                    "u.conversation_id = m.conversation_id AND u.role = 'user' AND u.id < m.id "
                    "AND NOT u.quoted "
                    "ORDER BY u.id DESC LIMIT 1) FROM messages m WHERE m.role = 'assistant' AND "
                    "m.model_messages IS NOT NULL AND NOT m.quoted AND cardinality(m.outside_kinds) = 0 "
                    "AND m.created_at >= %s AND m.created_at < %s ORDER BY m.id",
                    (start, end),
                )
            ).fetchall()
        turns = [Turn(int(r[0]), r[1], str(r[3] or ""), recipe_rules.calls_from(r[2])) for r in rows]
        return [
            t
            for t in turns
            if t.calls and t.words.strip() and not recipe_rules.read_outside(t.calls, REGISTRY)
        ]

    async def recipes(self, night: date) -> int:
        """Kept recipes' runs recorded; the day's good runs no skill guided made gaps and, at most two,
        drafts; then every recipe judged. Returns the drafts made."""
        turns = await self._turns(night)
        library = await self._library() if self._library is not None else None
        async with self._pool.connection() as conn:
            world = await self._recipes.world(conn)
            seen = await self._recipes.signatures(conn)
            kept = {
                str(n): recipe_rules.parse(str(t))
                for n, t in await (
                    await conn.execute("SELECT name, text FROM recipes WHERE status = 'kept'")
                ).fetchall()
            }
        drafted = 0
        for turn in turns:
            found = [s.name for _, s in library.search(turn.words)] if library is not None else []
            called = {c.tool for c in turn.calls}
            ran = [n for n in found if n in kept and all(s.tool in called for s in kept[n].steps)]
            async with self._pool.connection() as conn, conn.transaction():
                for name in ran:  # a kept recipe guided this turn, and its steps ran
                    await self._recipes.add_run(conn, name, turn.message_id, turn.at, turn.calls, world)
            if found or not recipe_rules.good_run(turn.calls):
                continue
            writes = [c.tool for c in turn.calls if c.result in ("done", "needs_yes")]
            async with self._pool.connection() as conn:
                await self._recipes.gap(conn, writes[0], "no_skill", turn.message_id)
            signature = recipe_rules.signature(c.tool for c in turn.calls)
            if signature in seen or drafted >= rules.DRAFTS_A_NIGHT:
                continue
            if await self._draft(night, turn, world):
                seen.add(signature)
                drafted += 1
        judged = await self._recipes.judge(world, self._log)
        _log.info("consolidated_recipes", turns=len(turns), drafted=drafted, **judged)
        return drafted

    async def _draft(self, night: date, turn: Turn, world: recipe_rules.World) -> bool:
        prompt = brain.run_prompt(turn.words[: rules.WORDS_CHARS], recipe_rules.listed(turn.calls, world))
        words = await self._ask(night, "draft", brain.DRAFT, prompt, brain.Drafted, run=str(turn.message_id))
        if words is None:
            return False
        steps = recipe_rules.steps_of(turn.calls, world)
        run_id = uuid.uuid4()
        recipe = recipe_rules.Recipe(
            name=recipe_rules.kebab(words.name) or f"recipe-{turn.message_id}",
            title=" ".join(words.title.split()),
            description=" ".join(words.description.split()),
            status="draft",
            tools=tuple(dict.fromkeys(s.tool for s in steps)),
            gap=" ".join(words.gap.split()),
            from_run=f"run:{run_id}",
            matters=" ".join(words.matters.split()),
            steps=steps,
            pitfalls=" ".join(words.pitfalls.split()),
            checks=tuple(words.checks),
        )
        try:
            recipe_rules.parse(recipe_rules.render(recipe))
        except recipe_rules.Refused as refused:  # the model's words don't make a recipe: none tonight
            _log.info("recipe_draft_refused", codes=list(refused.codes))
            return False
        async with self._pool.connection() as conn, conn.transaction():
            if not await self._recipes.add_draft(
                conn, recipe, run_id, turn.message_id, turn.at, turn.calls, world
            ):
                return False
            await conn.execute(
                "UPDATE recipe_gaps SET recipe = %s WHERE message_id = %s AND reason = 'no_skill'",
                (recipe.name, turn.message_id),
            )
            await self._log(conn, "recipe_drafted", recipe.name, {"status": None})
        _log.info("recipe_drafted", steps=len(steps))
        return True

    # --- undo ------------------------------------------------------------------------------------------

    async def undo(self, change_id: uuid.UUID) -> None:
        """One change put back: a claim to what it was; a recipe removed (never deleted: not learned again).
        Only while it is as the night left it (a claim: its state, provenance and time; he hasn't confirmed or
        edited it since; a recipe: its status); otherwise 409 `change_superseded` and nothing changes. 404
        `not_found` for no such change; 409 `approval_decided` for one already undone."""
        async with self._pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "SELECT kind, ref, before, undone_at FROM consolidation_changes WHERE id = %s FOR UPDATE",
                    (change_id,),
                )
            ).fetchone()
            if row is None:
                raise PisaError("not_found", "There is no such change.", "Reload the list")
            kind, ref, before, undone_at = row
            if undone_at is not None:
                raise PisaError("approval_decided", "This change was already undone.", "Nothing to do")
            if kind in _LEFT:
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (locks.PROFILE,))
                state, retired_by = _LEFT[kind]
                left = before.get("left") or {}
                cur = await conn.execute(
                    "UPDATE profile_claims SET state = %s, retired_by = %s, retired_from = %s, "
                    "updated_at = %s WHERE id = %s AND state = %s AND retired_by IS NOT DISTINCT FROM %s "
                    "AND NOT owner_edited AND provenance = %s AND updated_at = %s::timestamptz",
                    (
                        before["state"],
                        before.get("retired_by"),
                        before.get("retired_from"),
                        self._clock(),
                        ref,
                        state,
                        retired_by,
                        left.get("provenance"),
                        left.get("updated_at"),
                    ),
                )
                if not cur.rowcount:  # he deleted, confirmed, edited or retired it since: his change stands
                    raise PisaError("change_superseded", _SUPERSEDED, "Nothing to do")
            else:
                row = await (
                    await conn.execute("SELECT status FROM recipes WHERE name = %s FOR UPDATE", (ref,))
                ).fetchone()
                if row is None or str(row[0]) not in _LEFT_RECIPE.get(kind, ()):
                    raise PisaError("change_superseded", _SUPERSEDED, "Nothing to do")  # his removal stands
                await self._recipes.set_status(conn, ref, "removed", by="owner")
            await conn.execute(
                "UPDATE consolidation_changes SET undone_at = %s WHERE id = %s", (self._clock(), change_id)
            )
        _log.info("consolidation_undone", change_id=str(change_id), kind=kind)
