"""The signing: the keys that sign the user's account-level actions, and the one-use challenges they sign.
A challenge names exactly what the signature allows (`subject`); the device shows `canonical` and signs it
(ECDSA P-256, SHA-256, DER, base64). A nonce works once and for 5 minutes.

**Kinds (contract 2.8, `domain.signing`).** Every key has a proven kind, `device` < `presence` <
`biometric`:
- a client's own device key (the P-256 key it registered at pairing, `devices.device_key`, key id
  `device-<its device id>`, never stored here) is `device`;
- a stored key (`/v1/phone/keys`) is `presence` or `biometric` only with a proof: an App Attest attestation of
  the PISA app over the key and its declared kind (`attest`), or a vouch (`add_key`) signed by a key of at
  least that kind, naming the kind, the device and the key (`vouch:<key id>`); with no proof it is `device`.

**The policy (`services.signing_policy`).** Every signed action has a class (`signing.class_of`), and the
policy asks a kind for each class. The check runs when the signature is verified, on the policy read in the
transaction that spends the nonce: a key below the class's kind is refused (403 `signature_kind_required`
with `required`), and so is a signature over a challenge issued under another policy version (409
`policy_changed`). Every signed text carries `policy=<version>` and `floor=<the kind it asks>`. Some actions
ask more than their class: revoking a device (a key at least as strong as the device's strongest key), adding
a key (at least the new key's kind), changing the policy (at least what each changed value asks now).

**Who signs for whom.** A key signs for the device that holds it (the device sending the request) only:
another device's key id is refused, stored keys included (SG-2). The exception is `add_key`: a key of another
device vouches for a new key (a device's own device key never vouches for its own device). A device that holds
a presence-or-better key signs with that key: its device key signs nothing. A key vouched for by a device key
never vouches itself. Revoking a device deletes the keys it vouched for, down the chain, and a key whose
voucher
is revoked signs nothing. A watch (the requesting device's platform, whatever the key) never approves, sets an
autonomy level, turns on a skill, vouches for or gets a key, and signs no device op (it only rejects).

**The first keys.** While no presence-or-better key exists, a key is registered without a vouch, only by an
iPhone paired with a code made on the host; it is `presence` or `biometric` only with App Attest. Once one
exists, every new key needs a vouch, with one exception: a device that holds a Face ID key from before 0.1.10
(`proof = 'migrated'`, a label that was never proven) registers one key with App Attest and no vouch, once,
in place of it (`_migrated_swap`). Until the store holds any key (a fresh install), an account-level action
whose class asks only `device` needs no signature at all; one that asks more is refused unsigned.

App Store review mode's devices (`devices.review`) register no key, first or later, and vouch for none (403
`biometric_required`): nothing they do outlives `pisa pair --review --revoke`.
"""

import base64
import binascii
import hashlib
import secrets
import unicodedata
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.domain import app_attest, approval_sign, signing
from pisa.domain import autonomy as autonomy_rules
from pisa.domain import pairing as pairing_rules
from pisa.domain.errors import PisaError
from pisa.domain.locale import Tag
from pisa.domain.owner import Owner
from pisa.logging import get_logger
from pisa.services import pairing as pairing_service
from pisa.services import signing_policy

Action = Literal["autonomy", "add_key", "skill", "approval", "undo", "device", "attest"]
DeviceOp = Literal[
    "revoke_device",
    "provider_key",
    "google_connect",
    "google_disconnect",
    "place_key",
    "google_credentials",
    "messages_retention",
    "erase",
    "connector",
    "connector_credential",
    "connector_consent",
    "model_server",
    "pairing_offer",
    "pairing_confirm",
    "paid_ack",  # Collegamenti: the user's OK of a paid maps or web provider and its monthly cap
    "conversation",  # a device's conversation deleted, target its thread `conversation:<deviceId>`
    "alias_confirm",  # an address confirmed as the user's own (its mail becomes their words), target it
    "google_ai_tier",  # the Google AI tier set to `free_eea_own_use` or `paid` (contract 2.6)
    "voice_budget_guard",  # the half-budget guard of natural voice changed, target `on` or `off` (2.7)
    "ai_caps_raise",  # a daily or monthly AI cap raised, target `<daily>:<monthly>` in euros, two decimals
    "google_saved_approval",  # Google's approval of a background read saved 90 days, `<product>:<prompt id>`
    "ai_slot",  # a feature slot's model set (contract 2.6), target `<slot id>:<SHA-256 hex of the body>`
    "signing_policy",  # the signing policy changed (2.8), target the change (`minimum=device`)
    "signing_policy_cancel",  # the pending lowering cancelled (2.8), target its id
    "perception_on",  # reading their mail a second time turned on (2.9), target `on`
    "perception_backfill",  # the one read of the past days (2.12), target `days:<n>`
    "perception_off",  # turned off (2.9), target `off`
    "perception_answer",  # an answer to a question (2.9), target `<id>:<reply>[:<choice>]` or `<id>:undo`
    "perception_key_promotion",  # pisa may apply a step on its own from a key (2.10), target `on` or `off`
    "data_export",  # all of one family of their data downloaded (2.15), target the family
]
# a `device` signature travels in headers (the routes keep their bodies; DELETE has none)
NONCE_HEADER, SIGNATURE_HEADER, KEY_ID_HEADER = "x-pisa-nonce", "x-pisa-signature", "x-pisa-key-id"
CHALLENGE_TTL = timedelta(minutes=5)
# contract 2.10, the message of 409 `phone_key_taken` (a key id another key holds already, on this server)
PHONE_KEY_TAKEN: dict[Tag, str] = {
    "en-US": "This key id is already in use on this server: make a new key on the iPhone and register it.",
    "it-IT": "Questo identificativo di chiave è già in uso su questo server: crea una nuova chiave "
    "sull'iPhone e registrala.",
}
DEVICE: signing.Kind = "device"
ATTEST_PER_HOUR = 10  # attest challenges per device per hour (App Attest's rate limit on our side)
_log = get_logger("pisa.phone_keys")


def _invalid(message: str) -> PisaError:
    return PisaError("validation_failed", message, "Check the request")


def _refused() -> PisaError:
    return PisaError(
        "biometric_required",
        "This needs a signature over the challenge, by a key of this device that the signing policy accepts "
        "(GET /v1/signing/policy).",
        "Sign the challenge with this device's key",
    )


def _key_device(key_id: str) -> uuid.UUID | None:
    """The device a `device-<uuid>` key id names; None for any other key id."""
    if not key_id.startswith(pairing_rules.DEVICE_KEY_PREFIX):
        return None
    try:
        return uuid.UUID(key_id.removeprefix(pairing_rules.DEVICE_KEY_PREFIX))
    except ValueError:
        return None


@dataclass(frozen=True)
class _Key:
    """A key that may sign: its X9.63 point, its kind, its device and that device's platform; for a device's
    own key (`own`, `device-<id>`), whether that device holds a presence-or-better key (`strong`)."""

    public: bytes
    kind: str
    device: uuid.UUID | None = None
    platform: str | None = None
    strong: bool = False
    own: bool = False


@dataclass(frozen=True)
class Verified:
    """A signature that checked out: the signing key's kind and the policy version it was signed under."""

    kind: signing.Kind
    version: int


# what a watch may never sign, whatever the key (a watch only rejects)
# a skill too: a skill can enable acts, so it is no reject; and every device op
WATCH_REFUSED: frozenset[str] = frozenset(
    {"approval", "undo", "autonomy", "add_key", "skill", "device", "attest"}
)


def _refusal(key: _Key, action: Action, requester: uuid.UUID | None, platform: str | None) -> str | None:
    """Why this key may not sign this action for the device sending the request (`requester`, on
    `platform`), or None (the rules in the module's docstring). The policy's kinds are checked apart."""
    if platform == "watchos" and action in WATCH_REFUSED:
        return "a watch only rejects"
    if key.own and key.strong:
        return "this device signs with its presence-or-better key"
    if action == "add_key":
        if key.platform == "watchos":
            return "a watch vouches for no key"
        if key.kind == DEVICE and not key.own:  # a key a device key vouched for never vouches
            return "a vouched device key vouches for no key"
        if key.kind == DEVICE and key.device == requester:
            return "a device key adds no key for its own device"
        return None
    if requester is None or key.device != requester:  # SG-2: every key, stored ones too
        return "a key signs for its own device only"
    if action in ("approval", "undo") and key.platform == "watchos":
        return "a watch only rejects an approval"
    return None


def _decode(value: str, what: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise _invalid(f"{what} must be base64.") from None


def public_key(raw: bytes) -> ec.EllipticCurvePublicKey:
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError:
        raise _invalid("public_key must be a P-256 key in X9.63 form.") from None


def canonical(
    action: Action, subject: dict[str, str], nonce: str, expires_at: str, version: int, floor: str
) -> str:
    """The text a key signs: what the action allows, then the policy's version and the kind it asks, then the
    nonce and the time (an `attest` challenge is App Attest's client data instead)."""
    policy = "\n".join(signing.canonical_lines(version, floor))  # type: ignore[arg-type]
    if action == "autonomy":
        head = autonomy_rules.canonical_head(subject["type"], subject["level"])
    elif action == "skill":
        head = (
            f"pisa-skill\nid={subject['skill_id']}\nname={subject['name']}\nreads={subject['reads']}\n"
            f"digest={subject['digest'][:16]}"
        )
    elif action == "device":
        head = f"pisa-device\nop={subject['op']}\ntarget={subject['target']}"
    elif action == "attest":
        return app_attest.client_data(
            subject["key_id"], key_hash(subject["public_key"]), subject["kind"], nonce, expires_at
        )
    else:  # the new key's fingerprint, kind and device are in what the voucher signs (the key itself)
        head = (
            f"pisa-add-key\nkey_id={subject['key_id']}\nfingerprint={fingerprint(subject['public_key'])}\n"
            f"kind={subject['kind']}\ndevice={subject['device']}"
        )
    return f"{head}\n{policy}\nnonce={nonce}\nexpires_at={expires_at}"


def digest(text: str) -> str:
    """The SHA-256 hex of a text (UTF-8): an approval's summary, a provider key, a Google code."""
    return hashlib.sha256(text.encode()).hexdigest()


def device_subject(op: DeviceOp, target: str) -> dict[str, str]:
    """One line (control characters out, as the values) and a device id in lowercase, the
    same whichever casing the phone sent."""
    clean = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in target)
    return {"op": op, "target": clean.lower() if op == "revoke_device" else clean}


def fingerprint(public_key_b64: str) -> str:
    """The first 16 hex digits of the key's SHA-256 (what the phone shows beside "add this key")."""
    return key_hash(public_key_b64)[:16]


def key_hash(public_key_b64: str) -> str:
    """The SHA-256 hex of the key's X9.63 point."""
    return hashlib.sha256(_decode(public_key_b64, "public_key")).hexdigest()


@dataclass(frozen=True)
class ChallengeRequest:
    """What the device asks to sign (`POST /v1/phone/challenge`), as parsed: the action and the fields it
    needs (`skill`: skill_id; `approval`: approval_id and interrupt_id; `device`: op and target; `autonomy`:
    type and level; `add_key`: key_id, public_key, kind and the new key's device (by default the asking
    one); `attest`: key_id, public_key and kind, presence or biometric)."""

    action: Action
    approval_id: str | None = None
    interrupt_id: str | None = None
    op: DeviceOp | None = None
    target: str | None = None
    skill_id: str | None = None
    type: str | None = None
    level: str | None = None
    key_id: str | None = None
    public_key: str | None = None
    kind: signing.Kind | None = None
    device_id: uuid.UUID | None = None


def _missing(message: str, action: str = "Check the request") -> PisaError:
    return PisaError("validation_failed", message, action)


def attest_config(settings: Any) -> app_attest.AttestConfig | None:
    """App Attest's App ID from the APNs team and topic (the app's bundle id); None when either is unset."""
    team, topic = getattr(settings, "apns_team_id", None), getattr(settings, "apns_topic", None)
    if not team or not topic:
        return None
    return app_attest.AttestConfig(
        f"{team}.{topic}", development=getattr(settings, "app_attest_env", "production") == "development"
    )


class PhoneKeys:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        owner: Owner,
        clock: Callable[[], datetime],
        attest: app_attest.AttestConfig | None = None,
    ) -> None:
        """`attest`: the App ID and environment attestations are checked against; None (no
        PISA_APNS_TEAM_ID and PISA_APNS_TOPIC): no key can be attested, so every key is `device`."""
        self._pool = pool
        self._owner = owner
        self._clock = clock
        self._attest = attest

    # --- challenges -------------------------------------------------------------------------------------

    async def challenge_for(
        self,
        request: ChallengeRequest,
        device_id: uuid.UUID,
        *,
        skill: Callable[[str], Awaitable[dict[str, Any]]],
        approval_subject: Callable[[str, str, uuid.UUID], Awaitable[dict[str, str]]],
        undo_subject: Callable[[str, str, uuid.UUID], Awaitable[dict[str, str]]],
    ) -> dict[str, Any]:
        """The challenge for what the device asks to sign: an autonomy level, a new key, App Attest's client
        data for a key, a skill turned on (`skill`: its challenge), an owner action, an approval
        (`approval_subject`: contract 2.8's `pisa-approval/3`, bound to `device_id`, CONTRACT-2 §6.2), or the
        undo of one (`undo_subject`: contract 2.10's `pisa-undo/1`, bound to `device_id`). 400
        `validation_failed` when the action's fields are missing."""
        if request.action == "skill":
            if request.skill_id is None:
                raise _missing("A skill challenge needs skill_id.")
            return await skill(request.skill_id)
        if request.action == "approval":  # a requires_biometric approval (contract 2's interrupt)
            if request.approval_id is None:
                raise _missing("An approval challenge needs approval_id.")
            if request.interrupt_id is None:
                raise _missing("An approval challenge needs interrupt_id.")
            subject = await approval_subject(request.approval_id, request.interrupt_id, device_id)
            return await self.challenge_approval(subject, device_id)
        if request.action == "undo":  # contract 2.10: the signed undo of an approval (`pisa-undo/1`)
            if request.approval_id is None:
                raise _missing("An undo challenge needs approval_id.")
            interrupt = request.interrupt_id
            if interrupt is None or interrupt != approval_sign.undo_interrupt_id_for(
                request.approval_id.lower()
            ):
                raise _missing("An undo challenge needs interrupt_id: undo-<approval_id>.")
            subject = await undo_subject(request.approval_id, interrupt, device_id)
            return await self.challenge_undo(subject, device_id)
        if request.action == "device":  # an owner action
            if request.op is None or request.target is None:
                raise _missing("A device challenge needs op and target.")
            return await self.challenge("device", device_subject(request.op, request.target), device_id)
        if request.action == "autonomy":
            if request.type is None or request.level is None:
                raise _missing("An autonomy challenge needs type and level.")
            return await self.challenge("autonomy", {"type": request.type, "level": request.level}, device_id)
        if request.key_id is None or request.public_key is None:
            raise _missing(f"An {request.action} challenge needs key_id and public_key.", "Check it")
        if request.action == "attest":
            if request.kind not in app_attest.ATTESTABLE:
                raise _missing("An attest challenge needs kind: presence or biometric.")
            await self._attest_budget(device_id)
            subject = {"key_id": request.key_id, "public_key": request.public_key, "kind": request.kind}
            return await self.challenge("attest", subject, device_id)
        subject = {
            "key_id": request.key_id,
            "public_key": request.public_key,
            "kind": request.kind or DEVICE,
            "device": str(request.device_id or device_id).lower(),
        }
        return await self.challenge("add_key", subject, device_id)

    async def _attest_budget(self, device_id: uuid.UUID) -> None:
        since = self._clock() - timedelta(hours=1)
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT count(*) FROM phone_challenges WHERE action = 'attest' AND device_id = %s "
                    "AND created_at > %s",
                    (device_id, since),
                )
            ).fetchone()
        if row is not None and row[0] >= ATTEST_PER_HOUR:
            _log.info("attest_refused", why="rate")
            raise PisaError(
                "rate_limited",
                f"{ATTEST_PER_HOUR} key attestations were asked from this device in the last hour.",
                "Wait an hour and try again",
            )

    async def challenge(
        self, action: Action, subject: dict[str, str], device_id: uuid.UUID | None = None
    ) -> dict[str, Any]:
        """A challenge over `subject` under the policy in force: its text names the version and the kind the
        action asks now."""
        _check_subject(action, subject)
        now = self._clock()
        nonce = secrets.token_urlsafe(24)
        expires = now + CHALLENGE_TTL
        expires_text = expires.astimezone(self._owner.zone).isoformat()
        async with self._pool.connection() as conn, conn.transaction():
            policy = await signing_policy.current(conn, now)
            floor = await self._needs(conn, policy, action, subject)
            text = canonical(action, subject, nonce, expires_text, policy.version, floor)
            await _store(conn, now, nonce, action, text, subject, expires, policy.version, floor, device_id)
        return {
            "nonce": nonce, "canonical": text, "expires_at": expires_text, "action": action,
            "policy": policy.version, "floor": floor,
        }  # fmt: skip

    async def challenge_approval(
        self, subject: dict[str, str], device_id: uuid.UUID | None = None
    ) -> dict[str, Any]:
        """Contract 2.8's approval challenge (CONTRACT-2 §6.1 step 4): the `pisa-approval/3` text over
        `subject` (`ApprovalsService.challenge_subject`: server, device, approval, interrupt, kind, digest,
        recipients count, and its class, `send` or `money`), the policy's version and the kind it asks, a
        fresh
        nonce and its 5 minutes, written in UTC. The phone rebuilds the same text itself and signs it only
        when
        it is byte-identical."""
        now = self._clock()
        nonce = secrets.token_urlsafe(24)
        expires = now + CHALLENGE_TTL
        expires_text = expires.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        stored = subject | {"expires_at": expires_text}
        async with self._pool.connection() as conn, conn.transaction():
            policy = await signing_policy.current(conn, now)
            floor = await self._needs(conn, policy, "approval", subject)
            text = _approval_text(stored, nonce, policy.version, floor)
            await _store(
                conn, now, nonce, "approval", text, stored, expires, policy.version, floor, device_id
            )
        return {
            "nonce": nonce, "canonical": text, "expires_at": expires_text, "action": "approval",
            "policy": policy.version, "floor": floor,
        }  # fmt: skip

    async def challenge_undo(self, subject: dict[str, str], device_id: uuid.UUID) -> dict[str, Any]:
        """Contract 2.10's undo challenge: the `pisa-undo/1` text over `subject`
        (`ApprovalsService.undo_subject`: server, device, the undo's interrupt and the approval's digest, its
        class and the policy it was decided under), the policy's version and the kind it asks (the class's,
        and at least the decided policy), a fresh nonce and its 5 minutes, written in UTC, as for an
        approval."""
        now = self._clock()
        nonce = secrets.token_urlsafe(24)
        expires = now + CHALLENGE_TTL
        expires_text = expires.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        stored = subject | {"expires_at": expires_text}
        async with self._pool.connection() as conn, conn.transaction():
            policy = await signing_policy.current(conn, now)
            floor = await self._needs(conn, policy, "undo", subject)
            text = _undo_text(stored, nonce, policy.version, floor)
            await _store(conn, now, nonce, "undo", text, stored, expires, policy.version, floor, device_id)
        return {
            "nonce": nonce, "canonical": text, "expires_at": expires_text, "action": "undo",
            "policy": policy.version, "floor": floor,
        }  # fmt: skip

    async def _needs(
        self, conn: AsyncConnection, policy: signing.Policy, action: Action, subject: dict[str, str]
    ) -> signing.Kind:
        """The kind this action asks under `policy`: its class's, and more for revoking a device (its
        strongest key), adding a key (the new key's kind) and changing the policy (each changed value)."""
        if action == "attest":
            return DEVICE  # no key signs an attestation: App Attest proves it
        money = subject.get("class") == "money"
        try:
            cls = signing.class_of(action, subject.get("op"), subject.get("target"), money=money)
        except KeyError:
            raise PisaError(
                "internal", "This signed action has no class in the signing policy.", ""
            ) from None
        needs = [policy.required(cls)]
        if action == "device" and subject["op"] in signing.OP_FLOORS:
            needs.append(signing.OP_FLOORS[subject["op"]])
        if action == "add_key":
            needs.append(subject["kind"])
        elif action == "device" and subject["op"] == "revoke_device":
            target = _uuid(subject["target"])
            if target is not None:
                needs.append(await signing_policy.device_kind(conn, target))
        elif action == "undo":  # an approval decided under a stricter policy is taken back at that kind
            needs.append(subject.get("decided", DEVICE))
        elif action == "device" and subject["op"] == "signing_policy":
            try:
                needs.append(signing.signer_needs(policy, signing.parse_change_text(subject["target"])))
            except ValueError:
                raise _invalid("The signing policy change is not one the policy knows.") from None
        return signing.strongest(needs)

    # --- verification -----------------------------------------------------------------------------------

    async def verify_approval(
        self, expected: dict[str, str], nonce: str, signature: str, key_id: str
    ) -> signing.Kind:
        """RAIL (CONTRACT-2 §6.4 checks 5 and 6): a contract 2.8 approval challenge with this nonce, unused,
        in
        time, issued to this device for this approval, interrupt, kind, digest, count and class (`expected`,
        from the row as it is now), and the signature over the canonical text the server rebuilds, by a key
        of the device in `expected` that the policy accepts for the approval's class, under the version the
        challenge names. The nonce is spent at the first try, either way. 403 `biometric_required`, 403
        `signature_kind_required` or 409 `policy_changed` otherwise. Returns the signing key's kind."""
        requester = _uuid(expected.get("device"))
        spent = await self._spend(nonce, key_id, requester, "approval", expected)
        if spent.row is None or spent.key is None:
            _log.info("phone_signature_refused", why="no challenge or key")
            raise _refused()
        key = spent.key
        if why := _refusal(key, "approval", requester, spent.platform):
            _log.info("phone_signature_refused", why=why)
            raise _refused()
        found_action, text, subject, expires_at, version, floor = spent.row
        if (
            found_action != "approval"
            or "interrupt_id" not in subject
            or any(subject.get(k) != v for k, v in expected.items())
            or expires_at < self._clock()
        ):
            _log.info("phone_signature_refused", why="another challenge, device or content, or late")
            raise _refused()
        try:
            rebuilt = _approval_text(subject, nonce, int(version), str(floor))
        except (KeyError, ValueError, TypeError):
            raise _refused() from None
        try:
            if rebuilt != text:
                raise InvalidSignature
            public_key(key.public).verify(
                _decode(signature, "signature"), rebuilt.encode(), ec.ECDSA(hashes.SHA256())
            )
        except (InvalidSignature, PisaError):
            _log.info("phone_signature_refused", why="signature")
            raise _refused() from None
        return _policy_check(spent, key, "approval").kind

    async def verify_undo(
        self, expected: dict[str, str], nonce: str, signature: str, key_id: str
    ) -> signing.Kind:
        """RAIL (contract 2.10, as `verify_approval`): an `undo` challenge with this nonce, unused, in time,
        issued to this device for this approval's undo, digest, class and decided policy (`expected`, from the
        row as it is now), and the signature over the `pisa-undo/1` text the server rebuilds, by a key of the
        device in `expected` that the policy in force accepts under the version the challenge names. The
        nonce is spent at the first try, either way. 403 `biometric_required`, 403 `signature_kind_required`
        or 409 `policy_changed` otherwise. Returns the signing key's kind."""
        requester = _uuid(expected.get("device"))
        spent = await self._spend(nonce, key_id, requester, "undo", expected)
        if spent.row is None or spent.key is None:
            _log.info("phone_signature_refused", why="no challenge or key", action="undo")
            raise _refused()
        key = spent.key
        if why := _refusal(key, "undo", requester, spent.platform):
            _log.info("phone_signature_refused", why=why, action="undo")
            raise _refused()
        found_action, text, subject, expires_at, version, floor = spent.row
        if (
            found_action != "undo"
            or any(subject.get(k) != v for k, v in expected.items())
            or expires_at < self._clock()
        ):
            _log.info("phone_signature_refused", why="another challenge, device or content, or late")
            raise _refused()
        try:
            rebuilt = _undo_text(subject, nonce, int(version), str(floor))
        except (KeyError, ValueError, TypeError):
            raise _refused() from None
        try:
            if rebuilt != text:
                raise InvalidSignature
            public_key(key.public).verify(
                _decode(signature, "signature"), rebuilt.encode(), ec.ECDSA(hashes.SHA256())
            )
        except (InvalidSignature, PisaError):
            _log.info("phone_signature_refused", why="signature", action="undo")
            raise _refused() from None
        return _policy_check(spent, key, "undo").kind

    async def guard(
        self,
        op: DeviceOp,
        target: str,
        nonce: str | None,
        signature: str | None,
        key_id: str | None,
        *,
        always: bool = False,
        device_id: uuid.UUID | None = None,
    ) -> str | None:
        """RAIL: an owner action needs a signature over a `device` challenge naming it, by a key of the device
        sending the request (`device_id`) that the policy accepts for the op's class. A store with no key at
        all (a fresh install) lets an unsigned op through only when its class asks `device` and it is not
        `always` (their deletion by family, the voice guard, the Google tier). A watch signs no device op, and
        is refused one even unsigned. Returns the signing key's kind, or None when no signature was needed."""
        verified = await self.guard_verified(
            op, target, nonce, signature, key_id, always=always, device_id=device_id
        )
        return None if verified is None else verified.kind

    async def guard_verified(
        self,
        op: DeviceOp,
        target: str,
        nonce: str | None,
        signature: str | None,
        key_id: str | None,
        *,
        always: bool = False,
        device_id: uuid.UUID | None = None,
    ) -> Verified | None:
        """`guard`, returning the kind and the policy version the signature was checked under."""
        if device_id is not None and await self._platform(device_id) == "watchos":
            _log.info("phone_signature_refused", why="a watch only rejects", op=op)
            raise _refused()
        if not always and not (nonce and signature and key_id) and await self._unsigned_ok(op, target):
            return None  # a fresh install: no key yet, and the policy asks nothing more than a device
        if not (nonce and signature and key_id):
            _log.info("phone_signature_refused", why="unsigned owner action", op=op)
            raise _refused()
        return await self.verify_signed(
            "device", device_subject(op, target), nonce, signature, key_id, device_id=device_id
        )

    async def _unsigned_ok(self, op: DeviceOp, target: str) -> bool:
        async with self._pool.connection() as conn:
            if await (await conn.execute("SELECT 1 FROM phone_keys LIMIT 1")).fetchone() is not None:
                return False
            policy = await signing_policy.current(conn, self._clock())
            subject = device_subject(op, target)
            return await self._needs(conn, policy, "device", subject) == DEVICE

    async def verify(
        self,
        action: Action,
        subject: dict[str, str],
        nonce: str,
        signature: str,
        key_id: str,
        device_id: uuid.UUID | None = None,
    ) -> str:
        """`verify_signed`, returning the signing key's kind."""
        return (await self.verify_signed(action, subject, nonce, signature, key_id, device_id=device_id)).kind

    async def verify_signed(
        self,
        action: Action,
        subject: dict[str, str],
        nonce: str,
        signature: str,
        key_id: str,
        *,
        device_id: uuid.UUID | None = None,
    ) -> Verified:
        """RAIL: the signature of a key that may sign this action over its own challenge, unused and in time,
        and that the policy accepts (read in the transaction that spends the nonce); the nonce is spent
        either way. `device_id`: the device sending the request (whose keys may sign; for `add_key`, the
        device
        the new key is for, whose own device key may not vouch). 403 `biometric_required`, 403
        `signature_kind_required` (with `required`) or 409 `policy_changed` otherwise."""
        now = self._clock()
        spent = await self._spend(nonce, key_id, device_id, action, subject)
        if spent.row is None or spent.key is None:
            _log.info("phone_signature_refused", why="no challenge or key")
            raise _refused()
        key = spent.key
        if why := _refusal(key, action, device_id, spent.platform):
            _log.info("phone_signature_refused", why=why, action=action)
            raise _refused()
        found_action, text, found_subject, expires_at, _, _ = spent.row
        if found_action != action or found_subject != subject or expires_at < now:
            _log.info("phone_signature_refused", why="another challenge or late")
            raise _refused()
        try:
            public_key(key.public).verify(
                _decode(signature, "signature"), text.encode(), ec.ECDSA(hashes.SHA256())
            )
        except (InvalidSignature, PisaError):
            _log.info("phone_signature_refused", why="signature")
            raise _refused() from None
        return _policy_check(spent, key, action)

    async def _spend(
        self, nonce: str, key_id: str, requester: uuid.UUID | None, action: Action, subject: dict[str, str]
    ) -> "_Spent":
        """In one transaction: spend the nonce (its challenge, or None), read the policy in force `FOR SHARE`
        (a change waits for this check) and the kind the action asks under it, find the key (None for an
        unknown one) and the platform of the device sending the request (`requester`). A key of a revoked
        device, or one vouched for by a device since revoked, is refused by name. `device-<id>` is the device
        key of the requester, or for an `add_key` of any paired device; any other key id is the store's."""
        now = self._clock()
        owner = _key_device(key_id)
        mine = owner is not None and (owner == requester or action == "add_key")
        async with self._pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "UPDATE phone_challenges SET used_at = %s WHERE nonce = %s AND used_at IS NULL "
                    "RETURNING action, canonical, subject, expires_at, policy_version, floor",
                    (now, nonce),
                )
            ).fetchone()
            policy = await signing_policy.current(conn, now, "share")
            needs = await self._needs(conn, policy, action, subject)
            asking = None
            if requester is not None:
                asking = await (
                    await conn.execute("SELECT platform FROM devices WHERE id = %s", (requester,))
                ).fetchone()
            key: _Key | None
            if mine:
                found = await (
                    await conn.execute(  # the key the device proves at every session (pairing)
                        "SELECT d.device_key, d.revoked_at IS NOT NULL, d.platform, EXISTS (SELECT 1 "
                        "FROM phone_keys k WHERE k.device_id = d.id AND k.kind IN ('presence', 'biometric')) "
                        "FROM devices d WHERE d.id = %s",
                        (owner,),
                    )
                ).fetchone()
                revoked = found is not None and bool(found[1])
                key = (
                    None
                    if found is None or found[0] is None or revoked
                    else _Key(_point(bytes(found[0])), DEVICE, owner, found[2], bool(found[3]), own=True)
                )
            elif owner is not None:  # another device's device key, or its signer row: never the requester's
                _log.info("phone_signature_refused", why="another device's key id")
                key, revoked = None, False
            else:
                stored = await (
                    await conn.execute(  # a key of a revoked device, or vouched by one, signs nothing
                        # any voucher up the chain (the devices whose keys vouched for the keys of
                        # the device that vouched for this one, and so on; UNION ends a cycle)
                        "SELECT k.public_key, k.kind, k.device_id, d.platform FROM phone_keys k "
                        "JOIN devices d ON d.id = k.device_id WHERE k.key_id = %s AND d.revoked_at IS NULL "
                        "AND NOT EXISTS (WITH RECURSIVE up(device) AS (SELECT k.vouched_by "
                        "WHERE k.vouched_by IS NOT NULL UNION SELECT p.vouched_by FROM phone_keys p "
                        "JOIN up ON p.device_id = up.device WHERE p.vouched_by IS NOT NULL) "
                        "SELECT 1 FROM up JOIN devices v ON v.id = up.device WHERE v.revoked_at IS NOT NULL)",
                        (key_id,),
                    )
                ).fetchone()
                key = None if stored is None else _Key(bytes(stored[0]), stored[1], stored[2], stored[3])
                revoked = (
                    key is None
                    and await (
                        await conn.execute("SELECT 1 FROM phone_keys WHERE key_id = %s", (key_id,))
                    ).fetchone()
                    is not None
                )
        if revoked and mine:
            _log.info("phone_signature_refused", why="device key of a revoked device")
            raise PisaError(
                "biometric_required",
                "This key belongs to a revoked device: it signs nothing.",
                "Pair the device again with `pisa pair <name>` on the server",
            )
        if revoked:  # the iPhone was paired again (its old key's device is revoked), or its voucher was
            _log.info("phone_signature_refused", why="key of a revoked device, or vouched by one")
            raise PisaError(
                "biometric_required",
                "This key belongs to a revoked device, or was vouched for by one.",
                "Reset the keys on the server: pisa phone-keys reset --keep <the iPhone's device id> "
                "(see pisa devices list), then try again",
            )
        return _Spent(row, key, asking[0] if asking else None, policy, needs)

    async def _platform(self, device_id: uuid.UUID) -> str | None:
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute("SELECT platform FROM devices WHERE id = %s", (device_id,))
            ).fetchone()
        return row[0] if row else None

    async def any_key(self) -> bool:
        async with self._pool.connection() as conn:
            return await (await conn.execute("SELECT 1 FROM phone_keys LIMIT 1")).fetchone() is not None

    # --- registration -----------------------------------------------------------------------------------

    async def register(
        self,
        key_id: str,
        public_key_b64: str,
        label: str | None,
        *,
        device_id: uuid.UUID,
        platform: str,
        nonce: str | None = None,
        signature: str | None = None,
        signer_key_id: str | None = None,
        kind: signing.Kind | None = None,
        attestation: str | None = None,
        attest_key_id: str | None = None,
        attest_nonce: str | None = None,
        lang: Tag = "en-US",
    ) -> dict[str, Any]:
        """A key belongs to the paired device that registers it, with the kind it proves (`kind`, by default
        `device`):
        - App Attest (`attestation`, `attest_key_id`, `attest_nonce`: an `attest` challenge this device asked
          for this key and kind) proves `presence` or `biometric`;
        - a vouch (`nonce`, `signature`, `signer_key_id`: an `add_key` challenge naming the key, its kind and
          this device) proves a kind no higher than the voucher's, and the policy asks at least the new kind
          and the `keys` floor of the voucher;
        - no proof: `device` only.
        While no presence-or-better key exists, a key needs no vouch, but only a host-paired iPhone registers
        one, and the check and the insert are one locked step (two at once can't both be first); once one
        exists, every new key needs a vouch, except that a device holding a migrated presence-or-better key
        (the Face ID keys 0.1.10 labelled without proof) registers one attested key in place of it, once: no
        higher a kind than the migrated key's, none lower than the policy asks for any class, the device's
        migrated keys deleted in the same step, every device told, the policy untouched
        (`_migrated_swap`). A watch neither vouches nor gets a key. A key id `device-...`
        names a device's own key, never a stored one."""
        wanted: signing.Kind = kind or DEVICE
        if wanted not in signing.KINDS:
            raise _invalid("kind must be device, presence or biometric.")
        if key_id.startswith(pairing_rules.DEVICE_KEY_PREFIX):
            raise _invalid("A key_id starting with device- names a device's own key: choose another.")
        if platform == "watchos":  # a watch only rejects; it needs no key
            _log.info("phone_key_refused", why="a watch")
            raise _refused()
        raw = _decode(public_key_b64, "public_key")
        public_key(raw)
        async with self._pool.connection() as conn:  # before a proof spends its nonce
            held = await (
                await conn.execute("SELECT device_id, proof FROM phone_keys WHERE key_id = %s", (key_id,))
            ).fetchone()
        if held is not None and not (held[0] == device_id and held[1] == "migrated"):
            # (a device's own migrated key may be replaced by a key under its id: `_migrated_swap`)
            _log.info("phone_key_refused", why="key id taken")
            raise PisaError("phone_key_taken", PHONE_KEY_TAKEN[lang])
        async with self._pool.connection() as conn:  # App Store review mode's devices: no key, no vouch
            review = await pairing_service.is_review_device(conn, device_id)
            if not review and signer_key_id:
                review = await pairing_service.is_review_device(conn, await self._key_owner(signer_key_id))
        if review:
            _log.info("phone_key_refused", why="a review device")
            raise pairing_service.review_device_refused("registers no phone key and vouches for none")
        attested = None
        if attestation or attest_key_id or attest_nonce:
            attested = await self._attested(
                key_id, public_key_b64, wanted, device_id, attestation, attest_key_id, attest_nonce
            )
        voucher = proof = None
        if nonce and signature and signer_key_id:
            subject = {
                "key_id": key_id,
                "public_key": public_key_b64,
                "kind": wanted,
                "device": str(device_id).lower(),
            }
            vouched = await self.verify_signed(
                "add_key", subject, nonce, signature, signer_key_id, device_id=device_id
            )
            if not signing.at_least(vouched.kind, wanted):  # `_needs` asked it; a second look
                raise signing_policy.kind_required(wanted)
            voucher, proof = await self._key_owner(signer_key_id), f"vouch:{signer_key_id}"
        if attested is not None:
            proof = "attest"
        elif proof is None:
            if wanted != DEVICE:
                _log.info("phone_key_refused", why="kind without proof")
                raise PisaError(
                    "validation_failed",
                    f"A {wanted} key needs a proof: App Attest from the pisa app, or a vouch by a key at "
                    "least as strong. With neither, register it as a device key.",
                    "Attest the key in the pisa app, or have a stronger key vouch for it",
                )
            proof = "none"
        now = self._clock()
        async with self._pool.connection() as conn, conn.transaction():
            strong = await _first_key_rule(conn, platform, device_id)
            replaced: list[str] = []
            replaced_voucher: uuid.UUID | None = None
            if strong is not None and voucher is None:
                swap = await _migrated_swap(conn, device_id, wanted, attested is not None, now)
                if swap is None:
                    _log.info("phone_key_refused", why="no vouch")
                    raise _refused()
                replaced, replaced_voucher = swap
                # the old keys go first (the new key may reuse an old key's id), and all of those read: if
                # fewer go, the step is rolled back and the old refusal stands
                gone = await conn.execute("DELETE FROM phone_keys WHERE key_id = ANY(%s)", (replaced,))
                if gone.rowcount != len(replaced):
                    _log.info("phone_key_refused", why="migrated keys changed")
                    raise _refused()
            made = await conn.execute(
                "INSERT INTO phone_keys (key_id, public_key, label, device_id, created_at, kind, vouched_by, "
                "proof, attested_at, attest_key_id, attest_receipt) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s) ON CONFLICT DO NOTHING",
                (
                    key_id, raw, label, device_id, now, wanted, voucher or replaced_voucher, proof,
                    now if attested else None,
                    attested.key_identifier if attested else None,
                    attested.receipt if attested else None,
                ),
            )  # fmt: skip
            if not made.rowcount:
                taken = await (
                    await conn.execute("SELECT 1 FROM phone_keys WHERE key_id = %s", (key_id,))
                ).fetchone()
                if taken is not None:  # another request took the id between the check and the insert
                    raise PisaError("phone_key_taken", PHONE_KEY_TAKEN[lang])
                raise _invalid("That attested key is registered already.")
            if replaced:  # every device is told
                await signing_policy.tell(conn, self._owner, now, "migrated_replaced", device_id, kind=wanted)
            else:
                await signing_policy.tell(conn, self._owner, now, "key_added", device_id, kind=wanted)
                if signing.at_least(wanted, signing.STRONG):
                    await signing_policy.offer_raise(conn, self._owner, now, device_id)
        _log.info(
            "phone_key_registered",
            first=strong is None,
            kind=wanted,
            proof=proof.partition(":")[0],
            replaced=len(replaced),
        )
        return {
            "key_id": key_id,
            "label": label,
            "kind": wanted,
            "proof": "vouch" if proof.startswith("vouch:") else proof,
            "created_at": now.astimezone(self._owner.zone).isoformat(),
        }

    async def existing(
        self, key_id: str, public_key_b64: str, device_id: uuid.UUID, kind: signing.Kind | None
    ) -> dict[str, Any] | None:
        """The stored key when a registration repeats it exactly (the same key id, public key, device and
        kind, which its proof earned the first time): the body it was registered with, so a retried request
        reads as the first one did. None for anything else (a new key, or a key id another holds)."""
        try:
            raw = _decode(public_key_b64, "public_key")
        except PisaError:
            return None
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT public_key, device_id, kind, label, proof, created_at FROM phone_keys "
                    "WHERE key_id = %s",
                    (key_id,),
                )
            ).fetchone()
        if row is None or bytes(row[0]) != raw or row[1] != device_id or row[2] != (kind or DEVICE):
            return None
        proof = "vouch" if row[4].startswith("vouch:") else row[4]
        if proof not in ("attest", "vouch", "none"):  # a migrated key was never registered by this request
            return None
        return {
            "key_id": key_id,
            "label": row[3],
            "kind": row[2],
            "proof": proof,
            "created_at": row[5].astimezone(self._owner.zone).isoformat(),
        }

    async def listed(self) -> list[dict[str, Any]]:
        """Every key of this server, oldest first: which key, whose device, its kind, when and the device's
        platform (contract 2.10). No public key."""
        async with self._pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT k.key_id, k.device_id, k.kind, k.created_at, d.platform FROM phone_keys k "
                    "JOIN devices d ON d.id = k.device_id ORDER BY k.created_at, k.key_id"
                )
            ).fetchall()
        return [
            {
                "key_id": r[0],
                "device_id": r[1],
                "kind": r[2],
                "created_at": r[3].astimezone(self._owner.zone).isoformat(),
                "platform": r[4],
            }
            for r in rows
        ]

    async def _attested(
        self,
        key_id: str,
        public_key_b64: str,
        kind: signing.Kind,
        device_id: uuid.UUID,
        attestation: str | None,
        attest_key_id: str | None,
        attest_nonce: str | None,
    ) -> app_attest.Attested:
        """App Attest's proof of this key and its declared kind: the `attest` challenge this device asked for
        them (spent here), and the attestation over its text. 400 `validation_failed` otherwise (the reason
        is logged as a code word)."""
        if not (attestation and attest_key_id and attest_nonce):
            raise _invalid("An attested key needs attestation, attest_key_id and attest_nonce.")
        if self._attest is None:
            raise PisaError(
                "validation_failed",
                "This server checks no App Attest attestation: PISA_APNS_TEAM_ID and PISA_APNS_TOPIC, which "
                "name the app, are not set.",
                "Set them on the server, or register the key as a device key",
            )
        now = self._clock()
        subject = {"key_id": key_id, "public_key": public_key_b64, "kind": kind}
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "UPDATE phone_challenges SET used_at = %s WHERE nonce = %s AND used_at IS NULL "
                    "RETURNING action, canonical, subject, expires_at, device_id",
                    (now, attest_nonce),
                )
            ).fetchone()
        if row is None or row[0] != "attest" or row[2] != subject or row[3] < now or row[4] != device_id:
            _log.info("attest_refused", why="challenge")
            raise _invalid(
                "The attestation's challenge is unknown, spent, late, or for another key or device."
            )
        client_data_hash = hashlib.sha256(row[1].encode()).digest()
        try:
            return app_attest.verify(
                _decode(attestation, "attestation"),
                _decode(attest_key_id, "attest_key_id"),
                client_data_hash,
                self._attest,
                now,
            )
        except app_attest.AttestError as err:
            _log.info("attest_refused", why=str(err))
            raise _invalid("The App Attest attestation does not hold for this key.") from None

    async def _key_owner(self, key_id: str) -> uuid.UUID | None:
        """The device a key belongs to: a `device-<id>` key's device, or a stored key's."""
        if (owner := _key_device(key_id)) is not None:
            return owner
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute("SELECT device_id FROM phone_keys WHERE key_id = %s", (key_id,))
            ).fetchone()
        return row[0] if row else None


@dataclass(frozen=True)
class _Spent:
    """What the nonce's transaction read: the challenge (None: unknown or spent), the key, the requesting
    device's platform, the policy in force and the kind the action asks under it."""

    row: Any
    key: _Key | None
    platform: str | None
    policy: signing.Policy
    needs: signing.Kind


def _policy_check(spent: _Spent, key: _Key, action: Action) -> Verified:
    """After the signature holds: the challenge's policy version is the one in force (409
    `policy_changed`), and the key's kind reaches what the action asks (403 `signature_kind_required`)."""
    version = spent.row[4]
    if version is None or int(version) != spent.policy.version:
        _log.info("phone_signature_refused", why="policy changed", action=action)
        raise PisaError(
            "policy_changed",
            "The signing policy changed after this challenge was issued.",
            "Ask for a new challenge and sign again",
        )
    if not signing.at_least(key.kind, spent.needs):
        _log.info("phone_signature_refused", why="kind below the policy", action=action, needs=spent.needs)
        raise signing_policy.kind_required(spent.needs)
    return Verified(signing.KINDS[signing.rank(key.kind)], spent.policy.version)


async def _store(
    conn: AsyncConnection,
    now: datetime,
    nonce: str,
    action: Action,
    text: str,
    subject: dict[str, str],
    expires: datetime,
    version: int,
    floor: str,
    device_id: uuid.UUID | None,
) -> None:
    await conn.execute("DELETE FROM phone_challenges WHERE expires_at < %s", (now - timedelta(days=1),))
    await conn.execute(
        "INSERT INTO phone_challenges (nonce, action, canonical, subject, created_at, expires_at, "
        "policy_version, floor, device_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (nonce, action, text, Jsonb(subject), now, expires, version, floor, device_id),
    )


def _check_subject(action: Action, subject: dict[str, str]) -> None:
    """A new key's fields, before anything is stored: a P-256 key, a kind the policy knows."""
    if action in ("add_key", "attest"):
        public_key(_decode(subject["public_key"], "public_key"))
        if subject.get("kind") not in signing.KINDS:
            raise _invalid("kind must be device, presence or biometric.")
        if action == "add_key" and _uuid(subject.get("device")) is None:
            raise _invalid("device_id must be a device id.")


def _uuid(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _point(der: bytes) -> bytes:
    """A device key (SubjectPublicKeyInfo DER, as pairing stores it) as the X9.63 point `public_key` reads; an
    empty point (refused by `public_key`) for a stored key that is not P-256."""
    try:
        return pairing_rules.x963(der)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return b""


def _approval_text(subject: dict[str, str], nonce: str, version: int, floor: str) -> str:
    """`pisa-approval/3` (CONTRACT-2 §6.2) from a stored contract 2.8 approval challenge."""
    return approval_sign.canonical(
        server=subject["server"],
        device=subject["device"],
        approval_id=subject["approval_id"],
        interrupt_id=subject["interrupt_id"],
        decision="approve",
        kind=subject["kind"],
        digest_hex=subject["digest"],
        recipients_count=int(subject["recipients_count"]),
        policy=version,
        floor=floor,
        nonce=nonce,
        expires_at=subject["expires_at"],
    )


def _undo_text(subject: dict[str, str], nonce: str, version: int, floor: str) -> str:
    """`pisa-undo/1` (contract 2.10) from a stored undo challenge."""
    return approval_sign.canonical_undo(
        server=subject["server"],
        device=subject["device"],
        interrupt_id=subject["interrupt_id"],
        digest_hex=subject["digest"],
        policy=version,
        floor=floor,
        nonce=nonce,
        expires_at=subject["expires_at"],
    )


async def _migrated_swap(
    conn: Any, device_id: uuid.UUID, wanted: signing.Kind, attested: bool, now: datetime
) -> tuple[list[str], uuid.UUID | None] | None:
    """The one exception to "every new key needs a vouch once a presence-or-better key exists": a device
    replaces its own migrated Face ID keys (`proof = 'migrated'`, the label 0.1.10 gave without proof) with
    one key that App Attest proved, once. Called in the locked step (`_first_key_rule` holds the lock).
    Returns the key ids to delete and the voucher the new key inherits, or None when the rule does not apply:
    - the new key is attested and presence or better (never a device key);
    - the device holds a migrated key of presence or better that may sign (not revoked, no revoked voucher up
      its chain), and they all share one voucher;
    - the new kind is no higher than the strongest of them, and no lower than the highest kind the policy in
      force asks for any class (read in this transaction), so the phone can sign all the policy asks.
    After the swap the device holds no migrated key: the rule cannot run twice. No policy value changes."""
    if not attested or not signing.at_least(wanted, signing.STRONG):
        return None
    held = await signing_policy.migrated_strong_keys(conn, device_id)
    if not held or len({voucher for _, _, voucher in held}) != 1:
        return None
    if signing.rank(wanted) > max(signing.rank(kind) for _, kind, _ in held):
        return None
    policy = await signing_policy.current(conn, now, "share")
    if not signing.at_least(wanted, signing.strongest(policy.required(c) for c in signing.CLASSES)):
        return None
    return [key_id for key_id, _, _ in held], held[0][2]


async def _first_key_rule(conn: Any, platform: str, device_id: uuid.UUID) -> object:
    """One locked step decides the keys registered without a vouch (`/v1/phone/keys`): while no
    presence-or-better key exists, only an iPhone paired with a code made on the host registers one (the
    platform is the device's own claim, a host code is the user's). Returns a row when such a key exists
    already (then every new key needs a vouch)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('pisa.phone_keys'))")
    strong = await (
        await conn.execute(
            "SELECT 1 FROM phone_keys k JOIN devices d ON d.id = k.device_id WHERE d.revoked_at IS NULL "
            "AND k.kind IN ('presence', 'biometric') LIMIT 1"
        )
    ).fetchone()
    if strong is None and platform != "ios":
        raise PisaError(
            "validation_failed", "Only the phone registers Pisa's first key.", "Use Pisa on your iPhone"
        )
    if strong is None:
        via = await (
            await conn.execute("SELECT paired_via FROM devices WHERE id = %s", (device_id,))
        ).fetchone()
        if via is None or via[0] != "host":
            _log.info("phone_key_refused", why="first key from a device paired from the app")
            raise PisaError(
                "validation_failed",
                "pisa's first phone key comes only from an iPhone paired with a code made on the server.",
                "Pair the iPhone with `pisa pair` on the server, then open pisa",
            )
    return strong
