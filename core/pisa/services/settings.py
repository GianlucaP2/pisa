"""The user's settings, stored as one JSON value in app_settings['settings']."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from pisa.db.settings import get_setting
from pisa.domain import google_tier
from pisa.domain import retention as retention_rules
from pisa.domain import settings as rules
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.infra import hard_limit
from pisa.infra.hard_limit import HardLimits
from pisa.logging import get_logger
from pisa.perception.store import policy as perception_policy
from pisa.services import retention

KEY = "settings"
# the subtree of the stored settings that PATCH /v1/settings neither shows nor changes: perception's signed
# key promotion (`settings.perception.key_promotion`, `perception.store.policy`), set only by its own
# signed route (`POST /v1/perception`) and kept as it is by every other write of the settings
SIGNED_ELSEWHERE = perception_policy.PATH[0]
_log = get_logger("pisa.settings")


def _with_kept(stored: Any, updated: dict[str, Any]) -> dict[str, Any]:
    """What a settings write stores: `updated`, with the stored subtree only its own signed route changes."""
    if isinstance(stored, dict) and SIGNED_ELSEWHERE in stored:
        return updated | {SIGNED_ELSEWHERE: stored[SIGNED_ELSEWHERE]}
    return updated


async def load(conn: AsyncConnection, language: str) -> dict[str, Any]:
    """Their settings over the defaults; `language` is Pisa's start language (the Owner's)."""
    return await _resolved(conn, rules.with_defaults(await get_setting(conn, KEY), language))


async def read(source: AsyncConnection | AsyncConnectionPool, language: str) -> dict[str, Any]:
    """`load` on a connection, or on one of the pool's (the Owner's reader)."""
    if isinstance(source, AsyncConnectionPool):
        async with source.connection() as conn:
            return await load(conn, language)
    return await load(source, language)


async def _resolved(conn: AsyncConnection, settings: dict[str, Any]) -> dict[str, Any]:
    """The values chosen when read: voice.provider null is OpenAI when an OpenAI key is set, else the phone's
    voice."""
    if settings["voice"]["provider"] is None:
        row = await (await conn.execute("SELECT 1 FROM provider_keys WHERE provider = 'openai'")).fetchone()
        settings["voice"]["provider"] = "openai" if row else "device"
    return settings


class SettingsService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        owner: Owner,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        hard_limits: HardLimits = hard_limit.DEFAULT,
        locked: bool = False,
    ) -> None:
        self._pool = pool
        self._locked = locked  # review mode: the app changes no setting (as the AI keys and caps)
        self._hard = hard_limits
        self._owner = owner
        self._clock = clock

    async def get(self) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            return await self._owner.settings(conn)

    async def patch_from_app(
        self,
        patch: Any,
        *,
        device_id: uuid.UUID,
        signed: Callable[[str], Awaitable[None]] | None = None,
        guard_signed: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """The app's PATCH /v1/settings: `patch`, unless this is a demo server (App Store review mode), whose
        settings are its operator's (409 `connector_off`, nothing changed). Reading them still works."""
        if self._locked:
            raise PisaError(
                "connector_off",
                "This is a demo server (App Store review mode): its settings are set by its operator.",
                "Use the settings this server already has",
            )
        return await self.patch(patch, device_id=device_id, signed=signed, guard_signed=guard_signed)

    async def patch(
        self,
        patch: Any,
        *,
        device_id: uuid.UUID | None = None,
        signed: Callable[[str], Awaitable[None]] | None = None,
        guard_signed: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Merge-PATCH (objects merge, arrays and null replace), validated as a whole, under a row lock.

        A shorter `messages_retention` (irreversible: the prune deletes) needs their signature:
        `signed(value)` is the phone-key guard (op `messages_retention`, target the new value), checked under
        the lock against the value it replaces. Lengthening it, or forever, needs none.
        Any change of `conversation.budget_guard`, on to off or off to on, needs it too: `guard_signed(value)`
        (op `voice_budget_guard`, target the new value), always, a fresh install with no key too."""
        if isinstance(patch, dict) and "google_ai_tier" in patch:
            raise PisaError(
                "validation_failed",
                "The Google AI tier is not changed with the settings: it is a declaration of the user's, "
                "recorded with who made it and when.",
                "Use PUT /v1/ai/google-tier",
            )
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                (KEY, Jsonb(rules.defaults(self._owner.tag))),
            )
            row = await (
                await conn.execute("SELECT value FROM app_settings WHERE key = %s FOR UPDATE", (KEY,))
            ).fetchone()
            current = rules.with_defaults(row[0] if row else None, self._owner.tag)
            updated = rules.apply_patch(current, patch)
            cap, hard = updated["places"]["monthly_cap_eur"], self._hard.monthly_eur
            if Decimal(str(cap)) > hard:
                raise PisaError(
                    "validation_failed",
                    f"The places cap (€{cap:.2f} a month) can't be above Pisa's hard limit (€{hard:.2f} a "
                    "month for every paid service together).",
                    "Choose a lower cap; only the server's operator can raise the hard limit",
                )
            value, previous = updated["messages_retention"], current["messages_retention"]
            if retention_rules.shortens(value, previous):
                if signed is None:
                    raise PisaError(
                        "biometric_required",
                        "Keeping messages for less time needs a signed confirmation.",
                        "Confirm the change in pisa",
                    )
                await signed(value)
            guard_to = updated["conversation"]["budget_guard"]
            if guard_to != current["conversation"]["budget_guard"]:
                if guard_signed is None:
                    raise PisaError(
                        "biometric_required",
                        "Changing how natural voice is held to your budget needs a signed confirmation.",
                        "Confirm the change in pisa",
                    )
                await guard_signed(guard_to)
            await conn.execute(
                "UPDATE app_settings SET value = %s, updated_at = now() WHERE key = %s",
                (Jsonb(_with_kept(row[0] if row else None, updated)), KEY),
            )
            if value != previous:  # the grace counts from the database's now()
                await retention.mark_changed(conn, value, previous, device_id)
            talker = ("mode", "talker")
            voice = ("provider", "model", "voice")
            if [updated["conversation"].get(k) for k in talker] != [
                current["conversation"].get(k) for k in talker
            ] or [updated["voice"].get(k) for k in voice] != [current["voice"].get(k) for k in voice]:
                # the talker is a processor in natural mode, and the server's voice while it speaks
                from pisa.services import disclosure

                await disclosure.changed(conn)  # every connected device is told the new disclosure
            resolved = await _resolved(conn, updated)
        _log.info("settings_updated", fields=sorted(_paths(patch)))
        return resolved

    async def key_promotion(self) -> bool:
        """Whether the owner turned perception's key promotion on (`settings.perception.key_promotion` is
        `on`; absent or anything else: off, as the store reads it, `perception.store.policy`)."""
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT value #>> %s FROM app_settings WHERE key = %s",
                    (list(perception_policy.PATH), KEY),
                )
            ).fetchone()
        return row is not None and row[0] == perception_policy.ON

    async def set_key_promotion(self, on: bool) -> bool:
        """Store perception's key promotion (`on` or `off`) under the settings' row lock. The caller has
        checked the owner's signature (op `perception_key_promotion`, target the new value): this only writes.
        A demo server (App Store review mode) changes no setting: 409 `connector_off`. Returns the value."""
        if self._locked:
            raise PisaError(
                "connector_off",
                "This is a demo server (App Store review mode): its settings are set by its operator.",
                "Use the settings this server already has",
            )
        value = perception_policy.ON if on else perception_policy.OFF
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                (KEY, Jsonb(rules.defaults(self._owner.tag))),
            )
            await conn.execute("SELECT 1 FROM app_settings WHERE key = %s FOR UPDATE", (KEY,))
            await conn.execute(
                "UPDATE app_settings SET value = jsonb_set(CASE WHEN jsonb_typeof(value -> %s) = "
                "'object' THEN value ELSE value || jsonb_build_object(%s::text, '{}'::jsonb) END, %s, "
                "to_jsonb(%s::text)), updated_at = now() WHERE key = %s",
                (SIGNED_ELSEWHERE, SIGNED_ELSEWHERE, list(perception_policy.PATH), value, KEY),
            )
        _log.info("settings_updated", fields=[".".join(perception_policy.PATH)])
        return on

    async def google_tier(self) -> dict[str, Any]:
        """The Google AI tier and its last declaration (`declared`: null while it was never declared)."""
        async with self._pool.connection() as conn:
            tier = rules.with_defaults(await get_setting(conn, KEY), self._owner.tag)["google_ai_tier"]
            return {"tier": tier, "declared": await last_google_declaration(conn, self._owner.tz)}

    async def set_google_tier(
        self,
        tier: str,
        *,
        declaration: dict[str, Any] | None = None,
        device_id: uuid.UUID | None = None,
        signed: Callable[[str], Awaitable[str | None]] | None = None,
        host: bool = False,
    ) -> dict[str, Any]:
        """Declare the Google AI tier (PUT /v1/ai/google-tier; `pisa setup`, with `host`), under the settings'
        row lock, and record who and when in the append-only log (one row a change, in the same transaction).

        A change to `free_eea_own_use` (from any tier, `paid` included), or to `paid` from a lower tier
        (`google_tier.needs_signature`), needs the phone's signature: `signed(tier)` is the guard (op
        `google_ai_tier`, target the new tier) and returns the signing key's kind; the host operator's own
        `pisa setup` needs none. A change to `free` or `unknown` needs none (`via` `session`). The same tier
        again changes and records nothing. `free_eea_own_use` needs `declaration` with both `in_eea_ch_uk` and
        `sole_user` true (the answers are not kept: the tier says it)."""
        if self._locked and not host:
            raise PisaError(
                "connector_off",
                "This is a demo server (App Store review mode): its settings are set by its operator.",
                "Use the settings this server already has",
            )
        if tier not in google_tier.TIERS:
            raise PisaError(
                "validation_failed",
                "The Google AI tier must be unknown, free, free_eea_own_use or paid.",
                "Pick one of the four values",
            )
        if tier == "free_eea_own_use" and not (
            isinstance(declaration, dict)
            and declaration.get("in_eea_ch_uk") is True
            and declaration.get("sole_user") is True
        ):
            raise PisaError(
                "validation_failed",
                "The free own-use tier needs the declaration: in the EEA, Switzerland or the UK, and the "
                "only person who uses this Pisa with this key (in_eea_ch_uk and sole_user, both true).",
                "Send the declaration with both answers true, or choose paid",
            )
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                (KEY, Jsonb(rules.defaults(self._owner.tag))),
            )
            row = await (
                await conn.execute("SELECT value FROM app_settings WHERE key = %s FOR UPDATE", (KEY,))
            ).fetchone()
            current = rules.with_defaults(row[0] if row else None, self._owner.tag)
            previous = current["google_ai_tier"]
            if tier == previous:
                return {"tier": tier, "declared": await last_google_declaration(conn, self._owner.tz)}
            via = "host" if host else "session"
            if google_tier.needs_signature(previous, tier) and not host:
                if signed is None:
                    raise PisaError(
                        "biometric_required",
                        "Letting Google receive more needs a signed confirmation.",
                        "Confirm the change in pisa",
                    )
                kind = await signed(tier)
                via = {"biometric": "face_id", "presence": "presence_key"}.get(kind or "", "device_key")
            updated = rules.apply_patch(current, {"google_ai_tier": tier})
            await conn.execute(
                "UPDATE app_settings SET value = %s, updated_at = now() WHERE key = %s",
                (Jsonb(_with_kept(row[0] if row else None, updated)), KEY),
            )
            name = None
            if device_id is not None:
                found = await (
                    await conn.execute("SELECT name FROM devices WHERE id = %s", (device_id,))
                ).fetchone()
                name = found[0][:100] if found else None
            await conn.execute(
                "INSERT INTO google_ai_tier_log (tier, previous, device_id, device_name, via, declared_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (tier, previous, device_id, name, via, self._clock()),
            )
            declared = await last_google_declaration(conn, self._owner.tz)
        _log.info("google_ai_tier_declared", tier=tier, previous=previous, via=via)
        return {"tier": tier, "declared": declared}

    async def messages_preview(self, value: str) -> dict[str, Any]:
        """How many messages `value` would remove, and from when (the first 03:30 a day after a
        change)."""
        if value not in retention_rules.MESSAGES_RETENTION:
            raise PisaError(
                "validation_failed",
                "The messages' retention must be forever, 1y or 90d.",
                "Pick one of the three values",
            )
        async with self._pool.connection() as conn:
            current = rules.with_defaults(await get_setting(conn, KEY), self._owner.tag)["messages_retention"]
            return await retention.preview(conn, value, current, self._owner.tz)


async def last_google_declaration(conn: AsyncConnection, tz: str) -> dict[str, Any] | None:
    """The last row of the Google AI tier log as the API shows it (the time in the server's zone `tz`): when,
    by whom, how, and the tier before; or None while the tier was never declared."""
    row = await (
        await conn.execute(
            "SELECT declared_at, device_id, device_name, via, previous FROM google_ai_tier_log "
            "ORDER BY id DESC LIMIT 1"
        )
    ).fetchone()
    if row is None:
        return None
    at, device, name, via, previous = row
    return {
        "at": at.astimezone(ZoneInfo(tz)).isoformat(),
        "by": {"device_id": str(device) if device else None, "device_name": name, "via": via},
        "previous": previous,
    }


def _paths(patch: Any, prefix: str = "") -> list[str]:
    if not isinstance(patch, dict):
        return [prefix] if prefix else []
    out: list[str] = []
    for key, value in patch.items():
        where = f"{prefix}.{key}" if prefix else str(key)
        out += _paths(value, where) if isinstance(value, dict) else [where]
    return out
