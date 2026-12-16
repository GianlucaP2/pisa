"""Their deletion by family and age. GET the preview (how many rows, per table, and the rows that go
with them), then POST the delete with a signature (`device` challenge, op `erase`, target
`<family>:<YYYY-MM-DD>`) by a key of this device that the signing policy accepts for `erase` (contract
2.8), always, even before pisa holds any key. The delete runs in the background:
POST answers 202 with the job at once, GET /v1/data/erase/{erase_id} its state and counts (no second
signature). The POST answers the job `queued` at once and counts inside it; the same family and day
while one is queued or running answers that job (the same `erase_id`); GET /v1/data/erase lists their latest
jobs, so a phone that lost the 202 finds its own. No conversation tool reaches these routes."""

import uuid
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query

from pisa.api import recipes_schemas, schemas, spaces_schemas
from pisa.api.deps import DeviceDep, RuntimeDep, SignedDep
from pisa.api.perception import perception_on
from pisa.api.recipes import shown
from pisa.api.rest import ERROR_RESPONSES
from pisa.domain import erase as rules
from pisa.domain.errors import PisaError
from pisa.perception.store import export as export_store

router = APIRouter(prefix="/v1", tags=["erase"], responses=ERROR_RESPONSES)


@router.get("/data/erase/preview", response_model=schemas.ErasePreview)
async def preview(
    family: Annotated[schemas.EraseFamily, Query(description="What to delete")],
    before: Annotated[date, Query(description="Rows older than this day (their zone) go")],
    _: DeviceDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    """How many rows the delete would remove now, per table (counts only)."""
    return await runtime.erase.preview(family, before)


@router.post("/data/erase", response_model=schemas.EraseJob, status_code=202)
async def erase(
    body: schemas.EraseIn, device: DeviceDep, runtime: RuntimeDep, signed: SignedDep
) -> dict[str, Any]:
    """Delete the family's rows older than `before` (in the background, batched). Needs a signature by a key
    of this device that the signing policy accepts for `erase`: 403 `biometric_required` or
    `signature_kind_required` otherwise; a day
    after tomorrow: 400 `validation_failed` (tomorrow reads as all of it, up to now). The same family and
    day while a job is queued or running: that job, not a second."""
    await runtime.autopilot.keys.guard(
        "erase",
        rules.target(body.family, body.before),
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
        always=True,
    )
    return await runtime.erase.start(body.family, body.before, device_id=device.id)


@router.get("/data/erase", response_model=schemas.EraseJobs)
async def jobs(_: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Their latest deletions, newest first: states and counts only."""
    return {"jobs": await runtime.erase.jobs()}


@router.get("/data/erase/{erase_id}", response_model=schemas.EraseJob)
async def job(erase_id: uuid.UUID, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """A deletion's state (`queued`, `running`, `done`, `failed`) and what went so far, per table."""
    return await runtime.erase.job(erase_id)


@router.get(
    "/data/export",
    response_model=schemas.PerceptionExport | spaces_schemas.SpacesExport | recipes_schemas.RecipesExport,
    responses={501: {"model": schemas.ErrorResponse, "description": "not_implemented"}},
)
async def export(
    _: DeviceDep,
    runtime: RuntimeDep,
    family: Annotated[
        Literal["perception", "spaces", "recipes"],
        Query(
            description="What to export: `perception`, `spaces` or `recipes` (any other value is 400 "
            "`validation_failed`)"
        ),
    ],
) -> dict[str, Any]:
    """His data as data he can keep (GDPR Art. 20), one family a call. Contract 2.10, `perception`
    (`PerceptionExport`): what the second reading worked out, matters with their steps and who plays what,
    and the entities with their facets; ids, kinds, states, dates and facet values only, no mail text,
    attachment, snippet or quote; 404 `not_found` while the feature `perception` is off. `spaces`
    (`SpacesExport`): his spaces as stored, each with its history. Contract 2.13, `recipes`
    (`RecipesExport`): the recipes pisa drafted over its own tools, each with its whole text, the gaps it
    couldn't fill and the night's consolidation changes, as `pisa data export recipes`. Any paired device may
    read it."""
    if family == "spaces":
        return {"family": family, "generated_at": runtime.clock(), **await runtime.spaces.export()}
    if family == "recipes":
        return {
            "family": family,
            "generated_at": runtime.clock(),
            **shown(await runtime.recipes.view(), text=True),
        }
    if not perception_on(runtime.enabled):
        raise PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")
    async with runtime.pool.connection() as conn:
        found = await export_store.read(conn)
    return {"family": family, "generated_at": runtime.clock(), **found}
