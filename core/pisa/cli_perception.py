"""`pisa perception on | off | status`: the second reading of their mail, from the host (contract 2.9).

The same façade as `POST /v1/perception` (`services/perception_live.PerceptionLive`), so the readiness
checks and their refusals are the app's: `model_not_configured`, `ai_consent_required`,
`perception_blob_root_missing`.
`on` is the signed class `egress` and `off` the class `account` (E1): the host acts as a `device` key, so a
signing policy that asks more of the class refuses it with 403 `signature_kind_required`, the refusal of
`services.signing_policy`. "Turn off and delete" is the app's: it is a signed erase and has no command here.
`status` prints codes and instants only. The experimental feature `perception` gates all three.
"""

import argparse
import asyncio
from datetime import UTC, datetime
from typing import Any

import psycopg

from pisa.domain import experimental, signing
from pisa.domain.errors import PisaError
from pisa.settings import Settings

FEATURE = "perception"
CLASS: dict[str, signing.ActionClass] = {"on": "egress", "off": "account"}


def allow(policy: signing.Policy, cls: signing.ActionClass) -> None:
    """The host signs as a `device` key: 403 `signature_kind_required` when the policy asks more for `cls`."""
    from pisa.services.signing_policy import kind_required

    required = policy.required(cls)
    if not signing.at_least("device", required):
        raise kind_required(required)


def _instant(at: datetime | None) -> str:
    return "-" if at is None else at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _yes(value: bool) -> str:
    return "yes" if value else "no"


async def _lines(loop: Any, pool: Any, ai: Any, settings: Settings) -> list[str]:
    from pisa.services.perception_live import has_consent, has_model
    from pisa.settings import get_perception_settings

    state = await loop.state()
    return [
        f"enabled: {_yes(state.enabled)}",
        f"since: {_instant(state.started_at if state.enabled else None)}",
        f"ready.model: {_yes(await has_model(ai))}",
        f"ready.consent: {_yes(await has_consent(pool, settings.ollama_base_url))}",
        f"ready.storage: {_yes(bool(get_perception_settings().perception_blobs))}",
        f"paused.code: {state.paused_code or '-'}",
    ]


async def _run(settings: Settings, action: str) -> list[str]:
    from pisa.brain.models.gateway import ModelGateway
    from pisa.cli import _http_client
    from pisa.connectors.speech import speech_providers
    from pisa.db.pool import open_pool
    from pisa.infra import hard_limit
    from pisa.infra.keys import KeyStore
    from pisa.services import signing_policy
    from pisa.services.ai import AiService
    from pisa.services.owner import provide
    from pisa.services.perception_live import (
        NotReady,
        PerceptionLive,
        deps_for,
        extract_reader,
        readiness,
    )

    def clock() -> datetime:
        return datetime.now(UTC)

    keys, owner, hard = KeyStore(settings.secrets_key), provide(settings, clock), hard_limit.limits(settings)
    pool = await open_pool(settings.database_url, max_size=2)
    loop = None
    try:
        await pool.wait(timeout=10)  # the database answers, or a clear error
        async with _http_client() as http:
            ai = AiService(
                pool, keys, http, speech=speech_providers(http), owner=owner,
                ollama_base_url=settings.ollama_base_url, hard_limits=hard,
            )  # fmt: skip
            gateway = ModelGateway(
                pool, keys, owner=owner, ollama_base_url=settings.ollama_base_url, clock=clock, http=http,
                hard_limits=hard,
            )  # fmt: skip
            loop = PerceptionLive(
                settings.database_url, owner=owner, clock=clock, deps=lambda: deps_for(settings),
                reader=extract_reader(gateway, lambda: deps_for(settings)),
                ready=readiness(pool, ai, settings.ollama_base_url),
            )  # fmt: skip
            try:
                if action in CLASS:
                    async with pool.connection() as conn:
                        allow(await signing_policy.current(conn, clock()), CLASS[action])
                    try:
                        await (loop.turn_on() if action == "on" else loop.turn_off())
                    except NotReady as not_ready:
                        raise not_ready.error() from None
                return await _lines(loop, pool, ai, settings)
            finally:
                await ai.drain()
    finally:
        if loop is not None:
            await loop.close()
        await pool.close()


def cmd_perception(args: argparse.Namespace, settings: Settings) -> int:
    from pisa.cli import _fail, _unreachable

    enabled = experimental.enabled(settings.experimental, review_mode=settings.review_mode)
    if not experimental.on(FEATURE, enabled):
        return _fail(
            PisaError("not_found", "There is no such feature on this server.", "Check PISA_EXPERIMENTAL")
        )
    try:
        lines = asyncio.run(_run(settings, args.perception_command))
    except PisaError as err:
        return _fail(err)
    except (psycopg.OperationalError, TimeoutError) as exc:
        return _fail(_unreachable(exc))
    print("\n".join(lines))
    return 0


def add_perception_parser(sub: Any, run: Any) -> None:
    commands = sub.add_parser(
        "perception", help="the second reading of their mail: turn it on or off, and see its state"
    ).add_subparsers(dest="perception_command", required=True)
    commands.add_parser("on", help="start reading the mail that arrives from now on").set_defaults(func=run)
    commands.add_parser(
        "off", help="stop reading; what pisa worked out stays under its retention"
    ).set_defaults(func=run)
    commands.add_parser(
        "status", help="whether it is on, what it still needs, and why it waits"
    ).set_defaults(func=run)
