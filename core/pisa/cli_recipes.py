"""`pisa recipes`: his recipes without the app, as `/v1/recipes` gives and changes them (`pisa.api.recipes`),
through the same service calls and with the same refusals. `list` prints the routes' JSON (his recipes, the
gaps pisa can't fill, the night's changes); `remove <id>` removes a recipe (`RecipesService.remove`); `undo
<change_id>` puts one of the night's changes back (`ConsolidationService.undo`)."""

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import psycopg

from pisa.domain.errors import PisaError
from pisa.settings import Settings

RECIPES_HELP = "the recipes pisa learned and its nightly changes: list them, remove one, undo one"
LIST_HELP = "your recipes, the gaps pisa can't fill and its nightly changes, as JSON"
REMOVE_HELP = "remove a recipe: it guides no answer from the next one on"
UNDO_HELP = "put back one of the night's changes (its id from `pisa recipes list`)"
REMOVED = "Recipe {id} removed: it guides no answer from the next one on."
UNDONE = "Change {id} undone."


async def _offered_none() -> set[str]:
    return set()  # removing and undoing judge no recipe against the tools


async def _services(settings: Settings, work: Callable[[Any, Any], Awaitable[None]]) -> None:
    """The recipes and consolidation services on their own pool, as the runtime builds them."""
    from pisa.db.pool import open_pool
    from pisa.services.consolidation import ConsolidationService
    from pisa.services.owner import provide
    from pisa.services.recipes import RecipesService, value_key

    def clock() -> datetime:
        return datetime.now(UTC)

    owner = provide(settings, clock)
    key = value_key(settings.secrets_key.get_secret_value() if settings.secrets_key else None)
    pool = await open_pool(settings.database_url, max_size=2)
    try:
        await pool.wait()
        recipes = RecipesService(pool, owner=owner, clock=clock, offered=_offered_none, key=key)
        await work(recipes, ConsolidationService(pool, recipes, owner=owner, clock=clock))
    finally:
        await pool.close()


async def _list(settings: Settings) -> dict[str, Any]:
    """As `GET /v1/recipes` gives them (`Recipes`)."""
    from pisa.api.recipes import shown
    from pisa.api.recipes_schemas import Recipes
    from pisa.services import recipes

    async with await psycopg.AsyncConnection.connect(settings.database_url, autocommit=True) as conn:
        found = await recipes.view(conn)
    return Recipes.model_validate(shown(found)).model_dump(mode="json")


def cmd_recipes(args: argparse.Namespace, settings: Settings) -> int:
    from pisa.cli import _fail, _unreachable

    change_id: uuid.UUID | None = None
    if args.recipes_command == "undo":
        try:
            change_id = uuid.UUID(args.change_id)
        except ValueError:
            print(f"error: {args.change_id!r} is not a change id (see `pisa recipes list`)", file=sys.stderr)
            return 2

    async def remove(recipes: Any, _: Any) -> None:
        await recipes.remove(args.recipe_id)

    async def undo(_: Any, consolidation: Any) -> None:
        await consolidation.undo(change_id)

    try:
        if args.recipes_command == "list":
            print(json.dumps(asyncio.run(_list(settings)), indent=2, ensure_ascii=False))
        elif args.recipes_command == "remove":
            asyncio.run(_services(settings, remove))
            print(REMOVED.format(id=args.recipe_id))
        else:
            asyncio.run(_services(settings, undo))
            print(UNDONE.format(id=change_id))
    except PisaError as err:
        return _fail(err)
    except (psycopg.OperationalError, TimeoutError) as exc:
        return _fail(_unreachable(exc))
    return 0


def add_recipes_parser(sub: Any, run: Any) -> None:
    recipes = sub.add_parser("recipes", help=RECIPES_HELP).add_subparsers(
        dest="recipes_command", required=True
    )
    recipes.add_parser("list", help=LIST_HELP).set_defaults(func=run)
    remove = recipes.add_parser("remove", help=REMOVE_HELP)
    remove.add_argument("recipe_id")
    remove.set_defaults(func=run)
    undo = recipes.add_parser("undo", help=UNDO_HELP)
    undo.add_argument("change_id")
    undo.set_defaults(func=run)
