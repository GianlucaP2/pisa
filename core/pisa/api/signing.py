"""The signing policy over REST (contract 2.8, `domain.signing`, `services.signing_policy`):
- `GET /v1/signing/policy`: the minimum, the floors, what each action class asks now, the version, the
  pending lowering, the strongest kind a key holds;
- `PUT /v1/signing/policy`: a change, signed (device op `signing_policy`, target the change): a raise
  applies at once, a lowering waits 24 hours;
- `DELETE /v1/signing/policy/pending/{pendingId}`: cancel the pending lowering, signed (device op
  `signing_policy_cancel`, target its id) by a key at the minimum.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path
from pydantic import BaseModel, ConfigDict, Field

from pisa.api import schemas
from pisa.api.deps import DeviceDep, RuntimeDep, SignedDep
from pisa.api.rest import ERROR_RESPONSES
from pisa.domain import signing
from pisa.domain.errors import PisaError
from pisa.services import signing_policy

router = APIRouter(prefix="/v1/signing", tags=["signing"], responses=ERROR_RESPONSES)
Kind = Literal["device", "presence", "biometric"]
SIGNED_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": schemas.ErrorResponse, "description": "biometric_required, signature_kind_required"}
}


class Floors(BaseModel):
    model_config = ConfigDict(extra="forbid")

    send: Kind | None = Field(default=None, description="An approval that writes to someone; autonomy levels")
    money: Kind | None = None
    egress: Kind | None = Field(
        default=None,
        description="Where the user's words and data go: model servers, slots, provider keys, places "
        "provider keys, connectors, Google's client and connection",
    )
    caps_raise: Kind | None = None
    ai_tier: Kind | None = None
    saved_approval: Kind | None = None
    keys: Kind | None = None
    policy: Kind | None = None
    erase: Kind | None = None


class PolicyChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minimum: Kind | None = Field(default=None, description="The kind every signed action needs at least")
    floors: Floors | None = Field(
        default=None, description="A class's floor: it counts only above the minimum"
    )


class PendingChange(BaseModel):
    id: str
    change: dict[str, Kind] = Field(description="`minimum` or a class, and the kind it goes to")
    requested_by: str | None = Field(description="The device that asked it")
    requested_at: schemas.DateTime
    effective_at: schemas.DateTime = Field(description="When it applies, unless cancelled (24 hours on)")


class SigningPolicy(BaseModel):
    minimum: Kind
    floors: dict[str, Kind] = Field(
        description="Each class's floor as set (a floor below the minimum counts as it)"
    )
    required: dict[str, Kind] = Field(
        description="What each action class asks now: `account` (every other account-level change), `send`, "
        "`money`, `egress`, `caps_raise`, `ai_tier`, `saved_approval`, `keys`, `policy`, `erase`"
    )
    version: int = Field(description="Grows at every change; every signed text names it")
    pending: PendingChange | None = Field(description="The one lowering waiting its 24 hours, or null")
    strongest_enrolled: Kind = Field(description="The strongest kind a key on this server holds")
    suggest_raise: bool = Field(
        description="The minimum is `device` while a presence-or-better key exists: offer to raise it (never "
        "raised by the server itself)"
    )
    restore_to: dict[str, Any] | None = Field(
        default=None,
        description="After `pisa phone-keys reset --lower-policy`: the policy it lowered, prefilled as a "
        "raise (`minimum`, `floors`, and the kind it `needs`), offered once a key of that kind may sign; "
        "null otherwise. Only an offer: the phone signs the raise itself",
    )


@router.get("/policy", response_model=SigningPolicy)
async def policy(_: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """The signing policy in force: which kind of key each class of signed action needs (`device` < `presence`
    < `biometric`). A server with a Face ID key starts at `presence` (sends, money, egress, keys, the policy
    and erasure at `presence` too); a server without one at `device` everywhere."""
    now = runtime.clock()
    async with runtime.pool.connection() as conn:
        current = await signing_policy.catch_up(conn, runtime.owner, now)
        strongest = await signing_policy.strongest_enrolled(conn)
        in_force = signing.effective(current, now)
        restore_to = await signing_policy.restore_offer(conn, in_force, strongest)
    return signing_policy.as_json(in_force, strongest=strongest, owner=runtime.owner, restore_to=restore_to)


@router.put("/policy", response_model=SigningPolicy, responses=SIGNED_RESPONSES)
async def change_policy(
    body: PolicyChange, device: DeviceDep, runtime: RuntimeDep, signed: SignedDep
) -> dict[str, Any]:
    """Change the minimum or floors, signed always (device op `signing_policy`, target the change as sorted
    `name=kind` pairs joined by `,`, e.g. `minimum=device`) by a key that reaches the `policy` floor and what
    each changed value asks now. A raise applies at once (it also drops a pending lowering); it is refused
    above the strongest kind a key holds (400: nobody could sign). A lowering waits 24 hours, cancellable; one
    at a time (409 `policy_pending`). A change that raises and lowers at once: 400. Every device is told."""
    try:
        wanted = signing.parse_change(
            body.minimum, body.floors.model_dump(exclude_none=True) if body.floors else None
        )
    except ValueError:
        raise PisaError(
            "validation_failed", "Name the minimum or a floor to change.", "Send minimum or floors"
        ) from None
    verified = await runtime.autopilot.keys.guard_verified(
        "signing_policy", signing.change_text(wanted), signed.nonce, signed.signature, signed.key_id,
        always=True, device_id=signed.device_id,
    )  # fmt: skip
    if verified is None:  # `always`: never unsigned
        raise PisaError("internal", "The signing policy changed without a signature.", "")
    now = runtime.clock()
    async with runtime.pool.connection() as conn:
        changed = await signing_policy.change(
            conn, runtime.owner, now, wanted,
            signed_version=verified.version, signed_kind=verified.kind, device_id=device.id,
        )  # fmt: skip
        strongest = await signing_policy.strongest_enrolled(conn)
        restore_to = await signing_policy.restore_offer(conn, changed, strongest)
    return signing_policy.as_json(changed, strongest=strongest, owner=runtime.owner, restore_to=restore_to)


@router.delete("/policy/pending/{pendingId}", response_model=SigningPolicy, responses=SIGNED_RESPONSES)
async def cancel_pending(
    pendingId: Annotated[str, Path(max_length=80)], device: DeviceDep, runtime: RuntimeDep, signed: SignedDep
) -> dict[str, Any]:
    """Cancel the pending lowering, signed always (device op `signing_policy_cancel`, target its id) by any
    key at the current minimum. 404 when it is no longer waiting. Every device is told."""
    verified = await runtime.autopilot.keys.guard_verified(
        "signing_policy_cancel", pendingId.lower(), signed.nonce, signed.signature, signed.key_id,
        always=True, device_id=signed.device_id,
    )  # fmt: skip
    if verified is None:
        raise PisaError("internal", "The signing policy changed without a signature.", "")
    now = runtime.clock()
    async with runtime.pool.connection() as conn:
        kept = await signing_policy.cancel(conn, runtime.owner, now, pendingId.lower(), device_id=device.id)
        strongest = await signing_policy.strongest_enrolled(conn)
        restore_to = await signing_policy.restore_offer(conn, kept, strongest)
    return signing_policy.as_json(kept, strongest=strongest, owner=runtime.owner, restore_to=restore_to)
