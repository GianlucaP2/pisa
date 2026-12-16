"""`pisa data export perception`: what the second reading worked out, printed as JSON on stdout (contract
2.10, GDPR Art. 20): the same document as `GET /v1/data/export?family=perception`
(`perception.store.export`). Ids, kinds, states, dates and facet values; never a word of a mail. The
experimental feature `perception` gates it, as it gates `pisa perception`.

`pisa data export recipes`: the recipes pisa drafted over its own tools (each with its whole text), the gaps
it couldn't fill and the night's consolidation changes (`services.recipes.view`), as JSON on stdout."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from pisa.domain import experimental
from pisa.domain.errors import PisaError
from pisa.services.recipes import EXPORT_HELP as RECIPES_HELP
from pisa.settings import Settings

FEATURE = "perception"
EXPORT_HELP = (
    "what the second reading worked out from your mail (matters, steps, people and things), as JSON; "
    "never the mail's text"
)


async def _export(settings: Settings) -> dict[str, Any]:
    from pisa.api import schemas
    from pisa.perception.store import export

    async with await psycopg.AsyncConnection.connect(settings.database_url, autocommit=True) as conn:
        found = await export.read(conn)
    doc = {"family": FEATURE, "generated_at": datetime.now(UTC), **found}
    return schemas.PerceptionExport.model_validate(doc).model_dump(mode="json")


async def _export_recipes(settings: Settings) -> dict[str, Any]:
    """As `GET /v1/data/export?family=recipes` gives them (`RecipesExport`)."""
    from pisa.api.recipes import shown
    from pisa.api.recipes_schemas import RecipesExport
    from pisa.services import recipes

    async with await psycopg.AsyncConnection.connect(settings.database_url, autocommit=True) as conn:
        found = await recipes.view(conn)
    doc = {"family": "recipes", "generated_at": datetime.now(UTC), **shown(found, text=True)}
    return RecipesExport.model_validate(doc).model_dump(mode="json")


def cmd_export(args: argparse.Namespace, settings: Settings) -> int:
    from pisa.cli import _fail, _unreachable

    if args.export_family == "recipes":
        try:
            doc = asyncio.run(_export_recipes(settings))
        except (psycopg.OperationalError, TimeoutError) as exc:
            return _fail(_unreachable(exc))
        print(json.dumps(doc, indent=2, ensure_ascii=False))
        return 0
    enabled = experimental.enabled(settings.experimental, review_mode=settings.review_mode)
    if not experimental.on(FEATURE, enabled):
        return _fail(
            PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")
        )
    try:
        doc = asyncio.run(_export(settings))
    except (psycopg.OperationalError, TimeoutError) as exc:
        return _fail(_unreachable(exc))
    print(json.dumps(doc, indent=2, ensure_ascii=False))
    return 0


def add_data_parser(sub: Any, run: Any) -> None:
    data = sub.add_parser("data", help="your data on this server").add_subparsers(
        dest="data_command", required=True
    )
    export = data.add_parser(
        "export", help="write what pisa holds about you as JSON on stdout"
    ).add_subparsers(dest="export_family", required=True)
    export.add_parser("perception", help=EXPORT_HELP).set_defaults(func=run)
    export.add_parser("recipes", help=RECIPES_HELP).set_defaults(func=run)
