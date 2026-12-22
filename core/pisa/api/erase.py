"""Their deletion by family and age. GET the preview (how many rows, per table, and the rows that go
with them), then POST the delete with a signature (`device` challenge, op `erase`, target
`<family>:<YYYY-MM-DD>`) by a key of this device that the signing policy accepts for `erase` (contract
2.8), always, even before pisa holds any key. The delete runs in the background:
POST answers 202 with the job at once, GET /v1/data/erase/{erase_id} its state and counts (no second
signature). The POST answers the job `queued` at once and counts inside it; the same family and day
while one is queued or running answers that job (the same `erase_id`); GET /v1/data/erase lists their latest
jobs, so a phone that lost the 202 finds its own. No conversation tool reaches these routes.

Their export (GDPR Art. 20), one family a call, is a signed act from contract 2.15: `POST /v1/data/export`
(op `data_export`, target the family, class `egress`). The unsigned `GET /v1/data/export` answers 403
`biometric_required` to every client and never the data. `pisa data export` on the server is the owner's
shell, not a device, and needs no signature."""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Query

from pisa.api import recipes_schemas, schemas, spaces_schemas
from pisa.api.deps import DeviceDep, RuntimeDep, SignedDep
from pisa.api.perception import perception_on
from pisa.api.recipes import shown
from pisa.api.rest import ERROR_RESPONSES
from pisa.domain import erase as rules
from pisa.domain.errors import PisaError
from pisa.logging import get_logger
from pisa.perception.store import export as export_store

router = APIRouter(prefix="/v1", tags=["erase"], responses=ERROR_RESPONSES)
_log = get_logger("pisa.api.erase")
EXPORT_OP = "data_export"  # the signed bulk read (contract 2.15), target the family, class `egress`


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


# the unsigned bulk read's refusal (403 `biometric_required`), which an app below 2.15 shows as it comes
# TODO(A1 wording)
EXPORT_SIGNED_MESSAGE = (
    "Downloading all your data now needs your phone's confirmation, as other sensitive acts do."
)
EXPORT_SIGNED_ACTION = "Update the pisa app, then download your data from it again"  # TODO(A1 wording)
EXPORTS = schemas.PerceptionExport | spaces_schemas.SpacesExport | recipes_schemas.RecipesExport


@router.get(
    "/data/export",
    status_code=403,
    response_model=None,
    responses={
        403: {
            "model": schemas.ErrorResponse,
            "description": "biometric_required: always, whatever the client's contract, with no data",
        }
    },
)
async def export_unsigned(_: DeviceDep) -> None:
    """Contract 2.15: refused for every client, whatever contract it speaks (`X-Pisa-Contract` changes
    nothing, nor do signature headers): 403 `biometric_required`, with a message and an action the app can
    show, and never a byte of the data. Downloading all of a family of their data is the signed
    `POST /v1/data/export` (op `data_export`, class `egress`). Up to 2.14 this read answered the export to
    any paired device."""
    _log.info("data_export_refused", why="unsigned read")
    raise PisaError("biometric_required", EXPORT_SIGNED_MESSAGE, EXPORT_SIGNED_ACTION)


@router.post(
    "/data/export",
    response_model=EXPORTS,
    responses={
        403: {"model": schemas.ErrorResponse, "description": "biometric_required, signature_kind_required"},
        501: {"model": schemas.ErrorResponse, "description": "not_implemented"},
    },
)
async def export(
    body: schemas.DataExportIn, _: DeviceDep, runtime: RuntimeDep, signed: SignedDep
) -> dict[str, Any]:
    """Contract 2.15: his data as data he can keep (GDPR Art. 20), one family a call, signed always (`device`
    challenge, op `data_export`, target the family, class `egress`) by a key of this device that the signing
    policy accepts, even before pisa holds any key: 403 `biometric_required` unsigned, for another family or
    op, or with a nonce used before; 403 `signature_kind_required` (with `required`) for a key below the
    policy's `egress`; 409 `policy_changed`. `perception` (`PerceptionExport`): what the second reading
    worked out, matters with their steps and who plays what, and the entities with their facets; ids, kinds,
    states, dates and facet values only, no mail text, attachment, snippet or quote; 404 `not_found` while
    the feature `perception` is off. `spaces` (`SpacesExport`): his spaces as stored, each with its history.
    `recipes` (`RecipesExport`): the recipes pisa drafted over its own tools, each with its whole text, the
    gaps it couldn't fill and the night's consolidation changes, as `pisa data export recipes`."""
    family = body.family
    kind = await runtime.autopilot.keys.guard(
        EXPORT_OP, family, signed.nonce, signed.signature, signed.key_id, always=True,
        device_id=signed.device_id,
    )  # fmt: skip
    _log.info("data_export_signed", family=family, kind=kind)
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
