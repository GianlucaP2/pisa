"""His spaces in the app (`/v1/spaces`): the list, a space (what code fills is filled now), his own changes as
ops (actor owner: a tick, a reorder, a swap, a remove), undo, the history, delete, and the PDF manifest the
app typesets on the phone. pisa composes spaces in a conversation (the brain's space tools); after every
change the apps are told (`pisa.space.changed`)."""

from typing import Any

from fastapi import APIRouter, Request, Response

from pisa.api import spaces_schemas as schemas
from pisa.api.deps import DeviceDep, RuntimeDep, client_at_least, client_contract
from pisa.api.rest import ERROR_RESPONSES

router = APIRouter(prefix="/v1", tags=["spaces"], responses=ERROR_RESPONSES)
NAME_STOPS_FROM = "2.16"  # the contract minor from which the PDF manifest offers to name unnamed stops


@router.get("/spaces", response_model=schemas.Spaces)
async def list_spaces(_: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """His spaces, last changed first: title, revision, when, how many blocks."""
    return {"spaces": await runtime.spaces.listed()}


@router.get("/spaces/{space_id}", response_model=schemas.Space)
async def get_space(space_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """A space: its blocks in order. A leg's minutes, metres and line, a schedule item's hours and the events'
    content are filled now by code (Google's Routes and hours, Ticketmaster), never stored. 404
    `not_found`."""
    return await runtime.spaces.read(space_id)


@router.post("/spaces/{space_id}/ops", response_model=schemas.SpaceChanged)
async def change_space(
    space_id: str, body: schemas.SpaceOpsIn, _: DeviceDep, runtime: RuntimeDep
) -> dict[str, Any]:
    """His change, as ops on `base_revision` (all or none, one new revision, one undo group). 409
    `space_conflict` (with `revision`, the current one) when the space changed since; 400
    `validation_failed` for an op or a block outside the contract, `space_place_unknown` for a place that is
    not a Google place pisa holds; 404 `not_found`."""
    ops = [op.model_dump(exclude_none=True) for op in body.ops]
    done = await runtime.spaces.change(space_id, body.base_revision, ops, actor="owner")
    return {"space_id": space_id, "revision": done["revision"]}


@router.post("/spaces/{space_id}/undo", response_model=schemas.SpaceChanged)
async def undo_space(space_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Undo the latest change not undone yet: a turn of pisa's whole, or one change of his. 409
    `undo_expired` when there is none (or a later change makes it impossible)."""
    return await runtime.spaces.undo(space_id)


@router.get("/spaces/{space_id}/history", response_model=schemas.SpaceHistory)
async def space_history(space_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """The space's ops, newest first: who (pisa in a turn, or he), the op, and whether it was undone."""
    return {"items": await runtime.spaces.history(space_id)}


@router.get(
    "/spaces/{space_id}/pdf", response_model=schemas.SpacePdfManifest, response_model_exclude_unset=True
)
async def space_pdf(space_id: str, _: DeviceDep, runtime: RuntimeDep, request: Request) -> dict[str, Any]:
    """What the app typesets into the space's PDF, on the phone (no server copy): times, his own words, and
    one Google Maps link a place built from its id. No Places name or address (a place is named only by a
    label he typed or confirmed), no image, review or map. To a client that says contract 2.16 or later
    (`X-Pisa-Contract`), a space with unnamed stops also carries `name_stops`: he may name them with one
    `update` op a block (`label`, `label_by_owner`) on `revision`; the PDF never waits for it."""
    offer = client_at_least(client_contract(request), NAME_STOPS_FROM)
    return await runtime.spaces.pdf_manifest(space_id, offer_names=offer)


@router.delete("/spaces/{space_id}", status_code=204, response_class=Response)
async def delete_space(space_id: str, _: DeviceDep, runtime: RuntimeDep) -> Response:
    """Delete a space with its blocks and its history."""
    await runtime.spaces.delete(space_id)
    return Response(status_code=204)
