"""Approvals: the user's yes or no to Pisa's actions outside Pisa."""

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from pisa.api import schemas
from pisa.api.deps import DeviceDep, RuntimeDep, client_contract, from_notification
from pisa.api.rest import ERROR_RESPONSES
from pisa.domain.errors import RESUME_REFUSAL_STATUS, PisaError
from pisa.logging import get_logger
from pisa.services import approval_runs
from pisa.services.agui import JSON_WAIT_S, new_run_id
from pisa.services.background import Background

router = APIRouter(prefix="/v1", tags=["approvals"], responses=ERROR_RESPONSES)
_log = get_logger("pisa.approvals.api")
_background = Background()


def _finished(task: "asyncio.Future[Any]") -> None:
    if not task.cancelled() and task.exception() is not None:
        _log.warning("approval_resume_late_failed", cause=task.exception().__class__.__name__)


@router.get("/approvals", response_model=schemas.ApprovalsResponse)
async def list_approvals(
    _: DeviceDep,
    runtime: RuntimeDep,
    request: Request,
    status: Annotated[Literal["pending", "all"], Query(description="all: the last 30 days")] = "pending",
) -> dict[str, Any]:
    """A kind newer than the client's contract (`X-Pisa-Contract`; a 2.13 card) is left out for it, and so is
    each event of a space's batch (its own approval under the card's yes)."""
    return {"approvals": await runtime.approvals.list(status, client_contract(request))}


@router.get("/approvals/{approval_id}", response_model=schemas.ApprovalDetail)
async def get_approval(
    approval_id: str, _: DeviceDep, runtime: RuntimeDep, request: Request
) -> dict[str, Any]:
    """One approval, with `preview` (an email's whole text) for the app to show before the yes, and (contract
    2) `payload` and `recipients` exactly as hashed, so the phone recomputes the interrupt's digest from what
    it shows and offers Approve only when it matches. A kind newer than the client's contract
    (`X-Pisa-Contract`; a 2.13 card) is left out for it, as in the list: 404 not_found."""
    return await runtime.approvals.detail(approval_id, client_contract(request))


@router.get("/drafts/{draft_id}", response_model=schemas.DraftItem)
async def get_draft(draft_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """One of Pisa's drafts by id, for a `draft:<id>` object Pisa showed: the recipients and the whole
    text. 404 when unknown (kept 90 days)."""
    return await runtime.actions.draft_view(draft_id)


@router.post(
    "/approvals/{approval_id}/resume",
    response_model=schemas.CollectedRun,
    responses={
        202: {"model": schemas.RunAccepted, "description": "Still running after 8 s"},
        403: {"model": schemas.ErrorResponse, "description": "signature_kind_required"},
        410: {"model": schemas.ErrorResponse},
    },
)
async def resume(
    approval_id: str,
    body: approval_runs.ApprovalResumeIn,
    device: DeviceDep,
    runtime: RuntimeDep,
    request: Request,
) -> dict[str, Any]:
    """Contract 2: decide an approval outside the socket (a notification's action, the watch's reject), with
    the same `ApprovalResume` payload the socket's resume carries (CONTRACT-2 §6.1). When nothing runs, the
    error envelope: 404 not_found, 409 approval_decided or approval_changed, 410 approval_expired, 401
    biometric_required; contract 2.8: 403 signature_kind_required (`required`: the kind the signing policy
    asks), for a signature by a weaker key and for an unsigned approve from a device that holds no key of that
    kind (a reject needs none), and 409 policy_changed (the policy changed after the challenge: sign a new
    one). When the decision is taken, 200 with the resuming run collected (`events`: RUN_STARTED,
    `pisa.action_done` when it ran, RUN_FINISHED; RUN_ERROR `action_failed` when it ran and failed). 202
    with `runId` when the action still runs after 8 s: its outcome is in the Approvals list.
    `X-Pisa-Origin: notification` names a notification action; `watch` the watch (it only rejects). An
    approve of a kind newer than the client's contract (`X-Pisa-Contract`; a 2.13 card) is 404 not_found,
    as its list and its read leave it out."""
    by = "notification" if from_notification(request) else None
    run_id = new_run_id()
    deciding = asyncio.ensure_future(
        approval_runs.decide(
            runtime,
            approval_id,
            body.model_dump(exclude_none=True),
            device.id,
            by,
            rest=True,
            contract=client_contract(request),
        )
    )
    done, _ = await asyncio.wait({deciding}, timeout=JSON_WAIT_S)
    if not done:  # it goes on to its end (kept alive, its failure logged)
        _background.keep(deciding).add_done_callback(_finished)
        return JSONResponse({"runId": run_id}, status_code=202)  # type: ignore[return-value]
    try:
        approval = deciding.result()
    except PisaError as err:
        status = RESUME_REFUSAL_STATUS.get(err.code)
        if status is None:
            raise
        raise PisaError(err.code, err.message, err.action, status=status) from None
    thread = approval_runs.thread_of(str(approval["id"]))
    events = approval_runs.collected(
        str(device.id), thread, run_id, lambda w: approval_runs.write_outcome(w, approval)
    )
    return {"events": events}


@router.post("/approvals/{approval_id}/retry", response_model=schemas.Approval)
async def retry(approval_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Contract 2.8 (feature `approvals.one_yes`): the one Retry of a failed action, with the yes already
    given, while `retry_available` (a failure that proves nothing happened, not retried yet, the approval
    unexpired, the action unchanged). The approval after it ran: done, or failed again (no second Retry). An
    action whose outcome nobody knows (`outcome_unknown`) is never run again: it is read back from the
    provider and returned as it is now (done, handed_over, or still failed). 409 approval_decided (nothing to
    retry, or retried already), 409 approval_changed, 410 approval_expired."""
    try:
        return await runtime.approvals.retry(approval_id)
    except PisaError as err:
        if err.code == "approval_expired":
            raise PisaError(err.code, err.message, err.action, status=410) from None
        raise


@router.post(
    "/approvals/{approval_id}/undo",
    response_model=schemas.Approval,
    responses={
        403: {"model": schemas.ErrorResponse, "description": "signature_kind_required"},
        501: {
            "model": schemas.ErrorResponse,
            "description": "not_implemented: a server before 0.1.16 does not accept a body (the signed undo, "
            "contract 2.10); this one verifies it",
        },
    },
)
async def undo(
    approval_id: str,
    device: DeviceDep,
    runtime: RuntimeDep,
    body: approval_runs.ApprovalUndoIn | None = None,
) -> dict[str, Any]:
    """Calendar kinds, before `undo_until`: the event is as it was. Contract 2.10 (A1): an undo asks the key
    kind the signing policy asks for its approval's class (`send` or `money`, as its approve), and at least
    the policy the approval was decided under. With no body it runs only when that kind is `device`; above
    it 403 `signature_kind_required` (`required`), from any device: a key held is no key proved, and nothing
    is sent. The body is the signature of a signed undo (`nonce`, `signature`, `keyId` over the `pisa-undo/1`
    text of an `undo` challenge, `interrupt_id` `undo-<approval_id>`; `digest`: what the phone showed),
    checked before anything is undone: the approval as it is now (404, 400, 409 approval_decided when undone
    already, 409 approval_expired after its window), the digest (409 approval_changed), then the signature
    (the nonce spent at the first try; 403 biometric_required for a used, late or unknown challenge, another
    approval's or device's, or a key not of this device; 409 policy_changed; 403 signature_kind_required for
    a weaker key)."""
    signature = None if body is None else body.model_dump(exclude_none=True)
    return await runtime.approvals.undo(
        approval_id,
        device=device.id,
        signature=signature,
        verify=runtime.autopilot.keys.verify_undo,
    )
