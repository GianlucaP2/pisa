"""Contract 2's signed approvals: the digest, the canonical text and the server's checks on a resume
(CONTRACT-2 §6). Pure rules, no I/O. Ported from the conformance kit's reference
(`pisa_conformance/reference/approvals.py`); the kit's approval vectors run against this module.

- **The digest** (`pisa-approval-digest/2`): `sha256_hex("pisa-approval-digest/2\\n" + kind + "\\n" +
  sha256_hex(JCS(payload)) + "\\n" + recipients)`. JCS is RFC 8785, so the phone can recompute it from what it
  shows (`GET /v1/approvals/{id}` returns `payload` and `recipients` exactly as hashed). `recipients`: every
  address the action writes to or notifies, lowercased and trimmed, once each, sorted, joined by `,`.
- **The canonical text** (`pisa-approval/3`, contract 2.8): the exact bytes the phone's key signs. No line
  holds outside text: every value is a server id, an enum, a count, a time or a hex digest. Outside text
  reaches
  the signature only through the digest. `policy` is the signing policy's version the challenge was issued
  under and `floor` the kind of key it asks (`domain.signing`): a signature over an older version is refused
  (`policy_changed`).
- **The checks on a resume**, in order, the first failure wins: decided, expired, a reject (never signed), the
  digest recomputed now from the stored row, a tap or voice yes on an approval that needs a signed yes, then
  the
  challenge (unknown, spent, late, another device's), the signature over the canonical text the server
  rebuilds from its own row, and the policy version the challenge names. The nonce is spent at the first try
  of a signature, success or not.
- **The interrupt** (`$defs/ApprovalInterrupt`): its `message` is templated from the kind and a count, never
  outside text.
"""

import hashlib
import json
import math
from collections.abc import Callable
from typing import Any, Literal

from pisa.domain import approvals

CANONICAL_HEADER = "pisa-approval/3"
DIGEST_HEADER = "pisa-approval-digest/2"
KINDS = approvals.KINDS
CANONICAL_KEYS = (
    "server",
    "device",
    "approval_id",
    "interrupt_id",
    "decision",
    "kind",
    "digest",
    "recipients_count",
    "policy",
    "floor",
    "nonce",
    "expires_at",
)
# the canonical text of a signed undo (`pisa-undo/1`, contract 2.10): what the phone's key signs to take an
# approval back. Like `pisa-approval/3`, no line holds outside text; there is no `decision` (an undo is one
# thing) and no recipients count (the digest covers the recipients)
UNDO_HEADER = "pisa-undo/1"
UNDO_KEYS = ("server", "device", "interrupt_id", "digest", "policy", "floor", "nonce", "expires_at")
FLOORS = ("device", "presence", "biometric")
INTERRUPT_REASON = "pisa.approval"
# what a resume can be refused with (CONTRACT-2 §6.1 step 6)
Refusal = Literal[
    "approval_decided", "approval_expired", "approval_changed", "biometric_required", "policy_changed"
]
# the pure checks' verdict: done ("ok"), refused, or the challenge and the signature are next
Precheck = Literal["ok", "signature"] | Refusal


# --- RFC 8785 (JCS) -------------------------------------------------------------------------------------
def jcs(value: Any) -> str:
    """RFC 8785 JSON Canonicalization Scheme for the JSON values approvals carry.

    Numbers follow ECMAScript Number::toString (RFC 8785 §3.2.2.3): integers are written as the IEEE 754
    double they become, floats from their shortest round-trip digits (Python's repr gives the same digits as
    ECMAScript)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value) if abs(value) < 2**53 else _es_number(float(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JCS forbids NaN and Infinity")
        return _es_number(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list | tuple):
        return "[" + ",".join(jcs(v) for v in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: str(kv[0]).encode("utf-16-be"))
        return "{" + ",".join(json.dumps(str(k), ensure_ascii=False) + ":" + jcs(v) for k, v in items) + "}"
    raise TypeError(type(value))


def _es_number(value: float) -> str:
    """ECMAScript Number::toString for a finite double (ECMA-262 §6.1.6.1.20), digits from Python's repr."""
    if value == 0:
        return "0"  # also -0
    if value < 0:
        return "-" + _es_number(-value)
    mant, _, exp = repr(value).partition("e")
    whole, _, frac = mant.partition(".")
    digits = (whole + frac).lstrip("0")
    # value = 0.<whole><frac> * 10^(len(whole) + exp), less the leading zeros the lstrip removed
    n = len(whole) + int(exp or 0) - (len(whole + frac) - len(digits))
    digits = digits.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + "0" * (-n) + digits
    e = n - 1
    return digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + ("+" if e > 0 else "-") + str(abs(e))


# --- the digest -----------------------------------------------------------------------------------------
def sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def normalise_recipients(recipients: list[str]) -> list[str]:
    return sorted({r.strip().lower() for r in recipients if r.strip()})


def digest(kind: str, payload: dict[str, Any], recipients: list[str]) -> str:
    if kind not in KINDS:
        raise ValueError(kind)
    pre = "\n".join(
        [DIGEST_HEADER, kind, sha256_hex(jcs(payload)), ",".join(normalise_recipients(recipients))]
    )
    return sha256_hex(pre)


# --- the canonical text ---------------------------------------------------------------------------------
def _line(key: str, value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError(f"{key} must be single-line")
    if "=" in value and key not in ("expires_at", "nonce"):
        raise ValueError(f"{key} must be '='-free")
    return f"{key}={value}"


def canonical(
    *,
    server: str,
    device: str,
    approval_id: str,
    interrupt_id: str,
    decision: str,
    kind: str,
    digest_hex: str,
    recipients_count: int,
    policy: int,
    floor: str,
    nonce: str,
    expires_at: str,
) -> str:
    """The exact bytes the phone's key signs: fixed key order, `\\n` separators, no trailing newline."""
    if decision != "approve":
        raise ValueError("only an approve is signed; a reject never needs a signature")
    if kind not in KINDS or len(digest_hex) != 64 or any(c not in "0123456789abcdef" for c in digest_hex):
        raise ValueError("bad kind or digest")
    if floor not in FLOORS or int(policy) < 1:
        raise ValueError("bad policy or floor")
    values = (server, device, approval_id, interrupt_id, decision, kind, digest_hex)
    values += (str(int(recipients_count)), str(int(policy)), floor, nonce, expires_at)
    return "\n".join([CANONICAL_HEADER, *(_line(k, v) for k, v in zip(CANONICAL_KEYS, values, strict=True))])


def canonical_undo(
    *,
    server: str,
    device: str,
    interrupt_id: str,
    digest_hex: str,
    policy: int,
    floor: str,
    nonce: str,
    expires_at: str,
) -> str:
    """`pisa-undo/1` (contract 2.10): the exact bytes the phone's key signs to undo an approval. Fixed key
    order (`UNDO_KEYS`), `\\n` separators, no trailing newline. `interrupt_id` is `undo-<approval_id>`
    (`undo_interrupt_id_for`), `digest_hex` the approval's `pisa-approval-digest/2`, `policy` the signing
    policy's version and `floor` the kind of key it asks, as in `pisa-approval/3`."""
    if not interrupt_id.startswith(UNDO_INTERRUPT_PREFIX) or len(interrupt_id) == len(UNDO_INTERRUPT_PREFIX):
        raise ValueError("an undo's interrupt is undo-<approval_id>")
    if len(digest_hex) != 64 or any(c not in "0123456789abcdef" for c in digest_hex):
        raise ValueError("bad digest")
    if floor not in FLOORS or int(policy) < 1:
        raise ValueError("bad policy or floor")
    values = (server, device, interrupt_id, digest_hex, str(int(policy)), floor, nonce, expires_at)
    return "\n".join([UNDO_HEADER, *(_line(k, v) for k, v in zip(UNDO_KEYS, values, strict=True))])


def parse_canonical(text: str) -> dict[str, str]:
    """What the phone does before it signs: refuse anything that is not exactly this shape."""
    lines = text.split("\n")
    if lines[0] != CANONICAL_HEADER:
        raise ValueError("challenge_mismatch: header")
    keys, out = [], {}
    for line in lines[1:]:
        key, sep, value = line.partition("=")
        if not sep:
            raise ValueError("challenge_mismatch: line")
        keys.append(key)
        out[key] = value
    if tuple(keys) != CANONICAL_KEYS:
        raise ValueError("challenge_mismatch: keys")
    return out


# --- the interrupt --------------------------------------------------------------------------------------
def interrupt_id_for(approval_id: str) -> str:
    return f"int-{approval_id}"


UNDO_INTERRUPT_PREFIX = "undo-"


def undo_interrupt_id_for(approval_id: str) -> str:
    """The interrupt a signed undo names (contract 2.10): `undo-<approval_id>`."""
    return f"{UNDO_INTERRUPT_PREFIX}{approval_id}"


def approval_of_interrupt(interrupt_id: str) -> str | None:
    return interrupt_id.removeprefix("int-") if interrupt_id.startswith("int-") else None


_VERBS = {
    "en-US": {
        "email_send": "Send an email",
        "calendar_create": "Add an event",
        "calendar_move": "Move an event",
        "calendar_cancel": "Cancel an event",
        "calendar_create_batch": "Add events",
    },
    "it-IT": {
        "email_send": "Mandare un'email",
        "calendar_create": "Aggiungere un evento",
        "calendar_move": "Spostare un evento",
        "calendar_cancel": "Annullare un evento",
        "calendar_create_batch": "Aggiungere degli eventi",
    },
}
_NOTIFIES = {"en-US": " · notifies {n}", "it-IT": " · avvisa {n}"}


def interrupt_message(kind: str, recipients_count: int, lang: str) -> str:
    """The interrupt's line, from the kind and a count only (never outside text)."""
    lang = lang if lang in _VERBS else "en-US"
    notifies = _NOTIFIES[lang].format(n=recipients_count) if recipients_count else ""
    return _VERBS[lang][kind] + notifies


def response_schema(digest_hex: str) -> dict[str, Any]:
    """The resume payload's schema, with the digest as a `const`."""
    return {
        "type": "object",
        "required": ["decision", "auth", "digest"],
        "properties": {
            "decision": {"enum": ["approve", "reject"]},
            "auth": {"enum": ["tap", "voice", "biometric"]},
            "digest": {"const": digest_hex},
            "nonce": {"type": "string"},
            "signature": {"type": "string"},
            "keyId": {"type": "string"},
        },
    }


def interrupt_for(
    *,
    interrupt_id: str,
    approval_id: str,
    kind: str,
    requires_biometric: bool,
    digest_hex: str,
    recipients_count: int,
    undo_minutes: int | None,
    expires_at: str,
    server: str,
    tool_call_id: str | None = None,
    lang: str = "en-US",
) -> dict[str, Any]:
    """An AG-UI Interrupt (`$defs/ApprovalInterrupt`)."""
    out: dict[str, Any] = {
        "id": interrupt_id,
        "reason": INTERRUPT_REASON,
        "message": interrupt_message(kind, recipients_count, lang),
        "expiresAt": expires_at,
        "responseSchema": response_schema(digest_hex),
        "metadata": {
            "pisa": {
                "approvalId": approval_id,
                "kind": kind,
                "risk": "R2",
                "requiresBiometric": requires_biometric,
                "digest": digest_hex,
                "recipientsCount": recipients_count,
                "undoMinutes": undo_minutes,
                "detailsRef": f"approval:{approval_id}",
                "server": server,
            }
        },
    }
    if tool_call_id:
        out["toolCallId"] = tool_call_id
    return out


# --- the server's checks on a resume ------------------------------------------------------------------
def precheck(
    *,
    decided: bool,
    expired: bool,
    current_digest: str,
    requires_biometric: bool,
    payload: dict[str, Any],
    signable: bool = False,
) -> Precheck:
    """Checks 1 to 4 (CONTRACT-2 §6.4), from the row as it is now: `ok` (a reject, or a yes that needs no
    a signature), a refusal, or `signature` (the challenge and the signature are checked next). `signable`:
    the signing policy asks more than `device` for this approval (PK-2), so a card that needs no signature of
    its own still takes the one the phone sends."""
    if decided:
        return "approval_decided"
    if expired:
        return "approval_expired"
    if payload.get("decision") == "reject":
        return "ok"
    if payload.get("digest") != current_digest:
        return "approval_changed"
    sent = payload.get("auth") == "biometric" and bool(payload.get("signature"))
    if (
        not requires_biometric
        and not (signable and sent)
        and payload.get("auth") in ("tap", "voice", "biometric")
    ):
        return "ok"
    if payload.get("auth") != "biometric" or not payload.get("signature"):
        return "biometric_required"
    return "signature"


class ApprovalVerifier:
    """The checks over in-memory state: the kit's verifier vectors run against it. The server runs the same
    `precheck`, then the challenge and the signature against its database (`PhoneKeys.verify_approval`)."""

    def __init__(
        self,
        verify_signature: Callable[[str | None, bytes, str], bool],
        now_iso: Callable[[], str],
        policy: int = 1,
    ) -> None:
        self.verify_signature = verify_signature  # (key id, canonical bytes, signature base64) -> bool
        self.now_iso = now_iso
        self.policy = policy  # the signing policy's version in force
        self.used_nonces: set[str] = set()
        self.decided: set[str] = set()

    def check(
        self,
        *,
        row: dict[str, Any],
        challenge: dict[str, Any],
        resume_payload: dict[str, Any],
        interrupt_id: str,
        server: str,
        device: str,
    ) -> str:
        """'ok' or the refusal's code. `row`: the approval as stored now (never the app's word)."""
        current = digest(row["kind"], row["payload"], row["recipients"])
        verdict = precheck(
            decided=row["approval_id"] in self.decided,
            expired=row["expires_at"] <= self.now_iso(),
            current_digest=current,
            requires_biometric=bool(row["requires_biometric"]),
            payload=resume_payload,
        )
        if verdict == "ok":
            self.decided.add(row["approval_id"])
        if verdict != "signature":
            return verdict
        nonce = str(resume_payload.get("nonce") or "")
        if (
            nonce != challenge["nonce"]
            or nonce in self.used_nonces
            or challenge["expires_at"] <= self.now_iso()
        ):
            return "biometric_required"
        if challenge["device"] != device:
            return "biometric_required"
        text = canonical(
            server=server,
            device=device,
            approval_id=row["approval_id"],
            interrupt_id=interrupt_id,
            decision="approve",
            kind=row["kind"],
            digest_hex=current,
            recipients_count=len(normalise_recipients(row["recipients"])),
            policy=int(challenge["policy"]),
            floor=str(challenge["floor"]),
            nonce=nonce,
            expires_at=challenge["expires_at"],
        )
        self.used_nonces.add(nonce)  # spent even when the signature fails: one try per challenge
        if not self.verify_signature(
            resume_payload.get("keyId"), text.encode("utf-8"), resume_payload["signature"]
        ):
            return "biometric_required"
        if int(challenge["policy"]) != self.policy:  # issued under another policy: never spent after a change
            return "policy_changed"
        self.decided.add(row["approval_id"])
        return "ok"
