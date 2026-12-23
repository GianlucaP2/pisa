"""The wire protocol versions this server speaks, in one place: discovery (`GET /v1/server`), `/v2/live`'s
welcome, the talk data channel and the AG-UI and A2UI frames all read them here. No I/O."""

# the device contract: its latest minor (2.1 adds `pisa.voice.talk.text`; 2.2 `pisa.app`; 2.3 the phone's own
# maps (gone in 2.12) and `pisa.notify`; 2.4 `pisa.presence` without `event`, a talk's `mcpApps`; 2.5 an
# `epoch` on the `pisa.notify` frames; 2.6 `docsUrl` in discovery, the signed ops `google_ai_tier` and
# `ai_slot`, and the notices routes; 2.7 the task-proposals routes, `conversation.budget_guard` and the signed
# ops `voice_budget_guard` (any change of it is signed) and `ai_caps_raise` (a raised AI cap is signed),
# Google's own approval prompts for the background reads (`GET /v1/connectors/google/prompts`, `POST
# /v1/connectors/google/prompts/{id}`) and a draft's `gmail_url`; 2.8 the `draft_ref` and `gmail_url` of an
# email approval (and `draftRef`, `gmailUrl` in its interrupt's metadata), and the features
# `approvals.draft_link`, `tasks.proposals` and `google.prompts`; and one yes, then act (`approvals.one_yes`):
# an approval's `end_state`, `failure_code`, `retry_available` and `latched`, `POST /v1/approvals/{id}/retry`,
# and the `pisa.approval.state` states `handed_over` and `signature_needed` with `failureCode`, `retry` and
# `required`; each additive, bar the signatures). A 2.3 client is served 2.3 whichever of its extensions this
# server grants: the welcome's `extensions` and the discovery's features say which (`notify.local` with
# `pisa.notify`); 2.9 (perception, additive): `GET` and `POST /v1/perception`, `GET
# /v1/perception/maybe_late`, `GET /v1/questions`, `POST /v1/questions/{id}/answer` and `/undo`, the signed
# ops `perception_on`, `perception_off` and `perception_answer`, the erase family `perception`, and the
# features `perception` and `perception.cards`; 2.10 (additive): questions and maybe-late lines carry real
# content, the `applied` card kind, the signed undo (`pisa-undo/1`), the key promotion setting, the perception
# export, the texts digest, the phone-keys list; 2.11 (additive): `GET /v1/conversations` and its turns with
# what each turn showed, `GET /v1/app/config`, the place sheet's Google fields, the turn error codes the app
# localises, and the named show-ack refusal codes; 2.12: the past-days read of perception, its own signed act
# (`POST /v1/perception/backfill`, `/stop`, `GET /v1/perception/backfill-preview`), `GET
# /v1/perception/matters`, a Google place's `pisa.directions` with a `url` and no coordinates, no Apple place
# data in the API; and, not additive, the phone's own maps removed (three frames, an extension, a feature);
# 2.13 (additive): a places card's `pick` (the one place pisa recommends in that answer, on at most one place)
# and its `findings {object_id}`: a turn that shows places and the findings about them sends one surface, the
# card, which opens the findings (the sheet goes `quiet`, kept, not a second surface); the same two on the
# contract-2 surface's `pisa` block. A client below 2.13 gets neither, and the two surfaces as before. Also
# 2.13: spaces (the `pisa.space` extension and `pisa.space.changed`, the `space` ask source and object kind,
# the v1 `space.changed` and `space.ask`, the spaces routes) and a space's new events on one card (the
# `calendar_create_batch` approval kind, `ApprovalDetail.events`); 2.14 (additive): a findings surface's
# `pisa.places` (each row about a place, by its Card's component id: `placeId`, `provider`), and a Google
# place's directions card (the client takes no `pisa.directions` frame for it) names the place by pisa's id:
# the v1 card's `place_id`, the surface's `Ref` to it. A client below 2.14 gets neither, as in 2.13. 2.15:
# downloading all their data is a signed act, `POST /v1/data/export {family}` (op `data_export`, target the
# family, class `egress`); not additive for the unsigned `GET /v1/data/export`, which now answers 403
# `biometric_required` to every client, whatever minor it speaks, and never the data. Also 2.15 (additive): a
# night change's `label` (what it changed, in his words); `GET /v1/places/{id}`'s `photo_count`. Not additive:
# an ask about a drawing or a space too soon after the last ends `rate_limited`, one about what is gone
# `not_found` (now also a socket code), no longer `invalid_message`, whatever minor the client speaks. 2.16
# (additive): `GET /v1/drawings/{id}`, a drawing read again by its id as the MCP Apps view (any paired
# device; a pruned one is `not_found`); a space's PDF manifest offers to name its unnamed stops
# (`name_stops`), to a client at 2.16 alone (`X-Pisa-Contract`).
# `negotiated_at_least` is how a route or a frame gates on a minor: the `/v2/live` welcome's `contract` is the
# latest minor the app and this server share (`api/live.negotiate`), `services/session.Negotiated.contract`
CONTRACT = "2.16"
CONTRACTS = (
    "2.0",
    "2.1",
    "2.2",
    "2.3",
    "2.4",
    "2.5",
    "2.6",
    "2.7",
    "2.8",
    "2.9",
    "2.10",
    "2.11",
    "2.12",
    "2.13",
    "2.14",
    "2.15",
    "2.16",
)  # every minor of it this server speaks: an app that lists any of them is served


def _minor(contract: str) -> tuple[int, int]:
    major, _, minor = contract.partition(".")
    return int(major), int(minor)


def negotiated_at_least(negotiated: str, minimum: str) -> bool:
    """Whether the contract a client negotiated (`"2.9"`, `"2.10"`) is `minimum` or later. Compared
    as numbers:
    as text, "2.10" would sort before "2.9"."""
    return _minor(negotiated) >= _minor(minimum)


AGUI = "1.0"  # AG-UI, the run events
A2UI = "1.0"  # A2UI, the surfaces
A2UI_CATALOG_ID = "urn:pisa:a2ui:catalog:core:1"  # the A2UI catalog Pisa composes its surfaces in
# core:2 = core:1 + WeatherSummary: only the weather surface is composed in it, for an app that listed it
A2UI_CATALOG_V2_ID = "urn:pisa:a2ui:catalog:core:2"
A2UI_CATALOG_V4_ID = "urn:pisa:a2ui:catalog:core:4"  # core:2 + GlyphMatrix (core:3 was never listed)
A2UI_CATALOG_IDS = [
    A2UI_CATALOG_ID,
    A2UI_CATALOG_V2_ID,
    A2UI_CATALOG_V4_ID,
]  # every catalog Pisa composes in, in its order
MCP_APPS = "2026-01-26"  # MCP Apps
SUBPROTOCOL = "pisa.v2"  # contract 2's WebSocket subprotocol (`/v2/live` and the talk data channel)

# The gate of `perception.cards` (design D18): while it is closed ("shadow"), the loop, the night, the
# retention and the erase work for a user who opted in, but `GET /v1/questions` and `GET
# /v1/perception/maybe_late` answer empty lists and discovery does not list the feature. It opens in one
# line, by the release's ruling, when the measure's bars are met.
PERCEPTION_CARDS = False
