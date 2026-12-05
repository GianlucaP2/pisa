"""The signing policy's row (contract 2.8, `domain.signing`): read inside the transaction that spends a
signature's nonce, raised at once, lowered after 24 hours unless cancelled, and told to every device.

- `current(conn, now, lock=...)`: the policy in force (a lowering whose 24 hours passed counts as applied),
  read `FOR SHARE` by a verification so a change waits for it, `FOR UPDATE` by a change.
- `catch_up`: writes a due lowering to the row and tells every device (on `GET /v1/signing/policy`, before
  every signature's check, and on the worker's minute).
- `change` and `cancel`: after the signature checked out (`PhoneKeys.guard`), against the version it was
  signed under: a policy that changed in between refuses it (`policy_changed`).
- Every change and every key's arrival or end is a notice to every device that names the device id and its
  name (`tell`). A server with no presence-or-better key gets a one-time offer to raise its minimum when its
  first one arrives (`offer_raise`); it is never raised silently.
"""

import uuid
from datetime import datetime
from typing import Any, Literal, LiteralString

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from pisa.domain import signing
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.infra import locks
from pisa.logging import get_logger
from pisa.services import notifications

_log = get_logger("pisa.signing_policy")
Lock = Literal["share", "update"] | None

# what every device is told (`tell`), in the user's language; `{who}` is the device's name and its id
NOTICES: dict[str, dict[str, str]] = {
    "raised": {
        "en-US": "Signing policy raised from {who}: {change}.",
        "it-IT": "Regole di firma alzate da {who}: {change}.",
    },
    "lowering": {
        "en-US": "{who} asked to lower the signing policy ({change}). It applies in 24 hours, at {at}, "
        "unless you cancel it from a device with a key at the current minimum.",
        "it-IT": "{who} ha chiesto di abbassare le regole di firma ({change}). Si applica tra 24 ore, alle "
        "{at}, se non la annulli da un dispositivo con una chiave al minimo attuale.",
    },
    "lowered": {
        "en-US": "The signing policy was lowered, as {who} asked 24 hours ago: {change}.",
        "it-IT": "Le regole di firma sono state abbassate, come ha chiesto {who} 24 ore fa: {change}.",
    },
    "cancelled": {
        "en-US": "{who} cancelled the pending lowering of the signing policy: nothing changed.",
        "it-IT": "{who} ha annullato l'abbassamento in attesa delle regole di firma: non cambia niente.",
    },
    "key_added": {
        "en-US": "A {kind} signing key was added for {who}.",
        "it-IT": "È stata aggiunta una chiave di firma {kind} per {who}.",
    },
    "migrated_replaced": {
        "en-US": "{who} replaced its Face ID key from before 0.1.10 with a {kind} key that Apple attested. "
        "The signing policy did not change.",
        "it-IT": "{who} ha sostituito la sua chiave Face ID precedente alla 0.1.10 con una chiave "
        "{kind_phrase}, attestata da Apple. Le regole di firma non sono cambiate.",
    },
    "device_revoked": {
        "en-US": "{who} was revoked: its keys sign nothing and its session ends.",
        "it-IT": "{who} è stato revocato: le sue chiavi non firmano più niente e la sua sessione finisce.",
    },
    "idle_expired": {
        "en-US": "{who} was not seen for {days} days: it was signed out. Pair it again to use it.",
        "it-IT": "{who} non si vedeva da {days} giorni: è stato disconnesso. Abbinalo di nuovo per usarlo.",
    },
    "host_reset": {
        "en-US": "The signing keys were reset on the server (pisa phone-keys reset): every key was removed, "
        "every device but {who} was signed out, and the signing policy is back to device keys everywhere. "
        "Open pisa to register this phone's key again, then raise the policy.",
        "it-IT": "Le chiavi di firma sono state azzerate sul server (pisa phone-keys reset): tutte le chiavi "
        "sono state rimosse, tutti i dispositivi tranne {who} sono stati disconnessi e le regole di firma "
        "tornano alle chiavi di dispositivo ovunque. Apri pisa per registrare di nuovo la chiave di questo "
        "telefono, poi alza le regole.",
    },
    "offer_raise": {
        "en-US": "This phone now holds a key that needs you present. Signing still accepts any device's key: "
        "to require this phone for sends, money and key changes, raise the minimum in Settings → Devices → "
        "Signing.",
        "it-IT": "Questo telefono ora ha una chiave che richiede la tua presenza. La firma accetta ancora la "
        "chiave di qualsiasi dispositivo: per chiedere questo telefono per invii, soldi e chiavi, alza il "
        "minimo in Impostazioni → Dispositivi → Firma.",
    },
}
# the kinds as the notices name them
KIND_WORDS: dict[str, dict[str, str]] = {
    "en-US": {"device": "device", "presence": "presence", "biometric": "biometric"},
    "it-IT": {"device": "dispositivo", "presence": "presenza", "biometric": "biometrica"},
}
# a key's kind as a phrase after "una chiave" (Italian reads better than the bare word)
KIND_PHRASES: dict[str, dict[str, str]] = {
    "en-US": {"device": "device", "presence": "presence", "biometric": "biometric"},
    "it-IT": {
        "device": "del dispositivo",
        "presence": "che richiede la tua presenza",
        "biometric": "che richiede il Face ID",
    },
}
UNKNOWN_DEVICE = {"en-US": "a device that is gone", "it-IT": "un dispositivo che non c'è più"}


def _row_policy(row: Any) -> signing.Policy:
    minimum, floors, version, pid, change, by, at, effective_at, offered = row
    pending = None
    if pid is not None:
        pairs: signing.Change = tuple(sorted((str(n), signing.as_kind(k)) for n, k in dict(change).items()))
        pending = signing.Pending(str(pid), pairs, None if by is None else str(by), at, effective_at)
    floors_: dict[str, signing.Kind] = {
        c: signing.as_kind(dict(floors).get(c, minimum)) for c in signing.FLOORED
    }
    return signing.Policy(signing.as_kind(minimum), floors_, int(version), pending, offered is None)


_COLUMNS = (
    "SELECT minimum, floors, version, pending_id, pending_change, pending_by, pending_at, "
    "pending_effective_at, raise_offered_at FROM signing_policy WHERE id = 1"
)
_SELECT: dict[Lock, LiteralString] = {
    None: _COLUMNS,
    "share": _COLUMNS + " FOR SHARE",
    "update": _COLUMNS + " FOR UPDATE",
}


async def stored(conn: AsyncConnection, lock: Lock = None) -> signing.Policy:
    """The row as stored (a due lowering not yet written). The migration made it; a database without it is
    refused as broken rather than read as no policy."""
    row = await (await conn.execute(_SELECT[lock])).fetchone()
    if row is None:
        raise PisaError("internal", "The signing policy is missing: run pisa migrate.", "Run pisa migrate")
    return _row_policy(row)


async def current(conn: AsyncConnection, now: datetime, lock: Lock = None) -> signing.Policy:
    return signing.effective(await stored(conn, lock), now)


async def strongest_enrolled(conn: AsyncConnection) -> signing.Kind:
    """The highest kind a key that may sign holds: a stored key of a device not revoked (whose vouchers are
    not revoked either), or `device` (every paired client's own key)."""
    rows = await (
        await conn.execute(
            "SELECT DISTINCT k.kind FROM phone_keys k JOIN devices d ON d.id = k.device_id "
            "WHERE d.revoked_at IS NULL AND (k.vouched_by IS NULL OR NOT EXISTS (SELECT 1 FROM devices v "
            "WHERE v.id = k.vouched_by AND v.revoked_at IS NOT NULL))"
        )
    ).fetchall()
    return signing.strongest(r[0] for r in rows)


async def strong_holders(conn: AsyncConnection) -> set[uuid.UUID]:
    """The devices, not revoked, that hold a presence-or-better key that may sign (no voucher up its chain
    revoked)."""
    rows = await (
        await conn.execute(
            "SELECT DISTINCT k.device_id FROM phone_keys k JOIN devices d ON d.id = k.device_id "  # noqa: S608
            "WHERE d.revoked_at IS NULL AND k.kind IN ('presence', 'biometric') AND NOT EXISTS ("
            + _REVOKED_VOUCHER
            + ")"
        )
    ).fetchall()
    return {r[0] for r in rows}


# a key whose voucher up the chain is revoked signs nothing (`PhoneKeys._spend`'s rule)
_REVOKED_VOUCHER: LiteralString = (
    "WITH RECURSIVE up(device) AS (SELECT k.vouched_by WHERE k.vouched_by IS NOT NULL UNION SELECT "
    "p.vouched_by FROM phone_keys p JOIN up ON p.device_id = up.device WHERE p.vouched_by IS NOT NULL) "
    "SELECT 1 FROM up JOIN devices v ON v.id = up.device WHERE v.revoked_at IS NOT NULL"
)


async def strong_left_without(conn: AsyncConnection, device_id: uuid.UUID) -> bool:
    """Whether a presence-or-better key that may sign is left once this device ends: on another device, and
    not among the keys its end deletes (those it vouched for, down the chain:
    `devices.forget_vouched_keys`)."""
    row = await (
        await conn.execute(
            "WITH RECURSIVE down(device) AS (SELECT %s::uuid UNION SELECT k.device_id FROM phone_keys k "  # noqa: S608
            "JOIN down ON k.vouched_by = down.device) "
            "SELECT EXISTS (SELECT 1 FROM phone_keys k JOIN devices d ON d.id = k.device_id "
            "WHERE d.revoked_at IS NULL AND k.kind IN ('presence', 'biometric') AND k.device_id <> %s "
            "AND (k.vouched_by IS NULL OR k.vouched_by NOT IN (SELECT device FROM down)) AND NOT EXISTS ("
            + _REVOKED_VOUCHER
            + "))",
            (device_id, device_id),
        )
    ).fetchone()
    return bool(row and row[0])


async def migrated_strong_keys(
    conn: AsyncConnection, device_id: uuid.UUID
) -> list[tuple[str, signing.Kind, uuid.UUID | None]]:
    """A device's presence-or-better keys of `proof = 'migrated'` (the Face ID keys the 0.1.10 migration
    labelled `biometric` without proof) that may sign: the device not revoked, no voucher up the chain
    revoked. The rows are locked (the caller deletes them in the same transaction).
    Each as (key id, kind, the device that vouched for it)."""
    rows = await (
        await conn.execute(
            "SELECT k.key_id, k.kind, k.vouched_by FROM phone_keys k JOIN devices d ON d.id = k.device_id "  # noqa: S608
            "WHERE k.device_id = %s AND d.revoked_at IS NULL AND k.proof = 'migrated' "
            "AND k.kind IN ('presence', 'biometric') AND NOT EXISTS (" + _REVOKED_VOUCHER + ") "
            "ORDER BY k.key_id FOR UPDATE OF k",
            (device_id,),
        )
    ).fetchall()
    return [(str(r[0]), signing.as_kind(r[1]), r[2]) for r in rows]


async def device_kind(conn: AsyncConnection, device_id: uuid.UUID) -> signing.Kind:
    """The strongest kind of the keys a device holds (`device`: its own device key)."""
    rows = await (
        await conn.execute("SELECT kind FROM phone_keys WHERE device_id = %s", (device_id,))
    ).fetchall()
    return signing.strongest(r[0] for r in rows)


async def signing_kind(conn: AsyncConnection, device_id: uuid.UUID) -> signing.Kind:
    """The strongest kind a device's keys may sign with now (SG-5: what an unsigned yes from it is worth):
    its stored keys that may sign (the device not revoked, no voucher up a key's chain revoked), else
    `device` (its own device key)."""
    rows = await (
        await conn.execute(
            "SELECT k.kind FROM phone_keys k JOIN devices d ON d.id = k.device_id "  # noqa: S608
            "WHERE k.device_id = %s AND d.revoked_at IS NULL AND NOT EXISTS (" + _REVOKED_VOUCHER + ")",
            (device_id,),
        )
    ).fetchall()
    return signing.strongest(r[0] for r in rows)


async def _who(conn: AsyncConnection, device_id: uuid.UUID | str | None, lang: str) -> str:
    row = None
    if device_id is not None:
        row = await (
            await conn.execute("SELECT name FROM devices WHERE id = %s", (uuid.UUID(str(device_id)),))
        ).fetchone()
    if row is None:
        return UNKNOWN_DEVICE[lang]
    return f"{row[0]} ({device_id})"


def _lang(tag: str) -> str:
    return "en-US" if tag == "en-US" else "it-IT"


def _change_words(change: signing.Change, lang: str) -> str:
    words = KIND_WORDS[lang]
    label = {"en-US": "minimum", "it-IT": "minimo"}[lang]
    return ", ".join(f"{label if n == 'minimum' else n} → {words[k]}" for n, k in change)


async def tell(
    conn: AsyncConnection,
    owner: Owner,
    now: datetime,
    what: str,
    device_id: uuid.UUID | str | None,
    **fields: str,
) -> None:
    """A notice to every device (urgent: it pierces quiet mode), naming the device and its id."""
    await tell_as(conn, await owner.lang(conn), owner.tz, now, what, device_id, **fields)


async def tell_as(
    conn: AsyncConnection,
    tag: str,
    timezone: str,
    now: datetime,
    what: str,
    device_id: uuid.UUID | str | None,
    **fields: str,
) -> None:
    """`tell` in a language and zone given (the host's commands, which run no `Owner`)."""
    lang = _lang(tag)
    who = await _who(conn, device_id, lang)
    if "kind" in fields:
        fields["kind_phrase"] = KIND_PHRASES[lang].get(fields["kind"], fields["kind"])
        fields["kind"] = KIND_WORDS[lang].get(fields["kind"], fields["kind"])
    text = NOTICES[what][lang].format(who=who, **fields)
    await notifications.enqueue(
        conn, kind="alert", text=text, lang=lang, now=now, timezone=timezone, priority="urgent",
        respect_quiet=False, path="signing.notice",
    )  # fmt: skip
    _log.info("signing_notice", what=what)


def as_json(
    policy: signing.Policy,
    *,
    strongest: signing.Kind,
    owner: Owner,
    restore_to: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`GET /v1/signing/policy`."""
    pending = policy.pending
    return {
        "minimum": policy.minimum,
        "floors": dict(policy.floors),
        "required": {c: policy.required(c) for c in signing.CLASSES},
        "version": policy.version,
        "pending": None
        if pending is None
        else {
            "id": pending.id,
            "change": dict(pending.change),
            "requested_by": pending.requested_by,
            "requested_at": pending.requested_at.astimezone(owner.zone).isoformat(),
            "effective_at": pending.effective_at.astimezone(owner.zone).isoformat(),
        },
        "strongest_enrolled": strongest,
        "suggest_raise": policy.minimum == "device" and signing.at_least(strongest, signing.STRONG),
        "restore_to": restore_to,
    }


async def catch_up(conn: AsyncConnection, owner: Owner, now: datetime) -> signing.Policy:
    """Write a lowering whose 24 hours have passed and tell every device; the policy in force. Its own
    transaction (call it outside one)."""
    async with conn.transaction():
        policy = await stored(conn, "update")
        pending = policy.pending
        if pending is None or pending.effective_at > now:
            return policy
        applied = signing.apply(policy, pending.change)
        await _write(conn, applied, now)
        await tell(
            conn, owner, now, "lowered", pending.requested_by,
            change=_change_words(pending.change, _lang(await owner.lang(conn))),
        )  # fmt: skip
        _log.info("signing_policy_lowered", version=applied.version)
        return applied


async def _write(conn: AsyncConnection, policy: signing.Policy, now: datetime) -> None:
    pending = policy.pending
    await conn.execute(
        "UPDATE signing_policy SET minimum = %s, floors = %s, version = %s, pending_id = %s, "
        "pending_change = %s, pending_by = %s, pending_at = %s, pending_effective_at = %s, updated_at = %s "
        "WHERE id = 1",
        (
            policy.minimum,
            Jsonb(dict(policy.floors)),
            policy.version,
            None if pending is None else uuid.UUID(pending.id),
            None if pending is None else Jsonb(dict(pending.change)),
            None if pending is None or pending.requested_by is None else uuid.UUID(pending.requested_by),
            None if pending is None else pending.requested_at,
            None if pending is None else pending.effective_at,
            now,
        ),
    )


def _changed() -> PisaError:
    return PisaError(
        "policy_changed",
        "The signing policy changed after this was signed.",
        "Ask for a new challenge and sign again",
    )


async def change(
    conn: AsyncConnection,
    owner: Owner,
    now: datetime,
    wanted: signing.Change,
    *,
    signed_version: int,
    signed_kind: signing.Kind,
    device_id: uuid.UUID | None,
) -> signing.Policy:
    """Apply a raise at once, or make a lowering pending for 24 hours, after its signature checked out
    (`PhoneKeys.guard`, at `signed_version`, by a key of `signed_kind`). Its own transaction.

    Refused: a policy that changed since it was signed (`policy_changed`); a change that raises and lowers
    (400); a raise above the strongest kind a key holds (it would lock everyone out, 400); a lowering while
    another waits (409 `policy_pending`); a signer below what the change needs (403)."""
    async with conn.transaction():
        policy = signing.effective(await stored(conn, "update"), now)
        if policy.version != signed_version:
            raise _changed()
        way = signing.direction(policy, wanted)
        needs = signing.signer_needs(policy, wanted)
        if not signing.at_least(signed_kind, needs):  # the guard checked it; a second look under the lock
            raise kind_required(needs)
        lang = _lang(await owner.lang(conn))
        words = _change_words(wanted, lang)
        if way == "mixed":
            raise PisaError(
                "validation_failed",
                "This change raises one value and lowers another: send the raise and the lowering apart.",
                "Send them as two changes",
            )
        if way == "same":
            return policy
        if way == "raise":
            strongest = await strongest_enrolled(conn)
            if not signing.at_least(strongest, signing.highest_needed(wanted)):
                raise PisaError(
                    "validation_failed",
                    f"No key on this server is {signing.highest_needed(wanted)} or stronger: raising the "
                    "policy there would leave nothing able to sign.",
                    "Enrol a key of that kind first (the phone's app), then raise it",
                )
            raised = signing.apply(policy, wanted)  # a raise drops a pending lowering: the stricter wins
            await _write(conn, raised, now)
            await tell(conn, owner, now, "raised", device_id, change=words)
            if policy.pending is not None:
                await tell(conn, owner, now, "cancelled", device_id)
            await conn.execute("DELETE FROM app_settings WHERE key = %s", (RESTORE_KEY,))
            _log.info("signing_policy_raised", version=raised.version)
            return raised
        if policy.pending is not None:
            raise PisaError(
                "policy_pending",
                "A lowering of the signing policy is already waiting: one at a time.",
                "Cancel it, or wait until it applies",
            )
        pending = signing.Pending(
            str(uuid.uuid4()), wanted, None if device_id is None else str(device_id), now,
            now + signing.LOWER_DELAY,
        )  # fmt: skip
        waiting = signing.Policy(policy.minimum, policy.floors, policy.version, pending, policy.prompt_raise)
        await _write(conn, waiting, now)
        at = pending.effective_at.astimezone(owner.zone).strftime("%Y-%m-%d %H:%M")
        await tell(conn, owner, now, "lowering", device_id, change=words, at=at)
        _log.info("signing_policy_lowering", version=policy.version)
        return waiting


async def cancel(
    conn: AsyncConnection, owner: Owner, now: datetime, pending_id: str, *, device_id: uuid.UUID | None
) -> signing.Policy:
    """Cancel the pending lowering (signed at the minimum, `signing_policy_cancel`). 404 when that lowering
    is not the one waiting (applied, cancelled, or another)."""
    async with conn.transaction():
        policy = await stored(conn, "update")
        pending = policy.pending
        if pending is None or pending.id != pending_id or pending.effective_at <= now:
            raise PisaError(
                "not_found", "That lowering is not waiting any more.", "Read GET /v1/signing/policy"
            )
        kept = signing.Policy(policy.minimum, policy.floors, policy.version, None, policy.prompt_raise)
        await _write(conn, kept, now)
        await tell(conn, owner, now, "cancelled", device_id)
        _log.info("signing_policy_cancelled", version=policy.version)
        return kept


RESTORE_KEY = "signing_policy_restore"  # app_settings: the policy `pisa phone-keys reset` lowered (PK-1)


def lowered_by_reset(policy: signing.Policy) -> bool:
    """Whether going back to `device` everywhere lowers anything of this policy."""
    return any(signing.rank(k) > 0 for k in (policy.minimum, *policy.floors.values()))


async def keep_for_restore(conn: AsyncConnection, policy: signing.Policy) -> None:
    """In the reset's transaction: keep the policy it replaces, so the kept iPhone can be offered the raise
    back (`restore_offer`). A reset that lowered nothing keeps nothing (and drops an older one)."""
    if not lowered_by_reset(policy):
        await conn.execute("DELETE FROM app_settings WHERE key = %s", (RESTORE_KEY,))
        return
    await conn.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (RESTORE_KEY, Jsonb({"minimum": policy.minimum, "floors": dict(policy.floors)})),
    )


async def restore_offer(
    conn: AsyncConnection, policy: signing.Policy, strongest: signing.Kind
) -> dict[str, Any] | None:
    """The raise back to the policy a host reset lowered, prefilled, once a key that may sign holds the kind
    it needs (`strongest`); None before that, for a weaker key, and once the policy is no longer below it.
    Only an offer: the change is the phone's own signed `PUT /v1/signing/policy`."""
    row = await (
        await conn.execute("SELECT value FROM app_settings WHERE key = %s", (RESTORE_KEY,))
    ).fetchone()
    if row is None:
        return None
    kept = row[0]
    wanted: dict[str, signing.Kind] = {
        c: signing.as_kind(dict(kept["floors"]).get(c, kept["minimum"])) for c in signing.FLOORED
    }
    wanted["minimum"] = signing.as_kind(kept["minimum"])
    pairs: signing.Change = tuple(sorted(wanted.items()))
    needs = signing.highest_needed(pairs)
    if signing.direction(policy, pairs) != "raise" or not signing.at_least(strongest, needs):
        return None
    return {"minimum": wanted["minimum"], "floors": {c: wanted[c] for c in signing.FLOORED}, "needs": needs}


async def offer_raise(conn: AsyncConnection, owner: Owner, now: datetime, device_id: uuid.UUID) -> None:
    """A presence-or-better key arrived on a server whose minimum is `device`: tell them once that they can
    raise it (never raised for them)."""
    done = await conn.execute(
        "UPDATE signing_policy SET raise_offered_at = %s WHERE id = 1 AND minimum = 'device' "
        "AND raise_offered_at IS NULL",
        (now,),
    )
    if done.rowcount:
        await tell(conn, owner, now, "offer_raise", device_id)


def kind_required(required: signing.Kind) -> PisaError:
    """403 `signature_kind_required` with `required`: the key that signed is below what the policy asks."""
    words = {
        "device": "any paired device's key",
        "presence": "a key that needs you present (Face ID or the passcode in the pisa app)",
        "biometric": "a key that needs Face ID or Touch ID (the pisa app)",
    }[required]
    return PisaError(
        "signature_kind_required",
        f"The signing policy asks {words} for this; the key that signed is weaker.",
        "Sign it on a device that holds such a key, or change the policy from one",
        extra={"required": required},
    )


async def refuse_last_strong(conn: AsyncConnection, device_id: uuid.UUID, now: datetime) -> None:
    """Inside a revocation's transaction (under the pairing lock, so two revocations cannot both pass): 409
    `last_strong_key` when ending this device would leave no presence-or-better key that may sign (its own,
    and those it vouched for, go with it) while the policy asks more than a device key for anything. The
    device may still leave by itself (`DELETE /v1/devices/me`), and the host's `pisa devices revoke` always
    works."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (locks.PAIRING,))
    policy = await current(conn, now, "share")
    if all(policy.required(c) == "device" for c in signing.CLASSES):
        return
    if await strong_holders(conn) and not await strong_left_without(conn, device_id):
        _log.info("revoke_refused", why="last strong key")
        raise PisaError(
            "last_strong_key",
            "This device holds the last key that needs you present, and the signing policy asks for one: "
            "revoking it would leave nothing able to sign.",
            "Add such a key on another device first, or lower the policy, or revoke it on the server with "
            "pisa devices revoke",
        )


async def idle_spared(conn: AsyncConnection, device_id: uuid.UUID) -> bool:
    """Idle expiry never signs out the device holding the only presence-or-better key (nor one whose end
    would delete the only ones left)."""
    return bool(await strong_holders(conn)) and not await strong_left_without(conn, device_id)
