"""Recipes: skills pisa drafts for itself over its own tools (`pisa.domain.recipes`), kept when their six
checks pass, and removed by him with one tap.

**Where they live.** Each recipe is a row of `recipes` (its whole `SKILL.md`, his data: erased with the
`memory` family, in his export, in his encrypted database and its backup). Nothing is written to a file:
the turn's skill index (`pisa.services.skills`) adds the kept rows to the catalog's skills, read again when
the table changes (`loadable`, the one place a recipe is loaded from); a kept recipe is retrieved like any
reviewed skill (as data, never as pisa's own notes: `pisa.brain.skills.block`), a draft or a removed one
never.

**Draft → kept** (`judge`, by the night's `k3_recipes`): a recipe is kept when it ran through the normal
turn path, its checks held and he didn't undo or correct the result within the undo window; a kept one whose
later run fails a check is removed. What a recipe would need and pisa can't add (a tool, a source, a key, an
egress) is a gap he sees (`recipe_gaps`), never worked around. A recipe never adds a tool or an approval
path: every write it causes goes through the existing approvals.

**He is told** in the daily summary (`SummaryLines`, the briefing's own lines): "pisa learned: <title>.",
once; `GET /v1/recipes` lists them with the gaps and the night's changes, `DELETE
/v1/recipes/{id}` removes one (never deleted, so it isn't learned again). Logs carry ids, codes and counts.
"""

import asyncio
import functools
import hashlib
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.catalog.loader import skill_from_text
from pisa.catalog.models import Skill as CatalogSkill
from pisa.domain import connectors as connector_rules
from pisa.domain import consolidation as consolidation_rules
from pisa.domain import recipes as rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.domain.tools import REGISTRY
from pisa.logging import get_logger

_log = get_logger("pisa.recipes")
Offered = Callable[[], Awaitable[set[str]]]

# the daily summary's line for a recipe kept since the last one, in his language
LEARNED = {
    "en": "pisa learned: {title}.",
    "it": "pisa ha imparato: {title}.",
}


# `pisa data export recipes`'s help line
EXPORT_HELP = (
    "the recipes pisa learned over its own tools, the gaps it couldn't fill and its nightly changes, as JSON"
)


def learned_line(title: str, lang: str) -> str:
    return LEARNED["it" if lang.startswith("it") else "en"].format(title=title)


# -- the kept rows, for the skill index ---------------------------------------------------------------------


async def revision(conn: AsyncConnection) -> tuple[int, datetime | None]:
    """What changes whenever a recipe row is added, changed or erased: the skill index reads the kept ones
    again then."""
    row = await (await conn.execute("SELECT count(*), max(updated_at) FROM recipes")).fetchone()
    return (int(row[0]), row[1]) if row else (0, None)


async def loadable(conn: AsyncConnection) -> list[CatalogSkill]:
    """The recipes a turn may be guided by: the kept ones, by name, as the catalog holds a skill (the same
    check as a skill's file). The one place a recipe is loaded from: a gate before one loads goes here."""
    rows = await (
        await conn.execute("SELECT text FROM recipes WHERE status = 'kept' ORDER BY name")
    ).fetchall()
    out: list[CatalogSkill] = []
    for (text,) in rows:
        skill, _ = skill_from_text(str(text))
        if skill is not None:  # a row is written parsed
            out.append(skill)
    return out


# -- the world and the run record ----------------------------------------------------------------------------


def _folded(spec: connector_rules.Spec) -> set[str]:
    return {spec.id, spec.name}


def value_key(secrets_key: str | None) -> bytes:
    """The install's key a recorded run's values are digested under (`rules.digest`), derived from the
    server's secrets key as the profile's tombstone key is (a fixed one in development)."""
    base = (secrets_key or "pisa-development-only").encode()
    return hashlib.sha256(b"pisa.recipes.value|" + base).digest()


@functools.cache
def _params() -> dict[str, frozenset[str]]:
    """Each tool's own argument names, from the definitions pisa's conversation model is given (read once:
    the tools are the code's)."""
    from pisa.services.night import tool_definitions

    return {
        d.name: frozenset((d.parameters_json_schema or {}).get("properties") or {})
        for d in tool_definitions(defer=False)
    }


async def world(conn: AsyncConnection, offered: set[str], key: bytes) -> rules.World:
    """What this server has today: the registry, the tools its turns are offered, the connectors (by id and
    name) and those he switched on, each tool's argument names, and the install's value key."""
    on = {str(r[0]) for r in await (await conn.execute("SELECT id FROM connectors WHERE enabled")).fetchall()}
    known = {n for spec in connector_rules.REGISTRY for n in _folded(spec)}
    approved = {n for spec in connector_rules.REGISTRY if spec.id in on for n in _folded(spec)}
    params = await asyncio.to_thread(_params)
    return rules.World(
        REGISTRY, frozenset(offered), frozenset(known), frozenset(approved), params=params, key=key
    )


def _calls_json(calls: Sequence[rules.Call], the_world: rules.World) -> list[dict[str, Any]]:
    """A live turn's calls as a run row keeps them: tools, argument names and each value's codes
    (`rules.recorded`), never a value; the checks that read values ran on these codes."""
    return [
        {"step": i + 1, "tool": c.tool, "result": c.result, "ref": c.ref,
         "args": {k: {"kinds": list(v.kinds), "size": v.size, "sha": v.sha, "connectors": list(v.connectors)}
                  for k, v in c.args.items()}}
        for i, c in enumerate(rules.recorded(calls, the_world))
    ]  # fmt: skip


def _value(data: Any) -> rules.Value:
    data = data if isinstance(data, dict) else {}
    return rules.Value(
        kinds=tuple(data.get("kinds") or ("none",)),
        size=data.get("size") or "empty",
        sha=str(data.get("sha") or ""),
        connectors=tuple(data.get("connectors") or ()),
    )


def _calls(data: Any) -> tuple[rules.Call, ...]:
    return tuple(
        rules.Call(
            str(c["tool"]),
            {str(k): _value(v) for k, v in (c.get("args") or {}).items()},
            c["result"],
            c.get("ref"),
        )
        for c in (data if isinstance(data, list) else [])
        if isinstance(c, dict)
    )


async def facts(
    conn: AsyncConnection,
    message_id: int | None,
    at: datetime,
    calls: tuple[rules.Call, ...],
    the_world: rules.World,
) -> tuple[tuple[rules.Event, ...], dict[str, rules.TaskFact]]:
    """What code reads after a run, from pisa's own records: each call's approval (and its undo), the tasks
    it made (and their deletion), and the later turns of the conversation within the undo window (an undo, a
    correction, his thumbs down on the reply)."""
    events: list[rules.Event] = []
    tasks: dict[str, rules.TaskFact] = {}
    for i, call in enumerate(calls):
        if not call.ref or call.result not in ("done", "needs_yes"):
            continue
        tool = the_world.tools.get(call.tool)
        if tool is not None and tool.approval is not None:
            row = await (
                await conn.execute(
                    "SELECT status, coalesce(decided_at, created_at), undone_at FROM approvals "
                    "WHERE replace(id::text, '-', '') LIKE %s ORDER BY created_at DESC LIMIT 1",
                    (f"{call.ref}%",),
                )
            ).fetchone()
            if row is not None:
                events.append(rules.Event(i, "approval", row[1], str(row[0])))
                if row[2] is not None:
                    events.append(rules.Event(i, "undo", row[2]))
            continue
        row = await (
            await conn.execute(
                "SELECT status, due_at IS NOT NULL, deleted_at FROM tasks "
                "WHERE replace(id::text, '-', '') LIKE %s LIMIT 1",
                (f"{call.ref}%",),
            )
        ).fetchone()
        if row is not None:
            tasks[call.ref] = rules.TaskFact(exists=row[0] in ("open", "done"), due=bool(row[1]))
            if row[2] is not None:
                events.append(rules.Event(i, "undo", row[2]))
    if message_id is not None:
        run = rules.Run("", at, calls, tuple(events))
        until = at + rules.window(run, the_world)
        later: list[rules.Later] = []
        rows = await (
            await conn.execute(
                "SELECT m.created_at, m.model_messages FROM messages m JOIN messages r ON r.id = %s "
                "WHERE m.conversation_id = r.conversation_id AND m.role = 'assistant' AND m.id > r.id "
                "AND m.created_at <= %s ORDER BY m.id",
                (message_id, until),
            )
        ).fetchall()
        later += [rules.Later(r[0], rules.calls_from(r[1])) for r in rows]
        rows = await (
            await conn.execute(
                "SELECT at FROM pisa_explicit WHERE message_id = %s AND explicit = -1 AND at <= %s",
                (message_id, until),
            )
        ).fetchall()
        later += [rules.Later(r[0], thumbs_down=True) for r in rows]
        events += rules.corrections(run, later, the_world)
    return tuple(events), tasks


async def view(conn: AsyncConnection) -> dict[str, Any]:
    """His recipes (newest first, each with its whole text), their runs (codes only), the gaps, and the
    night's changes: what `GET /v1/recipes` answers (without the texts and runs) and his export holds. A row
    that can't be read is left out and counted (`skipped`), never a failure of the whole."""
    cur = conn.cursor(row_factory=dict_row)
    recipes = await (
        await cur.execute(
            "SELECT name, status, text, tools, failed, created_at, kept_at, told_at, removed_at, removed_by "
            "FROM recipes ORDER BY created_at DESC, name"
        )
    ).fetchall()
    gaps = await (
        await cur.execute(
            "SELECT id, kind, reason, recipe, at, filled_at FROM recipe_gaps ORDER BY at DESC, id"
        )
    ).fetchall()
    changes = await (
        await cur.execute(
            # the claim it names: a kept one's own, a merge's the one kept (`label`); never a sensitive one
            "SELECT c.id, c.night, c.kind, c.ref, c.at, c.undone_at, p.statement "
            "FROM consolidation_changes c LEFT JOIN profile_claims p "
            "ON NOT p.sensitive AND p.id::text = CASE c.kind "
            "WHEN 'memory_merged' THEN c.before->>'kept' WHEN 'taste_kept' THEN c.ref "
            "WHEN 'exclusion_kept' THEN c.ref END ORDER BY c.at DESC, c.id"
        )
    ).fetchall()
    runs = await (
        await cur.execute(
            "SELECT id, recipe, message_id, dry, at, calls, events, checks, judged_at FROM recipe_runs "
            "ORDER BY at DESC, id"
        )
    ).fetchall()
    out: list[dict[str, Any]] = []
    skipped = 0
    for r in recipes:
        try:
            parsed = rules.parse(r["text"])  # a row is written parsed
        except rules.Refused as refused:
            skipped += 1
            _log.warning("recipe_unreadable", codes=list(refused.codes))
            continue
        out.append(
            {
                "id": r["name"],
                "title": parsed.title,
                "status": r["status"],
                "gap": parsed.gap,
                "tools": list(r["tools"]),
                "failed": list(r["failed"]),
                "created_at": r["created_at"],
                "kept_at": r["kept_at"],
                "told": r["told_at"] is not None,
                "removed_at": r["removed_at"],
                "removed_by": r["removed_by"],
                "text": r["text"],
            }
        )
    titles = {r["id"]: r["title"] for r in out}
    return {
        "recipes": out,
        "skipped": skipped,
        "runs": [
            {
                "id": str(x["id"]),
                "recipe": x["recipe"],
                "message_id": x["message_id"],
                "dry": x["dry"],
                "at": x["at"],
                "calls": x["calls"],  # tools, result codes, ids and each value's codes (`_calls_json`)
                "events": x["events"],
                "checks": x["checks"],
                "judged_at": x["judged_at"],
            }
            for x in runs
        ],
        "gaps": [
            {
                "id": str(g["id"]),
                "kind": g["kind"],
                "reason": g["reason"],
                "recipe": g["recipe"],
                "at": g["at"],
                "filled": g["filled_at"] is not None,
            }
            for g in gaps
        ],
        "changes": [
            {
                "id": str(c["id"]),
                "night": c["night"],
                "kind": c["kind"],
                "ref": c["ref"],
                "label": consolidation_rules.label(
                    titles.get(c["ref"]) if c["kind"].startswith("recipe_") else c["statement"]
                ),
                "at": c["at"],
                "undone": c["undone_at"] is not None,
            }
            for c in changes
        ],
    }


# -- the service --------------------------------------------------------------------------------------------


class RecipesService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        owner: Owner,
        clock: Callable[[], datetime],
        offered: Offered,
        key: bytes,
    ) -> None:
        self._pool = pool
        self.pool = pool  # the skill index reads the kept rows through it (tests)
        self._owner = owner
        self._clock = clock
        self._offered = offered
        self._key = key  # the install's value key (`value_key`)

    async def world(self, conn: AsyncConnection) -> rules.World:
        return await world(conn, await self._offered(), self._key)

    # --- what he sees -----------------------------------------------------------------------------------

    async def view(self) -> dict[str, Any]:
        """His recipes, the gaps and the night's changes (`view`)."""
        async with self._pool.connection() as conn:
            return await view(conn)

    async def set_status(
        self, conn: AsyncConnection, name: str, status: rules.Status, *, by: str | None = None
    ) -> rules.Recipe | None:
        """One recipe's new status, in its row and its text (kept: `kept_at`); None when there is none."""
        row = await (
            await conn.execute("SELECT text FROM recipes WHERE name = %s FOR UPDATE", (name,))
        ).fetchone()
        if row is None:
            return None
        now = self._clock()
        recipe = rules.parse(str(row[0]))
        kept_at = now.isoformat() if status == "kept" and recipe.status != "kept" else recipe.kept_at
        changed = replace(recipe, status=status, kept_at=kept_at)
        await conn.execute(
            "UPDATE recipes SET status = %s, text = %s, updated_at = %s, "
            "kept_at = CASE WHEN %s = 'kept' THEN coalesce(kept_at, %s) ELSE kept_at END, "
            "removed_at = CASE WHEN %s = 'removed' THEN %s END, "
            "removed_by = CASE WHEN %s = 'removed' THEN %s END WHERE name = %s",
            (status, rules.render(changed), now, status, now, status, now, status, by, name),
        )
        return changed

    async def remove(self, name: str) -> None:
        """His one tap: the recipe is removed (never deleted: it isn't learned again), from the next turn on.
        404 `not_found` for a name with no recipe."""
        async with self._pool.connection() as conn, conn.transaction():
            if await self.set_status(conn, name, "removed", by="owner") is None:
                raise PisaError("not_found", "There is no such recipe.", "Reload the list")
        _log.info("recipe_removed", by="owner")  # never its name: words of his request may be in it

    # --- the daily summary ------------------------------------------------------------------------------

    async def _untold(self) -> list[tuple[str, str]]:
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT name, text FROM recipes WHERE status = 'kept' AND told_at IS NULL "
                    "ORDER BY kept_at"
                )
            ).fetchall()
        return [(str(n), rules.parse(str(t)).title) for n, t in rows]

    async def lines(self, lang: str) -> list[str]:
        """The daily summary's lines: each recipe kept since the last summary, once."""
        return [learned_line(title, lang) for _, title in await self._untold()]

    async def said_in(self, text: str) -> None:
        """A summary holding a recipe's line went out: it is told (never before)."""
        for lang in ("en", "it"):
            for name, title in await self._untold():
                if learned_line(title, lang) in text:
                    async with self._pool.connection() as conn:
                        await conn.execute(
                            "UPDATE recipes SET told_at = %s WHERE name = %s AND told_at IS NULL",
                            (self._clock(), name),
                        )

    # --- drafts, runs and judgement ---------------------------------------------------------------------

    async def signatures(self, conn: AsyncConnection) -> set[tuple[str, ...]]:
        """What every recipe does (its tools), whatever its status: a run doing the same is not drafted
        again."""
        rows = await (await conn.execute("SELECT tools FROM recipes")).fetchall()
        return {rules.signature(r[0]) for r in rows}

    async def gap(
        self, conn: AsyncConnection, kind: str, reason: str, message_id: int | None, recipe: str | None = None
    ) -> None:
        """A gap he sees: ids and codes (once a message and reason; once a recipe and reason)."""
        await conn.execute(
            "INSERT INTO recipe_gaps (id, kind, reason, message_id, recipe, at) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (uuid.uuid4(), kind, reason, message_id, recipe, self._clock()),
        )

    async def add_draft(
        self, conn: AsyncConnection, recipe: rules.Recipe, run_id: uuid.UUID, message_id: int | None,
        at: datetime, calls: tuple[rules.Call, ...], the_world: rules.World,
    ) -> bool:  # fmt: skip
        """A draft and the run it was drafted from (recorded: `_calls_json`), in one transaction (the
        caller's); False when its name is taken (by a recipe or by a skill of the catalog)."""
        from pisa import catalog

        if recipe.name in {p.name for root in catalog.roots() for p in (root / "skills").glob("*")}:
            return False
        text = rules.render(recipe)
        rules.parse(text)  # what is stored is what the catalog reads
        now = self._clock()
        cur = await conn.execute(
            "INSERT INTO recipes (name, status, text, tools, created_at, updated_at) "
            "VALUES (%s, 'draft', %s, %s, %s, %s) ON CONFLICT (name) DO NOTHING",
            (recipe.name, text, list(recipe.tools), now, now),
        )
        if cur.rowcount == 0:
            return False
        await conn.execute(
            "INSERT INTO recipe_runs (id, recipe, message_id, at, calls) VALUES (%s, %s, %s, %s, %s)",
            (run_id, recipe.name, message_id, at, Jsonb(_calls_json(calls, the_world))),
        )
        return True

    async def add_run(
        self, conn: AsyncConnection, name: str, message_id: int, at: datetime, calls: tuple[rules.Call, ...],
        the_world: rules.World,
    ) -> bool:  # fmt: skip
        """A kept recipe's run in a turn (once a message), recorded (`_calls_json`)."""
        cur = await conn.execute(
            "INSERT INTO recipe_runs (id, recipe, message_id, at, calls) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (recipe, message_id) DO NOTHING",
            (uuid.uuid4(), name, message_id, at, Jsonb(_calls_json(calls, the_world))),
        )
        return cur.rowcount > 0

    async def judge(
        self,
        the_world: rules.World,
        log: Callable[[AsyncConnection, str, str, dict[str, Any]], Awaitable[None]],
    ) -> dict[str, int]:
        """Every draft and kept recipe judged against its latest run (a draft: the run it was drafted from),
        its run's events and facts read again from the records: a draft whose checks passed is kept, a kept
        one whose check failed is removed, and what it would need is a gap. `log`: the night's change log."""
        counts = {"kept": 0, "removed": 0, "waiting": 0}
        async with self._pool.connection() as conn:
            names = [
                str(r[0])
                for r in await (
                    await conn.execute(
                        "SELECT name FROM recipes WHERE status IN ('draft', 'kept') ORDER BY name"
                    )
                ).fetchall()
            ]
        for name in names:
            async with self._pool.connection() as conn, conn.transaction():
                row = await (
                    await conn.execute(
                        "SELECT r.text, x.id, x.message_id, x.at, x.calls, x.dry FROM recipes r "
                        "LEFT JOIN LATERAL (SELECT * FROM recipe_runs WHERE recipe = r.name "
                        "ORDER BY at DESC LIMIT 1) x ON true "
                        "WHERE r.name = %s FOR UPDATE OF r",
                        (name,),
                    )
                ).fetchone()
                if row is None:
                    continue
                recipe = rules.parse(str(row[0]))
                run: rules.Run | None = None
                if row[1] is not None:
                    calls = _calls(row[4])
                    events, tasks = await facts(conn, row[2], row[3], calls, the_world)
                    run = rules.Run(str(row[1]), row[3], calls, events, bool(row[5]), tasks)
                    await conn.execute(
                        "UPDATE recipe_runs SET events = %s, judged_at = %s WHERE id = %s",
                        (Jsonb([{"call": e.call, "kind": e.kind, "at": e.at.isoformat(), "status": e.status}
                                for e in events]), self._clock(), row[1]),
                    )  # fmt: skip
                verdict = rules.judge(recipe, the_world, run, self._clock())
                if run is not None:
                    await conn.execute(
                        "UPDATE recipe_runs SET checks = %s WHERE id = %s",
                        (Jsonb([{"check": n, "codes": list(c)} for n, c in verdict.ran]), run.id),
                    )
                status = rules.next_status(recipe, verdict)
                await conn.execute(
                    "UPDATE recipes SET failed = %s WHERE name = %s", (list(verdict.codes), name)
                )
                for reason in rules.gaps(verdict):  # what it would need: his to see, never worked around
                    first = next((c.tool for c in recipe.steps if c.claim == "write"), recipe.steps[0].tool)
                    await self.gap(conn, first, reason, None, name)
                if status == recipe.status:
                    counts["waiting"] += 1
                    continue
                await self.set_status(conn, name, status, by="check" if status == "removed" else None)
                if status == "kept":  # the gap it was drafted for is filled
                    await conn.execute(
                        "UPDATE recipe_gaps SET filled_at = %s WHERE recipe = %s AND reason = 'no_skill' "
                        "AND filled_at IS NULL",
                        (self._clock(), name),
                    )
                kind = "recipe_kept" if status == "kept" else "recipe_removed"
                await log(conn, kind, name, {"status": recipe.status})
                counts["kept" if status == "kept" else "removed"] += 1
                _log.info(kind, codes=list(verdict.codes))
        return counts


class SummaryLines:
    """The briefing's own lines (`briefing.TwoCountryLines`) from several sources, in order: each one's lines,
    and each told when a briefing holding its lines went out."""

    def __init__(self, *sources: Any) -> None:
        self._sources = sources

    async def lines(self, lang: str) -> list[str]:
        return [line for source in self._sources for line in await source.lines(lang)]

    async def said_in(self, text: str) -> None:
        for source in self._sources:
            await source.said_in(text)
