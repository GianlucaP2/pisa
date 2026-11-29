"""Notices: what Pisa means to say to the user and has not yet, listed and cancelled (contract 2.6)."""

from typing import Annotated

from fastapi import APIRouter, Query, Response

from pisa.api import schemas
from pisa.api.deps import DeviceDep, RuntimeDep
from pisa.api.rest import ERROR_RESPONSES
from pisa.services import notices

router = APIRouter(prefix="/v1/notices", tags=["notices"], responses=ERROR_RESPONSES)


@router.get("", response_model=schemas.NoticesResponse)
async def list_notices(
    _: DeviceDep,
    runtime: RuntimeDep,
    state: Annotated[
        notices.State,
        Query(
            description="`pending`: stored and not yet delivered; `held`: kept back by quiet mode; "
            "`scheduled`: alerts the phone holds itself; `all`: the three"
        ),
    ] = "pending",
    limit: Annotated[int, Query(ge=1, le=notices.LIMIT_MAX)] = notices.LIMIT_DEFAULT,
    cursor: Annotated[
        str | None, Query(max_length=100, description="`next_cursor` of the page before")
    ] = None,
) -> dict[str, object]:
    """What is waiting to reach the user, soonest first."""
    return await notices.list_notices(
        runtime.pool, runtime.owner, runtime.clock(), state=state, limit=limit, cursor=cursor
    )


@router.delete("/{notice_id}", status_code=204)
async def cancel_notice(notice_id: str, _: DeviceDep, runtime: RuntimeDep) -> Response:
    """Cancel one notice (no signature: it only stops something). A stored one is closed as never delivered;
    an alert on the phone (`local:<id>`) is left out of the next schedule, so the phone cancels it. It never
    closes or deletes the task, event or reminder behind it. 404 `not_found`; 409 `notice_delivered` once it
    reached the user. A repeat is 204."""
    async with runtime.pool.connection() as conn, conn.transaction():
        await notices.cancel(conn, notice_id, runtime.clock())
    return Response(status_code=204)
