"""`pisa perception on | off | status | backfill --days N`: the second reading of their mail, from the host
(contract 2.9).

The same façade as `POST /v1/perception` (`services/perception_live.PerceptionLive`), so the readiness
checks and their refusals are the app's: `model_not_configured`, `ai_consent_required`,
`perception_blob_root_missing`.
`on` is the signed class `egress` and `off` the class `account` (E1): the host acts as a `device` key, so a
signing policy that asks more of the class refuses it with 403 `signature_kind_required`, the refusal of
`services.signing_policy`. "Turn off and delete" is the app's: it is a signed erase and has no command here.
`backfill --days N` (D-188) is the one read of the last 1 to 30 days, once for each opt-in, a separate act of
class `egress`: it prints the number of mails and its own cost cap (the item cap for each mail), asks y/N
(`--yes` answers it), then reads them oldest first and stops at the cap. `status` prints codes and instants
only. The experimental feature `perception` gates all of them.
"""

import argparse
import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg

from pisa.domain import experimental, signing
from pisa.domain.errors import PisaError
from pisa.settings import Settings

FEATURE = "perception"
CLASS: dict[str, signing.ActionClass] = {"on": "egress", "off": "account", "backfill": "egress"}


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


BACKFILL_STATES = {
    "running": "reading",
    "done": "finished",
    "stopped_at_cap": "stopped at its cap",
    "stopped": "stopped before it was through",
    "failed": "failed: the mail could not be fetched; turn reading off and on to try again",
}
BACKFILL_LINE = "past days: {state}, {read} of {total} mails read"
BACKFILL_LINE_COUNTING = "past days: {state}, {read} mails read so far"  # the window is not counted yet
ASK = "Read these {mails} mails now, for at most {cap} euro? [y/N] "


async def _backfill(loop: Any, days: int, yes: bool) -> list[str]:
    """State the count and the cap, ask, then read the window (the one read of this opt-in)."""
    stated = await loop.backfill_preview(days)
    lines = [f"days: {stated['days']}", f"mails: {stated['mails']}", f"cap_eur: {stated['cap_eur']}"]
    if not stated["mails"]:
        return [*lines, "read: 0"]
    if not yes:
        answer = await asyncio.to_thread(input, ASK.format(mails=stated["mails"], cap=stated["cap_eur"]))
        if answer.strip().lower() not in ("y", "yes"):
            return [*lines, "read: 0", "stopped: declined"]
    done = await loop.backfill(days)
    return [*lines, f"read: {done['read']}", f"stopped: {done['stopped'] or '-'}"]


async def _lines(loop: Any, pool: Any, ai: Any, settings: Settings) -> list[str]:
    from pisa.services.perception_live import has_consent, has_model
    from pisa.settings import get_perception_settings

    state = await loop.state()
    shown = state.backfill
    progress = (
        []
        if shown is None
        else [
            (BACKFILL_LINE if shown.total is not None else BACKFILL_LINE_COUNTING).format(
                state=BACKFILL_STATES[shown.state], read=shown.read, total=shown.total
            )
        ]
    )
    return [
        f"enabled: {_yes(state.enabled)}",
        f"since: {_instant(state.started_at if state.enabled else None)}",
        f"ready.model: {_yes(await has_model(ai))}",
        f"ready.consent: {_yes(await has_consent(pool, settings.ollama_base_url))}",
        f"ready.storage: {_yes(bool(get_perception_settings().perception_blobs))}",
        f"paused.code: {state.paused_code or '-'}",
        *progress,
    ]


async def _run(settings: Settings, action: str, days: int | None = None, yes: bool = False) -> list[str]:
    from pisa.brain.models.gateway import ModelGateway
    from pisa.cli import _http_client
    from pisa.connectors.speech import speech_providers
    from pisa.db.pool import open_pool
    from pisa.infra import hard_limit
    from pisa.infra.keys import KeyStore
    from pisa.services import signing_policy
    from pisa.services.ai import AiService
    from pisa.services.google import GoogleService
    from pisa.services.google_sync import fetch_window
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
    sync_http = httpx.Client()  # google-auth's refresh is synchronous: the second client the service takes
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
            google = GoogleService(
                pool, keys, http, sync_http, owner=owner, clock=clock, transport=settings.google_transport,
                raw_max_bytes=settings.google_raw_max_mb * 1024 * 1024,
            )  # fmt: skip
            loop = PerceptionLive(
                settings.database_url, owner=owner, clock=clock, deps=lambda: deps_for(settings),
                reader=extract_reader(gateway, lambda: deps_for(settings)),
                ready=readiness(pool, ai, settings.ollama_base_url),
                fetch=lambda n: fetch_window(pool, google, n),
            )  # fmt: skip
            try:
                if action in CLASS:
                    async with pool.connection() as conn:
                        allow(await signing_policy.current(conn, clock()), CLASS[action])
                    try:
                        if action == "backfill":
                            assert days is not None
                            return await _backfill(loop, days, yes)
                        await (loop.turn_on() if action == "on" else loop.turn_off())
                    except NotReady as not_ready:
                        raise not_ready.error() from None
                return await _lines(loop, pool, ai, settings)
            finally:
                await ai.drain()
    finally:
        await asyncio.to_thread(sync_http.close)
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
        lines = asyncio.run(
            _run(
                settings,
                args.perception_command,
                getattr(args, "days", None),
                bool(getattr(args, "yes", False)),
            )
        )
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
    back = commands.add_parser(
        "backfill",
        help="read the last days of mail once (1 to 30): it states the mails and the cap, then asks",
    )
    back.add_argument("--days", type=int, required=True, choices=range(1, 31), metavar="N", help="1 to 30")
    back.add_argument("--yes", action="store_true", help="answer yes to the question")
    back.set_defaults(func=run)
