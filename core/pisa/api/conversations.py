"""A device's conversations: a new one at the user's word (`POST /v1/conversations/new`), the earlier ones
read back (`GET /v1/conversations`, `GET /v1/conversations/{id}/turns`: what a relaunched app redraws, with
what each turn showed), and all of them deleted (`DELETE /v1/conversations/{threadId}`; what it deletes is
what they read).

The server keeps one thread id per device, `conversation:<deviceId>` (CONTRACT-2 §3.1), holding its
conversations over time: a new one after 30 minutes of silence, or at `POST /v1/conversations/new`. The thread
ids a client gives its own runs all land in it. Only the device that owns it deletes it (403
`other_device` for another's; 404 `not_found` for a thread no device owns), always signed: a `device`
challenge, op `conversation`, target the thread id, by a key of this device that the signing policy
accepts for `erase` (contract 2.8), even on a fresh install. What goes: its messages and what came from them,
its REST turns
and its talks (`services.retention.forget_device_conversation`); its open talk ends first; and, as at
`POST /new`, the short-lived state the server holds in memory for it (`start_fresh`, security review CD-1).
Tasks, reminders and Memoria stay. Deleting it again answers 204 too."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query, Request, Response

from pisa.api import schemas
from pisa.api.deps import DeviceDep, RuntimeDep, SignedDep, client_at_least, client_contract
from pisa.api.rest import ERROR_RESPONSES
from pisa.domain.errors import PisaError
from pisa.domain.places import PICK_FROM, without_links
from pisa.services import conversation_history, retention
from pisa.services.runtime import Runtime
from pisa.services.session_registry import SessionRegistry

router = APIRouter(prefix="/v1/conversations", tags=["conversations"], responses=ERROR_RESPONSES)

THREAD_PREFIX = "conversation:"
OP = "conversation"


def _unknown() -> PisaError:
    return PisaError(
        "not_found",
        "There is no such conversation thread: the server keeps one per device, conversation:<deviceId>.",
        "Use this device's thread, conversation:<its device id>",
    )


def device_of(thread_id: str) -> uuid.UUID | None:
    """The device a server conversation thread names (`conversation:<deviceId>`), or None."""
    if not thread_id.startswith(THREAD_PREFIX):
        return None
    try:
        return uuid.UUID(thread_id.removeprefix(THREAD_PREFIX))
    except ValueError:
        return None


def start_fresh(runtime: Runtime, device_id: uuid.UUID) -> None:
    """What the server holds in memory for the device's conversation, forgotten: the conversation service's
    short-lived state (its last turn, what Pisa last said, objects and taps, the reading, the reflex's lines
    and facts) and its live socket's (the words said before, the last final). `POST /new` and the DELETE both
    run it, so a new conversation and a deleted one can't drift apart (security review CD-1)."""
    runtime.conversations.forget_short_lived(device_id)
    live = runtime.live
    session = live.session(device_id) if isinstance(live, SessionRegistry) else None
    if session is not None:
        session.new_conversation()


@router.get("", response_model=schemas.ConversationList)
async def listed(
    device: DeviceDep,
    runtime: RuntimeDep,
    limit: Annotated[int, Query(ge=1, le=100, description="how many conversations, 1 to 100")] = 20,
    before: Annotated[
        uuid.UUID | None,
        Query(description="the `next_before` of the previous page: the conversations older than it"),
    ] = None,
) -> dict[str, Any]:
    """This device's conversations, newest first (by their newest message): id, started_at, last_at, the
    user's first words (at most 80 characters) and their turn count. A conversation with no message yet is
    not listed.
    Only this device's own; another device's are never in it."""
    async with runtime.pool.connection() as conn:
        items, next_before = await conversation_history.conversations(conn, device.id, limit, before)
    return {"items": items, "next_before": next_before}


@router.get("/{conversation_id}/turns", response_model=schemas.ConversationTurns)
async def turns(
    conversation_id: Annotated[
        uuid.UUID, Path(description="a conversation of this device (`GET /v1/conversations`)")
    ],
    device: DeviceDep,
    runtime: RuntimeDep,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200, description="how many turns, 1 to 200")] = 50,
    before: Annotated[
        int | None, Query(ge=1, description="the `next_before` of the previous page: the turns older than it")
    ] = None,
) -> dict[str, Any]:
    """A conversation's turns as the server kept them: role, text, time, `spoken` (said in a talk) and
    `shown`, the objects the turn put on the screen as they were sent (kind, object_id, revision, and `ref` or
    `data`), so
    the app can draw them again; a places card's `pick` and `findings` only to a client that says contract
    2.13 or later (`X-Pisa-Contract`). The page is the newest `limit` turns before `before`, oldest first. 404
    `not_found` for a conversation this device doesn't have (another device's included)."""
    async with runtime.pool.connection() as conn:
        # a Google place a turn showed is read again from Google (D-183: none of its content is kept)
        found = await conversation_history.turns(
            conn, device.id, conversation_id, limit, before, places=runtime.places
        )
    if found is None:
        raise PisaError(
            "not_found",
            "This device has no such conversation.",
            "List this device's conversations with GET /v1/conversations",
        )
    page, next_before = found
    if not client_at_least(client_contract(request), PICK_FROM):  # a field its schema lacks never goes
        page = [turn | {"shown": without_links(turn["shown"])} for turn in page]
    return {"conversation_id": conversation_id, "turns": page, "next_before": next_before}


@router.post("/new", response_model=schemas.NewConversation)
async def new(device: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Start a new conversation for this device now (the app's "Nuova conversazione"): the next turn reaches
    the model with none of the earlier turns, as after 30 minutes of silence. Nothing is deleted, and nothing
    needs a signature; long-term memory (Memoria, episodes, tasks, reminders) is unchanged. A second call
    before any turn answers the same conversation."""
    conversation_id = await runtime.conversations.new_conversation(device.id)
    start_fresh(runtime, device.id)
    return {"conversation_id": conversation_id, "thread_id": f"{THREAD_PREFIX}{device.id}"}


@router.delete(
    "/{thread_id}",
    status_code=204,
    responses={403: {"model": schemas.ErrorResponse}},
)
async def delete(
    thread_id: Annotated[
        str, Path(max_length=120, description="the device's thread, conversation:<deviceId>")
    ],
    device: DeviceDep,
    runtime: RuntimeDep,
    signed: SignedDep,
) -> Response:
    """Delete this device's conversations (`conversation:<its device id>`, every one): their messages and
    what was derived from them, its REST turns and its talks (an open one ends first), and what the server
    held in memory for them, as at `POST /new`. Tasks, reminders and Memoria stay. Always signed
    (`device` challenge, op `conversation`, target the thread id in lowercase): 403 `biometric_required`
    otherwise. Another device's thread: 403 `other_device`; a thread no device owns: 404 `not_found`. Again:
    204."""
    owner = device_of(thread_id)
    if owner is None:
        raise _unknown()
    async with runtime.pool.connection() as conn:
        found = await (await conn.execute("SELECT 1 FROM devices WHERE id = %s", (owner,))).fetchone()
    if found is None:
        raise _unknown()
    if owner != device.id:
        raise PisaError(
            "other_device",
            "This conversation belongs to another device: only that device can delete it.",
            "Delete it from the device that had the conversation",
        )
    await runtime.autopilot.keys.guard(
        OP, f"{THREAD_PREFIX}{owner}", signed.nonce, signed.signature, signed.key_id,
        always=True, device_id=signed.device_id,
    )  # fmt: skip
    await runtime.talk.conversation_deleted(owner)  # closed and stored before its rows go
    await runtime.conversations.settle()  # a cancelled reply still being saved lands before the delete
    async with runtime.pool.connection() as conn:
        await retention.forget_device_conversation(conn, owner)
    start_fresh(runtime, owner)
    return Response(status_code=204)
