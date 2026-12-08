"""Connectors. Google Sign-In runs on the iPhone; Pisa receives the one-time server
auth code and exchanges it itself. There is no redirect URI or callback page on Pisa.

every source is a connector in one registry (`GET /v1/connectors`). Their switch and their settings
(`PATCH /v1/connectors/{id}`), a credential (`PUT`/`DELETE /v1/connectors/{id}/credential`) and a bank's
consent (`POST /v1/connectors/{id}/consent/code`) are signed by the phone (`device` challenge): ops
`connector`, `connector_credential`, `connector_consent`; the target is `<id>:<SHA-256 hex of the body as
sent>` (the consent's code: of the code; a credential's removal: `<id>:delete`)."""

import re
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request, Response

from pisa.api import connectors_schemas as cs
from pisa.api import schemas
from pisa.api.deps import DeviceDep, LangDep, RuntimeDep, SignedDep, running
from pisa.api.rest import ERROR_RESPONSES
from pisa.connectors.google import oauth
from pisa.domain import experimental, google_setup, health_days
from pisa.domain.errors import PisaError
from pisa.services.connectors import ConnectorsService
from pisa.services.phone_keys import digest

router = APIRouter(prefix="/v1/connectors", tags=["connectors"], responses=ERROR_RESPONSES)
health = APIRouter(prefix="/v1/health", tags=["connectors"], responses=ERROR_RESPONSES)
obligations = APIRouter(prefix="/v1/obligations", tags=["connectors"], responses=ERROR_RESPONSES)


ConnectorsDep = Annotated[
    ConnectorsService,
    running("connectors", "internal", "The connectors' registry isn't running.", "Restart Pisa"),
]


def _exists(runtime: Any, *features: str) -> None:
    """404 `not_found` unless one of these experimental features is on (`PISA_EXPERIMENTAL`): an off one's
    routes don't exist."""
    if not experimental.any_on(features, runtime.enabled):
        raise PisaError("not_found", "There is no such connector on this server.", "Pick one from Settings")


async def _with_google(runtime: Any, out: dict[str, Any], device: DeviceDep) -> dict[str, Any]:
    if out["id"] == "google":
        out["google"] = await runtime.google.connector(device.id)
    return out


# The bank's return address (Enable Banking's `redirect_url`, `https://<Pisa>/v1/connectors/bank/return`): the
# bank's page sends their browser here after their consent; Pisa hands the code and the state, unchanged, to
# the app (`pisa://bank-consent`), whose signed `POST …/consent/code` exchanges them. No session, nothing
# stored, nothing logged; only a code and a state of plain token characters pass, no other parameter.
APP_BANK_RETURN = "pisa://bank-consent"
_RETURN_TOKEN = re.compile(r"^[A-Za-z0-9._~-]{1,512}$")


@router.get("/bank/return", include_in_schema=False)
async def bank_return(runtime: RuntimeDep, code: str | None = None, state: str | None = None) -> Response:
    _exists(runtime, "bank")
    passed = {k: v for k, v in (("code", code), ("state", state)) if v and _RETURN_TOKEN.match(v)}
    if "code" not in passed:
        passed = {"error": "denied", **({"state": passed["state"]} if "state" in passed else {})}
    return Response(
        status_code=302,
        headers={
            "Location": f"{APP_BANK_RETURN}?{urlencode(passed)}",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("", response_model=cs.ConnectorsOut)
async def connectors(device: DeviceDep, runtime: RuntimeDep, service: ConnectorsDep) -> dict[str, object]:
    """Every connector, its state and its settings' schema (Settings → Connections)."""
    return {"connectors": [await _with_google(runtime, c, device) for c in await service.all()]}


@router.get("/google", response_model=schemas.Connector)
async def google(device: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """The Google connection's own detail, as the list's `google` field."""
    _exists(runtime, "google")
    return await runtime.google.connector(device.id)


@router.get("/google/setup", response_model=schemas.GoogleSetup, response_model_by_alias=True)
async def google_setup_guide(_: DeviceDep, runtime: RuntimeDep, lang: LangDep) -> dict[str, Any]:
    """The steps to make your own Google project and web client (Personal mode), the exact redirect URI and
    scopes to copy, and what that means: your project is yours, and Pisa never receives your keys or data."""
    _exists(runtime, "google")
    return google_setup.guide(runtime.google.redirect_uri, list(oauth.SCOPES), lang)


@router.put("/google/credentials", status_code=204)
async def google_credentials(
    body: schemas.GoogleCredentials, _: DeviceDep, runtime: RuntimeDep, signed: SignedDep
) -> Response:
    """Your own Google project's web client (Personal mode): its ID and secret, kept on this server only, the
    secret sealed. Signed (`device` op `google_credentials`, target the SHA-256 hex of
    `<web_client_id>\\n<web_client_secret>`) by a key of this device that the signing policy accepts
    (contract 2.8; unsigned only before pisa holds any key, while the policy asks `device`)."""
    _exists(runtime, "google")
    target = digest(f"{body.web_client_id}\n{body.web_client_secret}")
    await runtime.autopilot.keys.guard(
        "google_credentials",
        target,
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
    )
    await runtime.google.set_credentials(body.web_client_id, body.web_client_secret)
    return Response(status_code=204)


@router.delete("/google/credentials", status_code=204)
async def google_credentials_delete(_: DeviceDep, runtime: RuntimeDep) -> Response:
    """Forget your own Google project's web client (nothing is sent to Google). 409 `provider_in_use` while
    Google is connected through it: disconnect first."""
    _exists(runtime, "google")
    await runtime.google.delete_credentials()
    return Response(status_code=204)


@router.post("/google/start", response_model=schemas.GoogleStart)
async def google_start(
    device: DeviceDep, runtime: RuntimeDep, signed: SignedDep, lang: LangDep
) -> dict[str, Any]:
    """Google's consent page for your own web client: open `auth_url` in the browser (an
    ASWebAuthenticationSession, callback scheme `pisa`). Google comes back to this server's `redirect_uri`,
    which exchanges the code and sends the browser to `pisa://google-connected?status=connected` (or
    `status=error&reason=…`). Signed
    (`device` op `google_connect`, target the SHA-256 hex of the `redirect_uri` read in GET /google) by a key
    of this device that the signing policy accepts (contract 2.8; unsigned only before pisa holds any key,
    while the policy asks `device`)."""
    _exists(runtime, "google")
    target = digest(runtime.google.redirect_uri or "")
    await runtime.autopilot.keys.guard(
        "google_connect", target, signed.nonce, signed.signature, signed.key_id, device_id=signed.device_id
    )
    return await runtime.google.start(device.id, lang)


@router.get("/google/prompts", response_model=cs.GooglePrompts)
async def google_prompts(_: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Google's own approval prompts for Pisa's background reads, waiting for the user (over Google's MCP
    server; the sync of that product is paused meanwhile). Show each with Google's title and message."""
    _exists(runtime, "google")
    return {"prompts": await runtime.google.prompts.pending()}


@router.post(
    "/google/prompts/{prompt_id}",
    response_model=cs.GooglePromptOutcome,
    responses={
        403: {"model": schemas.ErrorResponse, "description": "biometric_required, signature_kind_required"}
    },
)
async def google_prompt_answer(
    prompt_id: str, body: cs.GooglePromptAnswer, _: DeviceDep, runtime: RuntimeDep, signed: SignedDep
) -> dict[str, Any]:
    """The user's own answer to one of Google's prompts (their tap; pisa never answers one), passed on to
    Google. `saved`: pisa keeps the approval 90 days; 7 days before it ends, pisa's own re-check appears in
    `GET /v1/connectors/google/prompts` (choices `saved` and `no`), and `no` stops the background reads until
    Google is connected again. `no` is always offered. `saved` is offered (in `choices`) only for a
    background Gmail read, and it is signed by the phone, always, a fresh install
    too (`device` challenge, op `google_saved_approval`, target `<product>:<prompt id>`, e.g.
    `gmail:5b0e4c1e-8a7d-4c4b-9a39-2f4f1c9d7e10`), by a key of this device that the signing policy accepts
    for `saved_approval` (contract 2.8); never from the watch. `once` and `no` need no signature. 404
    unknown, 409 already answered."""
    _exists(runtime, "google")

    async def guard(target: str) -> None:
        await runtime.autopilot.keys.guard(
            "google_saved_approval", target, signed.nonce, signed.signature, signed.key_id,
            always=True, device_id=signed.device_id,
        )  # fmt: skip

    return await runtime.google.prompts.answer(prompt_id, body.choice, signed=guard)


@router.post("/google/confirm", response_model=schemas.Connector)
async def google_confirm(device: DeviceDep, runtime: RuntimeDep, signed: SignedDep) -> dict[str, Any]:
    """Yes, `pending_account` is mine: Google came back with another account than the connected one (or
    the first), and it connects only now (another account's caches go only now). The device that started
    the sign-in only, within 15 minutes. Signed (`device` op `google_connect`, target
    `confirm:<pending_account>`)."""
    _exists(runtime, "google")
    account = await runtime.google.pending_account(device.id) or ""
    await runtime.autopilot.keys.guard(
        "google_connect", f"confirm:{account}", signed.nonce, signed.signature, signed.key_id,
        device_id=signed.device_id,
    )  # fmt: skip
    return await runtime.google.confirm(device.id, account)  # checked again in the transaction


@router.post("/google/cancel", status_code=204)
async def google_cancel(device: DeviceDep, runtime: RuntimeDep, signed: SignedDep) -> Response:
    """No, not mine: the held authorization is revoked at Google and forgotten; nothing changes. The device
    that started the sign-in only. Signed (`device` op `google_connect`, target `cancel`)."""
    await runtime.autopilot.keys.guard(
        "google_connect", "cancel", signed.nonce, signed.signature, signed.key_id, device_id=signed.device_id
    )
    await runtime.google.cancel(device.id)
    return Response(status_code=204)


@router.delete("/google", status_code=204)
async def google_disconnect(_: DeviceDep, runtime: RuntimeDep, signed: SignedDep) -> Response:
    """Signed (`device` challenge, op `google_disconnect`, target `google`) once Pisa
    has a key."""
    _exists(runtime, "google")
    await runtime.autopilot.keys.guard(
        "google_disconnect",
        "google",
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
    )
    await runtime.google.disconnect()
    return Response(status_code=204)


@router.get("/{connector_id}", response_model=cs.ConnectorOut)
async def connector(
    connector_id: str, device: DeviceDep, runtime: RuntimeDep, service: ConnectorsDep
) -> dict[str, Any]:
    return await _with_google(runtime, await service.get(connector_id), device)


@router.patch("/{connector_id}", response_model=cs.ConnectorOut)
async def change(
    connector_id: str,
    body: cs.ConnectorPatch,
    request: Request,
    device: DeviceDep,
    runtime: RuntimeDep,
    service: ConnectorsDep,
    signed: SignedDep,
) -> dict[str, Any]:
    """Their switch and their settings. Signed (`device` op `connector`, target `<id>:<SHA-256 hex of the body
    as sent>`) by a key of this device that the signing policy accepts (contract 2.8; unsigned only before
    Pisa holds any key, while the policy asks `device`). Switching on a connector with `data_out` needs
    `data_out_seen`
    once."""
    service.spec(connector_id)  # 404 before the signature is spent
    target = f"{connector_id}:{digest((await request.body()).decode())}"
    await runtime.autopilot.keys.guard(
        "connector", target, signed.nonce, signed.signature, signed.key_id, device_id=signed.device_id
    )
    out = await service.patch(
        connector_id, enabled=body.enabled, settings=body.settings, data_out_seen=body.data_out_seen
    )
    return await _with_google(runtime, out, device)


@router.put("/{connector_id}/credential", response_model=cs.ConnectorOut)
async def set_credential(
    connector_id: str,
    body: cs.CredentialIn,
    request: Request,
    _: DeviceDep,
    runtime: RuntimeDep,
    service: ConnectorsDep,
    signed: SignedDep,
) -> dict[str, Any]:
    """Their key or password, write-only (sealed; never returned or logged). Signed (`device` op
    `connector_credential`, target `<id>:<SHA-256 hex of the body as sent>`)."""
    service.spec(connector_id)
    target = f"{connector_id}:{digest((await request.body()).decode())}"
    await runtime.autopilot.keys.guard(
        "connector_credential",
        target,
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
    )
    return await service.set_credential(connector_id, body.fields)


@router.delete("/{connector_id}/credential", response_model=cs.ConnectorOut)
async def delete_credential(
    connector_id: str, _: DeviceDep, runtime: RuntimeDep, service: ConnectorsDep, signed: SignedDep
) -> dict[str, Any]:
    """Removes the credential (and a bank's consent with it). Signed (op `connector_credential`, target
    `<id>:delete`)."""
    service.spec(connector_id)
    await runtime.autopilot.keys.guard(
        "connector_credential",
        f"{connector_id}:delete",
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
    )
    return await service.delete_credential(connector_id)


@router.post("/{connector_id}/consent", response_model=cs.ConsentStart)
async def consent_start(
    connector_id: str, _: DeviceDep, runtime: RuntimeDep, service: ConnectorsDep, signed: SignedDep
) -> dict[str, Any]:
    """A bank's consent page (PSD2, read-only): the phone opens `url`; the bank sends it back with a code.
    Signed (op `connector_consent`, target `<id>:start`)."""
    service.spec(connector_id)
    await runtime.autopilot.keys.guard(
        "connector_consent",
        f"{connector_id}:start",
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
    )
    return await service.consent_start(connector_id)


@router.post("/{connector_id}/consent/code", response_model=cs.ConnectorOut)
async def consent_code(
    connector_id: str,
    body: cs.ConsentCode,
    _: DeviceDep,
    runtime: RuntimeDep,
    service: ConnectorsDep,
    signed: SignedDep,
) -> dict[str, Any]:
    """The bank's code after their consent: the session and its accounts. Signed (op `connector_consent`,
    target `<id>:<SHA-256 hex of code>`)."""
    service.spec(connector_id)
    await runtime.autopilot.keys.guard(
        "connector_consent",
        f"{connector_id}:{digest(body.code)}",
        signed.nonce,
        signed.signature,
        signed.key_id,
        device_id=signed.device_id,
    )
    return await service.consent_code(connector_id, body.code, body.state)


@health.post("/summary", response_model=cs.HealthSummaryAck)
async def health_summary(
    body: health_days.DaySummary, _: DeviceDep, service: ConnectorsDep
) -> dict[str, Any]:
    """The phone's daily summary from Apple Health (derived numbers only). Any other field (a raw
    sample, a medication's name, cycle data, a place) is refused (400). Off: 409 `connector_off`, nothing
    kept. The same day sent again replaces it."""
    return await service.health_summary_in(body)


@obligations.get("", response_model=cs.ObligationsOut)
async def list_obligations(
    _: DeviceDep,
    runtime: RuntimeDep,
    service: ConnectorsDep,
    window_days: Annotated[
        int, Query(ge=1, le=400, description="Due from today to this many days ahead")
    ] = 90,
) -> dict[str, Any]:
    """The admin radar: what is due in the window (overdue ones of the last 60 days too); flagged messages
    counted and listed apart, never tracked."""
    _exists(runtime, "radar", "ade", "bank")
    out = await service.obligations(window_days, runtime.owner.tag)
    return out | {"flagged_recent": await service.flagged()}


# --- the user's own server, where Google comes back (no auth: the browser has no Pisa session) ----------

callback = APIRouter(tags=["connectors"], include_in_schema=False)

_PAGE = {
    "en": {
        "connected": ("Google connected", "Pisa can read your mail and calendar now. Go back to Pisa."),
        "confirm": ("One more step", "Go back to Pisa and confirm the Google account it shows is yours."),
        "error": ("Google not connected", "Something went wrong ({reason}). Go back to Pisa and try again."),
        "button": "Return to Pisa",
    },
    "it": {
        "connected": ("Google collegato", "Pisa ora legge la tua posta e il tuo calendario. Torna a Pisa."),
        "confirm": ("Un ultimo passo", "Torna a Pisa e conferma che l'account Google che mostra è il tuo."),
        "error": ("Google non collegato", "Qualcosa è andato storto ({reason}). Torna a Pisa e riprova."),
        "button": "Torna a Pisa",
    },
}


@callback.get("/oauth/google/callback")
async def google_callback(
    runtime: RuntimeDep,
    state: Annotated[str, Query(max_length=200)] = "",
    code: Annotated[str | None, Query(max_length=2000)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> Response:
    """Google's redirect after the consent page: the state checked (once, ten minutes), the code exchanged on
    this server, then a small page that sends the browser back to the app. No code, token or account in
    any URL or log."""
    _exists(runtime, "google")
    status, reason, lang = await runtime.google.finish(state, code, error)
    words = _PAGE["it" if lang.startswith("it") else "en"]
    title, body = words[status]
    query = {"status": status} | ({"reason": reason} if reason else {})
    target = f"pisa://google-connected?{urlencode(query)}"
    safe_body = body.format(reason=reason or "")
    page = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="refresh" content="0; url={target}"><title>{title}</title></head>'
        f'<body style="font-family: system-ui; margin: 2rem"><h1>{title}</h1><p>{safe_body}</p>'
        f'<p><a href="{target}">{words["button"]}</a></p></body></html>'
    )
    return Response(
        page,
        status_code=400 if status == "error" else 200,
        media_type="text/html",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
