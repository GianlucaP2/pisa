"""His recipes: the skills pisa drafted over its own tools, each kept only when its checks passed (he is told
in the daily summary), the gaps pisa can't fill, and the night's consolidation changes, each one his to undo.
Device-authenticated, no signature: removing a recipe takes guidance away and changes no approval, tool or
rail (every write a recipe causes goes through the signed approvals). No conversation tool reaches these
routes."""

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Response

from pisa.api import recipes_schemas as s
from pisa.api.deps import DeviceDep, running
from pisa.api.rest import ERROR_RESPONSES

router = APIRouter(prefix="/v1/recipes", tags=["recipes"], responses=ERROR_RESPONSES)

RecipesDep = Annotated[
    Any, running("recipes", "not_found", "Recipes are not running.", "Try again in a minute")
]
ConsolidationDep = Annotated[
    Any, running("consolidation", "not_found", "Recipes are not running.", "Try again in a minute")
]
_SHOWN = ("id", "title", "status", "gap", "tools", "failed", "created_at", "kept_at", "told", "removed_at",
          "removed_by")  # fmt: skip


def _json(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime | date) else value


def shown(found: dict[str, Any], *, text: bool = False) -> dict[str, Any]:
    """`recipes.view` as the REST models take it; with `text` (his export) each recipe's whole text too,
    the runs (codes only) and the count of rows that could not be read."""
    keys = (*_SHOWN, "text") if text else _SHOWN
    out = {
        "recipes": [{k: _json(r[k]) for k in keys} for r in found["recipes"]],
        "gaps": [{k: _json(v) for k, v in g.items()} for g in found["gaps"]],
        "changes": [{k: _json(v) for k, v in c.items()} for c in found["changes"]],
    }
    if text:
        out["skipped"] = found["skipped"]
        out["runs"] = [{k: _json(v) for k, v in r.items()} for r in found["runs"]]
    return out


@router.get("", response_model=s.Recipes)
async def list_recipes(_: DeviceDep, service: RecipesDep) -> dict[str, Any]:
    """His recipes (every status, newest first), the gaps pisa can't fill and the night's changes."""
    return shown(await service.view())


@router.post("/changes/{change_id}/undo", status_code=204)
async def undo_change(change_id: uuid.UUID, _: DeviceDep, service: ConsolidationDep) -> Response:
    """His one tap on a change of the night's consolidation: put back as it was (a taste or exclusion to its
    earlier state, a merged one active again, a drafted or kept recipe removed). 404 `not_found` for no such
    change; 409 `approval_decided` for one already undone; 409 `change_superseded` for a claim he deleted,
    edited or retired since the night (nothing changes)."""
    await service.undo(change_id)
    return Response(status_code=204)


@router.delete("/{recipe_id}", status_code=204)
async def remove_recipe(recipe_id: str, _: DeviceDep, service: RecipesDep) -> Response:
    """His one tap: the recipe is removed (kept as removed, so it isn't learned again) and guides no turn from
    the next one on. 404 `not_found` for no such recipe."""
    await service.remove(recipe_id)
    return Response(status_code=204)
