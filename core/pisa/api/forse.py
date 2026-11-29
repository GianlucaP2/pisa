"""The Forse lane, the evidence of a task and the storylines (contract 2.6)."""

from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Response

from pisa.api import schemas
from pisa.api.deps import DeviceDep, LangDep, RuntimeDep
from pisa.api.rest import ERROR_RESPONSES
from pisa.services import forse, storyline_api, storylines, task_proposals
from pisa.services.tasks import task_json

router = APIRouter(tags=["forse"], responses=ERROR_RESPONSES)
storylines_router = APIRouter(tags=["storylines"], responses=ERROR_RESPONSES)


def _italian(lang: object) -> bool:
    return str(lang).lower().startswith("it")


@router.get("/v1/forse", response_model=schemas.ForseList)
async def list_forse(
    _: DeviceDep,
    runtime: RuntimeDep,
    lang: LangDep,
    state: Annotated[
        forse.State,
        Query(
            description="`open` (the default): waiting for an answer; `snoozed`: put off; `answered`: "
            "accepted, rejected or expired; `all`: every one"
        ),
    ] = "open",
    limit: Annotated[int, Query(ge=1, le=forse.LIMIT_MAX)] = forse.LIMIT_DEFAULT,
    cursor: Annotated[
        str | None, Query(max_length=20, description="`next_cursor` of the page before")
    ] = None,
) -> dict[str, Any]:
    """What Pisa is not sure enough of to act on, newest first, with its evidence. It is a lane of its own,
    never mixed with the tasks."""
    async with runtime.pool.connection() as conn, conn.transaction():
        return await forse.list_items(
            conn, state=state, limit=limit, cursor=cursor, tz=runtime.owner.tz, italian=_italian(lang),
            now=runtime.clock(),
        )  # fmt: skip


@router.get("/v1/forse/{item_id}", response_model=schemas.ForseItem)
async def get_forse(item_id: str, _: DeviceDep, runtime: RuntimeDep, lang: LangDep) -> dict[str, Any]:
    """One item with its evidence. 404 `not_found` for an unknown id."""
    async with runtime.pool.connection() as conn, conn.transaction():
        return await forse.get_item(
            conn, item_id, tz=runtime.owner.tz, italian=_italian(lang), now=runtime.clock()
        )


@router.post("/v1/forse/{item_id}/answer", response_model=schemas.ForseAnswered)
async def answer_forse(
    item_id: str, body: schemas.ForseAnswer, _: DeviceDep, runtime: RuntimeDep, lang: LangDep
) -> dict[str, Any]:
    """One of the four answers: `yes`; `no` with a `reason` code; `not_now` (with `until`, or until the thread
    moves); `always_sender` (yes, and this sender's items are shown at once, except money, health and
    the law).
    Not signed: it changes only the user's own list and sends nothing, and it can be undone for 24 hours. 400
    `validation_failed` for a `no` without a reason or an `until` in the past; 404 `not_found`; 409
    `forse_decided` when it was answered already."""
    now = runtime.clock()
    async with runtime.pool.connection() as conn, conn.transaction():
        owner = await storylines.owner_context(conn, runtime.owner)
        out = await forse.answer(
            conn, item_id, body.model_dump(exclude_unset=True), now=now, owner=owner, italian=_italian(lang)
        )
    task_id = out.pop("task_id", None)
    if "undo" in out or "task" in out or task_id is not None:
        out["task"] = task_json(await runtime.tasks.get(task_id), runtime.tasks.tz, lang) if task_id else None
    return out


@router.post("/v1/forse/{item_id}/undo", response_model=schemas.ForseAnswered)
async def undo_forse(item_id: str, _: DeviceDep, runtime: RuntimeDep, lang: LangDep) -> dict[str, Any]:
    """Take the last answer back: the item is open again, a yes takes its event out of the storyline, and the
    rule an `always_sender` made goes. 409 `undo_expired` after 24 hours or when there is no answer."""
    async with runtime.pool.connection() as conn, conn.transaction():
        owner = await storylines.owner_context(conn, runtime.owner)
        return await forse.undo(conn, item_id, now=runtime.clock(), owner=owner, italian=_italian(lang))


@router.delete("/v1/forse/rules/{rule_id}", status_code=204)
async def delete_sender_rule(rule_id: str, _: DeviceDep, runtime: RuntimeDep) -> Response:
    """Forget the rule an `always_sender` made. Not signed; a rule already gone: 204 again."""
    async with runtime.pool.connection() as conn, conn.transaction():
        await forse.delete_rule(conn, rule_id)
    return Response(status_code=204)


@router.get("/v1/task-proposals", response_model=schemas.TaskProposals)
async def list_task_proposals(_: DeviceDep, runtime: RuntimeDep, lang: LangDep) -> dict[str, Any]:
    """The changes Pisa proposes for tasks it made from email before it followed storylines: this one is
    over, void, waits for someone else, or is no task. Each with its task; nothing changes until the user
    accepts it. Oldest first."""
    async with runtime.pool.connection() as conn:
        found = await task_proposals.list_open(conn)
    out = []
    for one in found:
        task = await runtime.tasks.get(one["task_id"])
        out.append(
            {
                "id": one["id"],
                "reason": one["reason"],
                "created_at": one["created_at"].astimezone(ZoneInfo(runtime.tasks.tz)).isoformat(),
                "task": task_json(task, runtime.tasks.tz, lang),
            }
        )
    return {"proposals": out}


@router.post("/v1/task-proposals/{proposal_id}/accept", response_model=schemas.TaskProposalAccepted)
async def accept_task_proposal(
    proposal_id: str, _: DeviceDep, runtime: RuntimeDep, lang: LangDep
) -> dict[str, Any]:
    """The user's yes: the task changes as the proposal says (done, dismissed or waiting). Not signed: like
    dismissing a task or answering yes in the Forse lane, it changes only the user's own list and sends
    nothing. Said twice it answers the same. 404 `not_found` for an unknown or refused proposal; 400
    `validation_failed` when the task has moved past it."""
    async with runtime.pool.connection() as conn, conn.transaction():
        owner = await storylines.owner_context(conn, runtime.owner)
        task_id, reason = await task_proposals.accept(conn, proposal_id, runtime.clock(), owner)
    return {"reason": reason, "task": task_json(await runtime.tasks.get(task_id), runtime.tasks.tz, lang)}


@router.get("/v1/items/{item_id}/evidence", response_model=schemas.ItemEvidence)
async def item_evidence(
    item_id: str,
    _: DeviceDep,
    runtime: RuntimeDep,
    chunks: Annotated[
        str,
        Query(max_length=400, description="the chunk ids the evidence cites, comma apart (`c1,c2`)"),
    ] = "",
) -> dict[str, Any]:
    """ "Open the message": the item and only the chunks an evidence cites, never the whole message. After the
    30 days `available` is false and every `text` is null. Not signed. 404 `not_found` for an unknown item or
    a chunk it does not hold."""
    async with runtime.pool.connection() as conn:
        return await storyline_api.item_evidence(
            conn, item_id, [c for c in chunks.split(",") if c], runtime.owner.tz, runtime.clock()
        )


@router.get("/v1/tasks/{task_id}/evidence", response_model=schemas.Evidence)
async def task_evidence(task_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """What a task rests on: the quoted words that made it, who wrote them, where they came from. 404
    `not_found` for a task with none (one the user made themselves)."""
    async with runtime.pool.connection() as conn:
        return await storyline_api.task_evidence(conn, task_id, runtime.owner.tz, runtime.clock())


@storylines_router.get("/v1/storylines", response_model=schemas.StorylinesResponse)
async def list_storylines(
    _: DeviceDep,
    runtime: RuntimeDep,
    lang: LangDep,
    state: Annotated[
        storyline_api.State, Query(description="`open` (the default), `closed` or `all`")
    ] = "open",
    limit: Annotated[int, Query(ge=1, le=forse.LIMIT_MAX)] = forse.LIMIT_DEFAULT,
    cursor: Annotated[
        str | None, Query(max_length=20, description="`next_cursor` of the page before")
    ] = None,
) -> dict[str, Any]:
    """The storylines Pisa follows, most recently moved first, as structured cards. Read only."""
    async with runtime.pool.connection() as conn:
        return await storyline_api.list_storylines(
            conn, state=state, limit=limit, cursor=cursor, tz=runtime.owner.tz, italian=_italian(lang),
            now=runtime.clock(),
        )  # fmt: skip


@storylines_router.get("/v1/storylines/{storyline_id}", response_model=schemas.StorylineDetail)
async def get_storyline(
    storyline_id: str, _: DeviceDep, runtime: RuntimeDep, lang: LangDep
) -> dict[str, Any]:
    """One storyline: its card and its events in order, the ones taken back included and marked. 404
    `not_found`."""
    async with runtime.pool.connection() as conn:
        return await storyline_api.get_storyline(
            conn, storyline_id, tz=runtime.owner.tz, italian=_italian(lang), now=runtime.clock()
        )
