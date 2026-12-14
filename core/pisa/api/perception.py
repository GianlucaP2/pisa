"""Perception (contract 2.9, additive): the second reading of their mail, what pisa asks, and the quiet "maybe
late" lines of the day page. A 2.8 app never sees these routes.

`GET /v1/perception` the state; `POST /v1/perception` turns it on or off, signed (`perception_on`, class
`egress`; `perception_off`, class `account`), and with `delete` turns it off and deletes what pisa worked
out, signed as the erase it also is. `GET /v1/questions` and `GET /v1/perception/maybe_late` are pure
reads: they release nothing and write nothing. `POST /v1/questions/{id}/answer` and `/undo` are signed
(`perception_answer`, class `account`) over a target that names the question and the reply, so a signature
for another reply is refused (403); they answer 503 `try_again` when the loop's lock is not free in five
seconds.

All of it is 404 `not_found` while the experimental feature `perception` is off. While the gate of
`perception.cards` is closed (design D18, `Runtime.cards`), both GETs answer empty
lists and the answer routes 404. The service behind it is the runtime's `perception`
(`services/perception_live.py`): the routes here sign, gate and shape; it reads and writes the store."""

import uuid
from datetime import date, datetime, time, timedelta
from functools import cache
from typing import Annotated, Any, Literal, Protocol
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query

from pisa.api import schemas
from pisa.api.deps import (
    ContractDep,
    DeviceDep,
    LangDep,
    RuntimeDep,
    SignedDep,
    client_at_least,
    require_ai_consent,
)
from pisa.api.rest import ERROR_RESPONSES
from pisa.domain import disclosure as disclosure_rules
from pisa.domain import erase as erase_rules
from pisa.domain.errors import PisaError
from pisa.logging import get_logger
from pisa.perception.live import open_list, reply
from pisa.perception.store import export as export_store
from pisa.perception.store import policy as promotion
from pisa.perception.store import questions
from pisa.services.devices import Device
from pisa.services.perception_live import NotReady
from pisa.services.runtime import Runtime
from pisa.settings import get_perception_settings

_log = get_logger("pisa.api.perception")
FEATURE = "perception"  # the experimental feature (`PISA_EXPERIMENTAL`) that makes the routes exist
UNDO = "undo"
BACKFILL_OP = "perception_backfill"  # the signed past-days read (contract 2.12), target `days:<n>`
CONTENT_FROM = "2.10"  # the contract minor from which the two reads carry real content (`X-Pisa-Contract`)


def perception_on(enabled: object) -> bool:
    """The experimental feature `perception` is on (the routes exist)."""
    return FEATURE in frozenset(enabled)  # type: ignore[call-overload]


def cards_on(runtime: Runtime) -> bool:
    """`perception.cards` is served: the feature is on and the gate (D18, `Runtime.cards`) is open."""
    return perception_on(runtime.enabled) and runtime.cards


class StateLike(Protocol):
    """What the loop's façade says of the opt-in (`pisa.perception.live.State`): codes and instants."""

    enabled: bool
    started_at: datetime | None
    paused_code: str | None
    paused_since: datetime | None
    backfill: Any


class Perception(Protocol):
    """What the routes need of the runtime's `perception` (the loop's façade, `services/perception_live.py`,
    `pisa.perception.live.Live`). `questions` and `maybe_late` answer empty while the user's opt-in is off;
    `answer` and `undo` raise `reply.Busy` when the loop's lock is not free in five seconds, and
    `PisaError` for a refusal (404, 409, 410)."""

    async def state(self) -> StateLike: ...
    async def turn_on(self) -> StateLike: ...
    async def start_backfill(self, days: int) -> StateLike: ...
    async def stop_backfill(self) -> StateLike: ...
    async def backfill_preview(self, days: int) -> dict[str, Any]: ...
    async def turn_off(self) -> StateLike: ...
    async def questions(self, lang: str) -> dict[str, Any]: ...
    async def maybe_late(self, lang: str) -> list[dict[str, Any]]: ...
    async def open_matters(self, lang: str) -> dict[str, Any]: ...
    async def answer(
        self, question: str, reply: str, choice: str | None, answer_id: str, device: str, op_id: str,
        lang: str,
    ) -> dict[str, Any]: ...  # fmt: skip
    async def undo(self, question: str, device: str, op_id: str, lang: str) -> dict[str, Any]: ...


def _gate(runtime: RuntimeDep) -> None:
    if not perception_on(runtime.enabled):
        raise PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")


def _service(runtime: RuntimeDep) -> Perception:
    found = getattr(runtime, "perception", None)
    if found is None:  # the loop is not running in this process
        raise PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")
    return found  # type: ignore[no-any-return]


Service = Annotated[Perception, Depends(_service)]
router = APIRouter(
    prefix="/v1", tags=["perception"], responses=ERROR_RESPONSES, dependencies=[Depends(_gate)]
)


@cache
def _per_day() -> int:
    return questions.load_config().budget


def _busy() -> PisaError:
    return PisaError("try_again", "Busy right now.", "Try again in a moment")


def _today(runtime: Runtime) -> date:
    return runtime.clock().astimezone(ZoneInfo(runtime.owner.tz)).date()


def _tomorrow(runtime: Runtime) -> date:
    """The day of "everything up to now" in their zone, as `EraseService.turn_off_and_delete` computes it."""
    return _today(runtime) + timedelta(days=1)


async def _released_today(runtime: Runtime) -> int:
    tz = ZoneInfo(runtime.owner.tz)
    start = datetime.combine(_today(runtime), time.min, tz)
    async with runtime.pool.connection() as conn:
        if (await (await conn.execute("SELECT to_regclass('perception.question')")).fetchone()) == (None,):
            return 0  # the store is not migrated here: nothing was asked
        row = await (
            await conn.execute(
                "SELECT count(*) FROM perception.question WHERE released_at >= %s AND released_at < %s "
                "AND kind <> %s",
                (start, start + timedelta(days=1), questions.APPLIED),
            )
        ).fetchone()
    return int(row[0]) if row is not None else 0


async def _ready(runtime: Runtime, device: Device, lang: str) -> dict[str, bool]:
    """What turning it on still needs: a model on the slot, an AI consent that covers it, a folder for pisa's
    copies of attachments."""
    async with runtime.pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT model_ref FROM model_slots WHERE id = %s", (disclosure_rules.PERCEPTION_SLOT,)
            )
        ).fetchone()
    try:
        await require_ai_consent(runtime, device, lang)
        consent = True
    except PisaError as refused:
        consent = refused.code != "ai_consent_required"
    return {
        "model": row is not None and bool(row[0]),
        "consent": consent,
        "storage": bool(get_perception_settings().perception_blobs),
    }


async def _view(runtime: Runtime, device: Device, lang: str, state: StateLike) -> dict[str, Any]:
    """`PerceptionState` from the façade's state: codes, instants and counts only."""
    shown = getattr(state, "backfill", None)
    return {
        **(
            {"backfill": {"state": shown.state, "read": shown.read, "total": shown.total}}
            if shown is not None
            else {}
        ),
        "enabled": state.enabled,
        "key_promotion": await runtime.settings_service.key_promotion(),
        "since": state.started_at if state.enabled else None,
        "ready": await _ready(runtime, device, lang),
        "paused": (
            {"code": state.paused_code, "since": state.paused_since}
            if state.paused_code is not None and state.paused_since is not None
            else None
        ),
        "budget": {"per_day": _per_day(), "released_today": await _released_today(runtime)},
    }


@router.get("/perception", response_model=schemas.PerceptionState, response_model_exclude_unset=True)
async def get_state(
    device: DeviceDep, runtime: RuntimeDep, lang: LangDep, service: Service
) -> dict[str, Any]:
    """Whether the second reading is on and what it still needs (`ready`), why it waits (`paused`: a code),
    and today's question budget. 404 `not_found` while the feature is off on this server."""
    return await _view(runtime, device, str(lang), await service.state())


@router.post("/perception", response_model=schemas.PerceptionState, response_model_exclude_unset=True)
async def set_state(
    body: schemas.PerceptionIn, device: DeviceDep, runtime: RuntimeDep, lang: LangDep, signed: SignedDep,
    service: Service,
) -> dict[str, Any]:  # fmt: skip
    """Contract 2.10: with `key_promotion` instead of `enabled`, set whether pisa applies a step on
    its own from
    a key it can stand behind (signed: op `perception_key_promotion`, target `on` or `off`; the answer is the
    state, with `key_promotion`). It is off on a fresh install, and only this signed call changes it.
    Turn the second reading on (signed: op `perception_on`, target `on`, class `egress`) or off (op
    `perception_off`, target `off`). Only the mail that arrives after it is turned on is read; the past
    days are their own signed act (contract 2.12, `POST /v1/perception/backfill`). What pisa already worked
    out stays under its retention. With `delete`, off and everything pisa worked out from their
    mail is deleted now (a job, in `erase`; op `erase`, target `perception:<YYYY-MM-DD>` of tomorrow). 403
    `biometric_required` or `signature_kind_required`; 409 `model_not_configured`, `ai_consent_required` or
    `perception_blob_root_missing` when it cannot start; 404 `not_found` while the feature is off."""
    if body.key_promotion is not None:
        await runtime.autopilot.keys.guard(
            promotion.OP, promotion.ON if body.key_promotion else promotion.OFF, signed.nonce,
            signed.signature, signed.key_id, always=True, device_id=signed.device_id,
        )  # fmt: skip
        await runtime.settings_service.set_key_promotion(body.key_promotion)
        return await _view(runtime, device, str(lang), await service.state())
    if body.enabled:
        await runtime.autopilot.keys.guard(
            "perception_on", "on", signed.nonce, signed.signature, signed.key_id, always=True,
            device_id=signed.device_id,
        )  # fmt: skip
        try:
            started = await service.turn_on()
        except NotReady as not_ready:  # what it still needs: 409, in the catalog's words
            raise not_ready.error(str(lang)) from None
        return await _view(runtime, device, str(lang), started)
    if body.delete:
        await runtime.autopilot.keys.guard(
            "erase", erase_rules.target("perception", _tomorrow(runtime)), signed.nonce, signed.signature,
            signed.key_id, always=True, device_id=signed.device_id,
        )  # fmt: skip
        job = await runtime.erase.turn_off_and_delete(service.turn_off, device_id=device.id)
        return await _view(runtime, device, str(lang), await service.state()) | {"erase": job}
    await runtime.autopilot.keys.guard(
        "perception_off", "off", signed.nonce, signed.signature, signed.key_id, always=True,
        device_id=signed.device_id,
    )  # fmt: skip
    return await _view(runtime, device, str(lang), await service.turn_off())


@router.post(
    "/perception/backfill", response_model=schemas.PerceptionState, response_model_exclude_unset=True
)
async def start_backfill(
    body: schemas.BackfillIn, device: DeviceDep, runtime: RuntimeDep, lang: LangDep, signed: SignedDep,
    service: Service,
) -> dict[str, Any]:  # fmt: skip
    """Contract 2.12 (D-188): read the mail of the past `days` days too, once for each time reading is
    turned on: its own signed act (op `perception_backfill`, target `days:<n>`, class `egress`), so the
    signature names the days. The answer comes at once, with `backfill` `running`: pisa fetches the days past
    its 7-day store and reads them afterwards, on the read's own cost cap, with the same rules as new mail.
    403 `biometric_required` or `signature_kind_required`; 404 `not_found` while reading is off (or the
    feature is); 400 `validation_failed` a second time in the same opt-in; 409 `model_not_configured`,
    `ai_consent_required` or `perception_blob_root_missing` when it cannot start."""
    await runtime.autopilot.keys.guard(
        BACKFILL_OP, f"days:{body.days}", signed.nonce, signed.signature, signed.key_id, always=True,
        device_id=signed.device_id,
    )  # fmt: skip
    try:
        started = await service.start_backfill(body.days)
    except NotReady as not_ready:
        raise not_ready.error(str(lang)) from None
    return await _view(runtime, device, str(lang), started)


@router.post(
    "/perception/backfill/stop", response_model=schemas.PerceptionState, response_model_exclude_unset=True
)
async def stop_backfill(
    device: DeviceDep, runtime: RuntimeDep, lang: LangDep, service: Service
) -> dict[str, Any]:
    """Contract 2.12: stop the past-days read only. No further mail of it is read, its `backfill.state`
    becomes `stopped`, the fetched mail it will never read is deleted, and reading itself stays on. Not
    signed: it only does less. With no read running, the state as it is (no error)."""
    return await _view(runtime, device, str(lang), await service.stop_backfill())


@router.get("/perception/backfill-preview", response_model=schemas.BackfillPreview)
async def backfill_preview(
    _: DeviceDep,
    service: Service,
    days: Annotated[int, Query(ge=1, le=30, description="the past days to read, 1 to 30")],
) -> dict[str, Any]:
    """Contract 2.12: what the read of the past `days` days would do, before the user signs it: the
    mails that would reach the model and the read's own cost cap. A pure read of counts (no mail text, no
    sender), allowed while the second reading is off; 400 `validation_failed` for `days` outside 1 to 30; 409
    when it cannot start (`model_not_configured`, `ai_consent_required`, `perception_blob_root_missing`); 404
    `not_found` while the feature is off."""
    try:
        stated = await service.backfill_preview(days)
    except NotReady as not_ready:
        raise not_ready.error() from None
    return {"mails": stated["mails"], "cap_eur": stated["cap_eur"]}


@router.get(
    "/data/export",
    response_model=schemas.PerceptionExport,
    responses={501: {"model": schemas.ErrorResponse, "description": "not_implemented"}},
)
async def export(
    _: DeviceDep,
    runtime: RuntimeDep,
    family: Annotated[
        Literal["perception"],
        Query(description="What to export: only `perception` (any other value is 400 `validation_failed`)"),
    ],
) -> dict[str, Any]:
    """Contract 2.10: what the second reading worked out, as data they can keep (`PerceptionExport`): matters
    with their steps and who plays what, and the entities with their facets. Ids, kinds, states, dates and
    facet values only: no mail text, attachment, snippet or quote. Only the current state, in a fixed order.
    Any paired device may read it; 404 `not_found` while the feature `perception` is off."""
    async with runtime.pool.connection() as conn:
        found = await export_store.read(conn)
    return {"family": family, "generated_at": runtime.clock(), **found}


@router.get("/perception/maybe_late", response_model=schemas.MaybeLate)
async def maybe_late(
    _: DeviceDep, runtime: RuntimeDep, lang: LangDep, service: Service, contract: ContractDep
) -> dict[str, Any]:
    """The quiet lines of the day page: a step pisa expected by now and hasn't seen, of a matter it can stand
    behind (at most 3, the last 3 days). No push, no badge, never spoken. A pure read; empty while the user's
    opt-in is off or `perception.cards` is not served. Contract 2.10: the optional header `X-Pisa-Contract`
    says the minor the client speaks; with 2.10 or later the lines carry real content, absent, unparsable
    or older they are empty, as in 2.9."""
    served = cards_on(runtime) and client_at_least(contract, CONTENT_FROM)
    items = await service.maybe_late(str(lang)) if served else []
    return {"items": items, "day": _today(runtime).isoformat()}


@router.get("/perception/matters", response_model=schemas.OpenMatters)
async def open_matters(_: DeviceDep, lang: LangDep, service: Service) -> dict[str, Any]:
    """Contract 2.12: what is still open from their mail, the same matters as the chat's open list: the open
    ones and those closed in the last 7 days, the user's own only. Structured fields only: ids, kinds, states,
    the party's name as the mail wrote it, a wait's event, side and day, the mails' ids; no sentence and no
    mail text. A pure read; empty while the user's opt-in is off (no cards' gate: it is a pull, as the
    chat's); 404 `not_found` while the feature is off."""
    found = await service.open_matters(str(lang))
    items = [
        {
            "matter_id": it["matter_id"],
            "kind": it["kind"],
            "party": it["party"],
            "state": it["state"],
            "waits_for": None
            if it["waits_for"] is None
            else {k: it["waits_for"][s] for k, s in (("event", "event"), ("by", "by"), ("due", "due_on"))},
            "closed_at": it["closed_at"],
            "mails": [ref.removeprefix("email:") for ref in it["sources"]],
        }
        for it in found["items"]
    ]
    _log.info("perception_matters_read", items=len(items), open=sum(it["closed_at"] is None for it in items))
    return {"items": items, "closed_days": open_list.CLOSED_DAYS}


@router.get("/questions", response_model=schemas.QuestionList)
async def list_questions(
    _: DeviceDep, runtime: RuntimeDep, lang: LangDep, service: Service, contract: ContractDep
) -> dict[str, Any]:
    """What pisa asks now: the released, unexpired questions, oldest first, with the day's budget. Shown when
    the app opens, never pushed. A pure read: it releases nothing, so reading twice changes nothing.
    Contract 2.10: the optional header `X-Pisa-Contract` says the minor the client speaks; with 2.10 or later
    the list carries real content (and the `applied` kind), absent, unparsable or older it is empty, as in
    2.9."""
    if not (cards_on(runtime) and client_at_least(contract, CONTENT_FROM)):
        return {
            "questions": [],
            "budget": {"per_day": _per_day(), "released_today": 0},
            "day": _today(runtime).isoformat(),
        }
    return await service.questions(str(lang))


async def _undone_by(runtime: Runtime, question: uuid.UUID, nonce: str | None) -> bool:
    """Whether an `applied` card was undone by this very signed undo (its nonce, `question.undone_by`)."""
    if not nonce:
        return False
    async with runtime.pool.connection() as conn:
        if (await (await conn.execute("SELECT to_regclass('perception.question')")).fetchone()) == (None,):
            return False
        row = await (
            await conn.execute(
                "SELECT 1 FROM perception.question WHERE id = %s AND kind = %s AND reply = %s "
                "AND undone_by = %s",
                (question, questions.APPLIED, questions.APPLIED_REPLY, nonce),
            )
        ).fetchone()
    return row is not None


def _target(question: uuid.UUID, body: schemas.QuestionAnswerIn) -> str:
    """The signed target: `<id>:<reply>`, or `<id>:yes:<choice>` (a choice goes with a yes only)."""
    if body.choice is not None and body.reply != "yes":
        raise PisaError(
            "validation_failed", f"There is no option {body.choice!r} in these options.", "Check the request"
        )
    return f"{question}:{body.reply}" + (f":{body.choice}" if body.choice else "")


@router.post("/questions/{question_id}/answer", response_model=schemas.QuestionAnswered)
async def answer(
    question_id: uuid.UUID, body: schemas.QuestionAnswerIn, device: DeviceDep, runtime: RuntimeDep,
    lang: LangDep, signed: SignedDep, service: Service,
) -> dict[str, Any]:  # fmt: skip
    """Answer a question: `yes`, `no`, `not_now` or `never` (a contradiction's yes also says which side).
    Signed (op `perception_answer`, target `<id>:<reply>` or `<id>:yes:<choice>`, class `account`): a
    signature for another target is 403. The same `answer_id` again answers the first result with 200. 404
    `not_found`; 409 `question_decided` (answered under another `answer_id`); 410 `question_expired`; 400
    `validation_failed`; 503 `try_again` when the loop holds the store for more than five seconds (nothing
    was done)."""
    if not cards_on(runtime):
        raise PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")
    target = _target(question_id, body)
    await runtime.autopilot.keys.guard(
        "perception_answer", target, signed.nonce, signed.signature, signed.key_id, always=True,
        device_id=signed.device_id,
    )  # fmt: skip
    try:
        return await service.answer(
            str(question_id), body.reply, body.choice, str(body.answer_id), str(device.id),
            signed.nonce or "", str(lang),
        )  # fmt: skip
    except reply.Busy:
        raise _busy() from None


@router.post("/questions/{question_id}/undo", response_model=schemas.QuestionUndone)
async def undo(
    question_id: uuid.UUID, device: DeviceDep, runtime: RuntimeDep, lang: LangDep, signed: SignedDep,
    service: Service,
) -> dict[str, Any]:  # fmt: skip
    """Take the last answer back within 24 hours: the question is asked again until it expires. Signed (op
    `perception_answer`, target `<id>:undo`). 409 `undo_expired` after 24 hours or with no answer; 410
    `question_expired`; 503 `try_again` as for an answer. Contract 2.10: on an `applied` card, the undo
    takes back the step pisa applied on its own: from then on it is held and asked about as if pisa had not
    applied it, and the card is decided; 409 `undo_expired` once the card expired, 409 `question_decided`
    when it was undone already; the same signed undo again (its nonce) answers the first result."""
    if not cards_on(runtime):
        raise PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")
    if await _undone_by(runtime, question_id, signed.nonce):  # its nonce is spent: the first result
        return {"question": str(question_id), "state": "released"}
    await runtime.autopilot.keys.guard(
        "perception_answer", f"{question_id}:{UNDO}", signed.nonce, signed.signature, signed.key_id,
        always=True, device_id=signed.device_id,
    )  # fmt: skip
    try:
        return await service.undo(str(question_id), str(device.id), signed.nonce or "", str(lang))
    except reply.Busy:
        raise _busy() from None
