"""Discovery, `GET /v1/server`: what this server is and offers, before pairing. No auth and nothing personal.

Contract 2's `$defs/ServerDiscovery` (CONTRACT-2 §4.1), built by `discovery`: the install's id (which
signed approvals bind, `server_identity`), the versions it speaks, its features (the `/v2/live` welcome's
list: `stop` and `approvals.signed` always; then each experimental feature turned on, as
`experimental.<id>`), its readiness, how it sees itself reached, its push modes (`relay` only when
PISA_PUSH_RELAY_URL is set and the experimental `push_relay` is on), its pairing methods (QR and the typed
token, when it has a TLS pin to show), and only the revision of its AI disclosure. No addresses, pins,
provider names or anything of the user's.
"""

import hashlib
import ipaddress
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Request

from pisa import __version__
from pisa.api import schemas
from pisa.api.deps import DeviceDep, RuntimeDep
from pisa.api.perception import perception_on
from pisa.api.rest import ERROR_RESPONSES
from pisa.catalog.digest import canonical_json
from pisa.db.errors import UNREACHABLE, database_unreachable
from pisa.db.migrate import latest_version
from pisa.domain import experimental
from pisa.domain import protocol_versions as versions
from pisa.logging import get_logger
from pisa.perception.store.questions import load_labels
from pisa.services import a2ui, disclosure, endpoints
from pisa.services.phone_notify import phone_notify_on
from pisa.services.push import APNS_SECRET
from pisa.services.server_identity import server_id

_log = get_logger("pisa.server")
router = APIRouter(prefix="/v1", tags=["discovery"], responses=ERROR_RESPONSES)

CONTRACT_VERSIONS = list(versions.CONTRACTS)
AGUI_VERSIONS = [versions.AGUI]
A2UI_VERSIONS = [versions.A2UI]
MCP_APPS_VERSIONS = [versions.MCP_APPS]
# What this server implements completely, by the names of protocol/FEATURES.md (contract 2's ids below). The
# safety features `stop` and `approvals` are always listed, never paywalled or deprecated. (`coder` is not in
# this server.)
FEATURE_NAMES: tuple[str, ...] = (
    "stop",
    "approvals",
    "talk",
    "talk_natural",
    "talk_text",
    "app_actions",
    "briefing_view",
    "phone_maps",
    "phone_notify",
    "presentation",
    "drawings",
    "phone_actions",
    "today",
    "tasks",
    "planning",
    "follow",
    "briefing",
    "guardian",
    "autopilot",
    "trust",
    "vault",
    "people",
    "money",
    "trips",
    "places",
    "rituals",
    "connectors",
    "health",
    "profile",
    "voice",
    "voice_id",
    "ai_models",
    "views",
    "world",
    "data_erase",
    "watch",
    "companion",
    "notices",
    "google_ai_tier",
    "forse",
    "evidence",
    "storylines",
    "signing_policy",
    "approvals_draft_link",
    "tasks_proposals",
    "google_prompts",
    "approvals_one_yes",
    "perception",
    "perception_cards",
)
# contract 2's id and version for a feature whose id differs from its name (`approvals.signed`: approvals as
# signed interrupts; `conversation` as in `features_needing_tools`); every other id is its name, version 1
V2_FEATURES: dict[str, tuple[str, int]] = {
    "approvals": ("approvals.signed", 2),
    "talk": ("conversation", 1),
    "talk_natural": ("voice.natural", 1),
    "talk_text": ("talk.text", 1),  # words typed into an open talk (`pisa.voice.talk.text`, contract 2.1)
    # contract 2.2 (`pisa.app`): Pisa opens the app's own screens and the app reports back (`pisa.app.open`,
    # `pisa.app.result`); the riepilogo is a view of the current plan, re-read on `pisa.app.changed`
    "app_actions": ("app.actions", 1),
    "briefing_view": ("briefing.view", 1),
    # contract 2.3 (`pisa.maps`): place searches and travel times asked of the phone's own maps first; listed
    # only while served (`phone_maps_on`)
    "phone_maps": ("maps.phone", 1),
    # contract 2.3 (`pisa.notify`): the phone schedules Pisa's reminders, task, calendar and leave alerts and
    # watches its places itself; listed only while served (`phone_notify_on`)
    "phone_notify": ("notify.local", 1),
    # contract 2.6: the notices a user may list and cancel; the signed declaration of the Google AI tier
    "google_ai_tier": ("ai.google_tier", 1),
    # contract 2.8: the signing policy, `GET /v1/signing/policy` and its signed changes (`pisa-approval/3`)
    "signing_policy": ("signing.policy", 1),
    # contract 2.8: an email approval's `draft_ref` and `gmail_url`; the task proposals Pisa makes and the
    # user accepts; Google's own prompts for the background reads (listed only while Google is on)
    "approvals_draft_link": ("approvals.draft_link", 1),
    "tasks_proposals": ("tasks.proposals", 1),
    "google_prompts": ("google.prompts", 1),
    # contract 2.8: one yes, then act: an approval's end state, its failure code and one Retry (`POST
    # /v1/approvals/{id}/retry`), its latch, and a spoken yes that needs a signature now (`signature_needed`)
    "approvals_one_yes": ("approvals.one_yes", 1),
    # contract 2.9: the second reading of their mail (the routes exist: the experimental feature is on) and
    # pisa's questions and quiet lines (`perception.cards`: listed only once the release's gate opens, D18)
    "perception": ("perception", 1),
    "perception_cards": ("perception.cards", 1),
}
# `$defs/FeatureList`: the `/v2/live` welcome's and `discovery`'s
FEATURES: list[dict[str, Any]] = [
    {"id": V2_FEATURES.get(name, (name, 1))[0], "version": V2_FEATURES.get(name, (name, 1))[1]}
    for name in FEATURE_NAMES
]
EXPERIMENTAL_PREFIX = "experimental."
# App Store review mode (PISA_REVIEW_MODE): a demo server, with synthetic data and nothing connected, so the
# app can say so ("Demo server")
REVIEW_MODE: dict[str, Any] = {"id": "review_mode", "version": 1}


def phone_maps_on(settings: Any) -> bool:
    """The phone's own maps are asked (`maps.phone`, `pisa.maps`): PISA_PHONE_MAPS_ENABLED, never in review
    mode (no places provider at all there)."""
    return bool(getattr(settings, "phone_maps_enabled", True)) and not getattr(settings, "review_mode", False)


def google_on(enabled: Any) -> bool:
    """Google is on (supported, so unless forced off): `google.prompts` is listed only then."""
    return experimental.on("google", enabled)


def served(
    *,
    phone_maps: bool = True,
    phone_notify: bool = True,
    google: bool = True,
    perception: bool = False,
    cards: bool = False,
) -> list[dict[str, Any]]:
    """`FEATURES` less the switched ones that are off: the `/v2/live` welcome's list, discovery's first.
    `perception` and `perception.cards` are listed only while served (off by default)."""
    off = (
        (set() if phone_maps else {"maps.phone"})
        | (set() if phone_notify else {"notify.local"})
        | (set() if google else {"google.prompts"})
        | (set() if perception else {"perception"})
        | (set() if cards else {"perception.cards"})
    )
    return [f for f in FEATURES if f["id"] not in off]


def features(
    enabled: frozenset[str], *, review_mode: bool = False, phone_maps: bool = True, phone_notify: bool = True,
    cards: bool = False,
) -> list[dict[str, Any]]:  # fmt: skip
    """Discovery's features: `FEATURES` (less `maps.phone` when the phone's maps are off, `notify.local` when
    its notifications are, `google.prompts` when Google is off), then each
    experimental feature PISA_EXPERIMENTAL turned on, as `experimental.<id>` version 1 (contract 2's Feature
    id pattern allows it; nothing else changes), and `review_mode` on a server in App Store review mode (where
    no experimental feature is on)."""
    listed = [{"id": EXPERIMENTAL_PREFIX + f, "version": 1} for f in experimental.listed(enabled)]
    return [
        *served(
            phone_maps=phone_maps,
            phone_notify=phone_notify,
            google=google_on(enabled),
            perception=perception_on(enabled),
            cards=perception_on(enabled) and cards,
        ),
        *listed,
        *([REVIEW_MODE] if review_mode else []),
    ]


def _network(host: str) -> str:
    """How the server is reached, from the host the request named: a tailnet name or address, a private or
    local one, or unknown (never claimed public: the app judges that from where it reached the server)."""
    host = host.strip("[]").lower()
    if host.endswith(".ts.net"):
        return "tailnet"
    if host == "localhost" or host.endswith((".local", ".lan", ".home.arpa")):
        return "lan"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "unknown"
    if address in ipaddress.ip_network("100.64.0.0/10") or address in ipaddress.ip_network(
        "fd7a:115c:a1e0::/48"
    ):
        return "tailnet"
    if address.is_private or address.is_loopback or address.is_link_local:
        return "lan"
    return "unknown"


async def discovery(runtime: Any, scheme: str, host: str) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    sid: str | None = None
    direct = False
    revision: str | None = None
    try:
        async with runtime.pool.connection() as conn:
            sid = await server_id(conn)
            revision = (await disclosure.current(conn, runtime.settings.ollama_base_url))["revision"]
            checks.append({"name": "database", "ok": True})
            applied = await (
                await conn.execute("SELECT coalesce(max(version), 0) FROM schema_migrations")
            ).fetchone()
            checks.append({"name": "migrations", "ok": bool(applied) and applied[0] == latest_version()})
            direct = runtime.push.configured() and (
                await (
                    await conn.execute("SELECT 1 FROM server_secrets WHERE name = %s", (APNS_SECRET,))
                ).fetchone()
                is not None
            )
    except UNREACHABLE as exc:
        _log.error("discovery_database_unreachable", cause=exc.__class__.__name__)
        checks = [{"name": "database", "ok": False}]
    relay = runtime.push.relay_configured()
    checks.append({"name": "push", "ok": direct or relay})
    doc: dict[str, Any] = {
        "product": "pisa",
        "serverId": sid,
        "serverVersion": __version__,
        "contract": {"versions": CONTRACT_VERSIONS},
        "agui": AGUI_VERSIONS,
        "a2ui": {"versions": A2UI_VERSIONS, "catalogIds": list(a2ui.CATALOG_IDS)},
        "mcpApps": MCP_APPS_VERSIONS,
        "features": features(
            runtime.enabled,
            review_mode=runtime.settings.review_mode,
            phone_maps=phone_maps_on(runtime.settings),
            phone_notify=phone_notify_on(runtime.settings),
            cards=runtime.cards,
        ),
        "readiness": {
            "ready": all(c["ok"] for c in checks if c["name"] in ("database", "migrations"))
            and sid is not None,
            "checks": checks,
        },
        "reach": {"scheme": "https" if scheme == "https" else "http", "network": _network(host)},
        "push": {
            "modes": [m for m, on in (("relay", relay), ("direct", direct), ("none", True)) if on],
            "relayConfigured": relay,
        },
    }
    if endpoints.revision(runtime.settings) is not None:  # a pin to show and addresses to put in the QR
        doc["pairing"] = {"methods": ["qr_v1", "typed_v1"]}
    if revision is not None:
        doc["ai"] = {"disclosureRevision": revision}
    if runtime.settings.docs_url:  # contract 2.6: set by the operator (PISA_DOCS_URL)
        doc["docsUrl"] = runtime.settings.docs_url
    return doc


def texts_digest(texts: Mapping[str, Mapping[str, str]]) -> str:
    """SHA-256 (hex) of the canonical JSON (`pisa.catalog.digest.canonical_json`, UTF-8) of a text table."""
    return hashlib.sha256(canonical_json(texts).encode("utf-8")).hexdigest()


@router.get("/texts/digest", response_model=schemas.TextsDigest)
async def texts_digest_route(_: DeviceDep) -> dict[str, Any]:
    """Contract 2.10: the digest of the user-visible text table (`sha256`, over `pisa.catalog.digest.
    canonical_json` of every key in both languages) and its number of `keys`. The app pins it instead of
    digests of its own; one changed word changes it. It is not part of discovery (`GET /v1/server`)."""
    texts = load_labels().texts
    return {"sha256": texts_digest(texts), "keys": len(texts)}


@router.get(
    "/server",
    response_model=schemas.ServerDiscovery,
    response_model_exclude_none=True,
    openapi_extra={"security": []},
)
async def server(request: Request, runtime: RuntimeDep) -> dict[str, Any]:
    """What this server is and offers (contract 2's `ServerDiscovery`). No authentication, nothing personal.
    Called on connect, after pairing and when the app comes back to the foreground. 500 internal when the
    database can't say which install this is."""
    doc = await discovery(runtime, request.url.scheme, request.url.hostname or "")
    if doc["serverId"] is None:
        raise database_unreachable()
    return doc
