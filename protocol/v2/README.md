# PISA contract 2 (`protocol/v2`)

The contract every PISA server speaks to the PISA app and to headless clients (D-128, D-129): AG-UI 1.0 for the live
conversation, A2UI 1.0 for Ring 1 surfaces, MCP Apps 2026-01-26 for Ring 2 views, the `pisa.*` extensions, and REST.
The machine-readable contract is `schema/`, `catalog/`, the generated OpenAPI and AsyncAPI documents beside them,
and the conformance kit in `conformance/`. v1 stays beside it in `protocol/` until
D-122 retires it. Apache-2.0: `protocol/LICENSE`, third-party notices in `protocol/NOTICE`.

| Path | What | How it is made |
|---|---|---|
| `schema/pisa-contract-2.schema.json` | frames, hello/welcome, `GET /v1/server`, pairing, every `pisa.*` event, approvals, activity contents, the talk's end and voice enrolment (JSON Schema 2020-12) | **frozen**; `tools/gen_schema.py` |
| `catalog/pisa-core.catalog.v1.json` | the A2UI catalog `urn:pisa:a2ui:catalog:core:1` (24 components) | **frozen**; `tools/gen_catalog.py` |
| `catalog/pisa-core.catalog.v2.json` | the A2UI catalog `urn:pisa:a2ui:catalog:core:2`: core:1 unchanged plus `WeatherSummary` (25 components) | **frozen**; `tools/gen_catalog_v2.py` |
| `catalog/pisa-core.catalog.v4.json` | the A2UI catalog `urn:pisa:a2ui:catalog:core:4`: core:2 plus `GlyphMatrix` (26 components) | `tools/gen_catalog_v4.py` |
| `asyncapi-live.json` | AsyncAPI 3.0 for `/v2/live`; payloads are `$ref`s into the schema | `tools/gen_asyncapi.py` |
| `openapi-v2-delta.json` | OpenAPI 3.1: the REST endpoints contract 2 adds or changes (spec §10) | `tools/gen_openapi_delta.py` |
| `examples/server.json`, `examples/server-minimal.json` | a `GET /v1/server` document, and the smallest conformant one (only the safety features) | by hand |
| `vendor/` | AG-UI 1.0 and A2UI 1.0 schemas, unmodified, pinned by sha256 (`vendor/SHA256SUMS`) | copied from upstream |
| `fixtures/` | recorded streams, every AG-UI and `pisa.*` event, the gaps' valid and invalid frames, enrolment channels, approval vectors | `conformance/src/pisa_conformance/reference/` |
| `conformance/` | `pisa-conformance`: the Python kit and CLI both backends run | |
| `swift/` | `PisaAGUI`: the Swift twin (codec, frames, negotiation, discovery, feature gate, approval canonical text, `LiveClient`, enrolment frames). Swift 6, Foundation only, builds on Linux | |

## Frozen

`FROZEN.json` holds the sha256 of the schema (contract `2.12`), of `core:1` and of `core:2`; a test fails if one
changes.
- A **contract minor** (an optional field, a new `pisa.*` event, a feature) bumps `x-pisa-contract` in the
  generator, regenerates, and records the new digest in `FROZEN.json`, keeping the old one in `history`.
- A **catalog** never changes: a new component is a new catalog (`core:2`, a superset) beside `core:1`.
- Anything else is a new major (CONTRACT-2 §12).

| File | sha256 |
|---|---|
| `schema/pisa-contract-2.schema.json` (contract 2.8) | `e8db1bc90f4cb317c53e5adde418b12f5dd4b9e4785d9511398562d23590df5a` |
| `catalog/pisa-core.catalog.v1.json` (`core:1`) | `c464833c2aa3184107e042071c0ddf477b7ef809d4d53d41488fd79f39e272cc` |
| `catalog/pisa-core.catalog.v2.json` (`core:2`) | `04e29e9cd681b0187de5a13ce83bf212d3a6a3cca94f01ea0b516f1e215fb465` |

## Catalog core:2: WeatherSummary

`urn:pisa:a2ui:catalog:core:2` is `core:1` with every component unchanged (`PlaceSummary` included) plus one,
`WeatherSummary`: the forecast the turn's `get_weather` read, for one place and one day. A server composes a surface
in `core:2` only when the app's hello listed it in `a2ui."1.0".supportedCatalogIds` and the welcome picked it.
An app that lists only `core:1` gets the forecast in Pisa's words. Discovery (`GET /v1/server`) lists all
supported catalogs. Over `POST /v2/runs` surfaces stay in `core:1`.

| Property | Type | |
|---|---|---|
| `place` | string, 1 to 120 | the place's or city's name ("here" resolves to the city) |
| `date` | `YYYY-MM-DD` | the forecast's day |
| `condition` | string, 1 to 60 | the day's condition in words, in the surface's language ("Light rain", "Pioggia debole") |
| `now` | `{tempC, condition}`, optional | the current hour's forecast; absent for another day |
| `minC`, `maxC` | number, °C | the day's low and high |
| `rainChance` | integer 0 to 100 | the day's chance of precipitation, percent |
| `hourly` | up to 24 `{time, tempC, rainChance, condition}` | in time order: today the next 24 hours from the current one, another day its hours (a 25-hour day keeps the first 24); `time` is RFC 3339 with the place's offset |
| `fallback` | string, 1 to 400 | the text where it can't be drawn: `"Testville, 2026-11-22: Light rain, 8.5 to 15 °C, rain chance 60%"` |

The forecast is Open-Meteo's, in degrees Celsius. No other property is allowed on `now` or an hour. The kit
(`pisa_conformance.validate.surface_errors`, and `server_frame_errors` for a frame) judges a surface's components
by the catalog its `createSurface` names, so a `WeatherSummary` in a `core:1` surface fails.

## Catalog core:4: GlyphMatrix

`urn:pisa:a2ui:catalog:core:4` adds `GlyphMatrix`, a 120-column by 216-row native canvas on iPhone Home. It
replaces the pixel matrix of core:3, which no released app ever listed: there is no core:3 any more (a hello that
lists it is negotiated down to what pisa speaks). core:1 and core:2 are unchanged. The app must negotiate
`core:4` in its live hello before the model can call `show_glyph_matrix` in a text or voice turn (limits: 16
frames, 30 s, 256 KiB).

One tool call sends one complete program in an `a2ui-surface` snapshot with a `glyph-matrix:<UUID>` surface
ID and `replace: true`: a later snapshot starts its own program and replaces the one displayed. The origin is
top left. A run lays text from `(x, y)`, one Unicode extended grapheme cluster per column. An ASCII space
advances without drawing. Text may contain up to 256 Unicode scalars per run, and the run must fit on its row.
A tracked cell addresses one coordinate and carries an ID for matching the mark across frames. Draw
runs first, then cells. Later marks in the same layer replace earlier marks at the same coordinate.
An optional background stays fixed behind every frame. A foreground mark with zero brightness is invisible
and leaves the background visible. Omitted run and cell lists are empty.

Each program contains 1 to 16 complete frames. A frame's phase is `thinking`, `forming`, or `ready`.
`step` applies a frame immediately and holds it for that frame's duration plus hold. `glide` and `curve`
interpolate matching tracked IDs to the target frame over its duration, then hold. Playback starts from
the image last drawn. Each duration and optional hold lasts 0 to 5,000 ms, and combined playback is at most
30 seconds. The final frame remains until cleared or replaced. Reduce Motion applies every frame as a step.
An empty frame with no background clears the canvas. A mark's brightness is 0 to 1 and its optional scale is
0.25 to 4, default 1. Custom glyphs map unique visible graphemes to equal-width binary bitmaps up to 12x12.
A symbol is one visible grapheme with at most 32 Unicode scalars. Tracking IDs are nonblank, up to 64 Unicode
scalars and unique within each frame. Canonically equivalent Unicode symbols and IDs count as the same symbol or
ID. All text is single-line. The compact UTF-8 component may occupy at most 256 KiB. Bounds depending on
Unicode segmentation or more than one field are checked by the provider and renderer in addition to the
catalog schema.

The `summary` is the accessible label and text fallback. pisa sends public status and results, including
labeled schematics.

What pisa guarantees, on the live socket and on the talk's data channel alike:

- Drawing happens within a turn only: the snapshot rides the turn's own run, never a run of its own.
- Nothing is drawn from a turn that read outside text (an email, a page, an invite's title): the tool is
  refused before it runs, whatever it was asked to draw. The summary and every word on the canvas (each run,
  cell and custom glyph, the background too) are also checked, and a link that is not the user's own or words
  quoted from outside text are never drawn.
- The drawing's arguments stay out of the saved conversation history and out of every log.
- The server keeps no copy: the frame stays on the phone until pisa draws again or the user clears it. (A live
  session holds its recent frames in memory for a resume after a dropped connection, like every other frame;
  nothing is written to disk or to the database.)
- The talk's data channel carries one message of at most 64 KiB (RFC 8841's default `max-message-size`, and the
  value pisa's own peer advertises). A program whose whole frame would not fit is never cut: the model is told
  to simplify it and nothing is drawn. The live socket carries the full 256 KiB.

## Contract 2.2: the app's own screens (`pisa.app`)

Additive over 2.1 (a client of 2.0 or 2.1 is served its own; discovery says `["2.0", "2.1", "2.2"]`):

| Addition | Where | |
|---|---|---|
| extension `pisa.app` (major 1) | `x-pisa-extensions`, the hello | gates the two server events below |
| `pisa.app.open` `{actionId, target, id?}` | server CUSTOM, in the turn's run | open one of the app's own screens: `target` `tab` (`id` `pisa`, `oggi`, `impostazioni`), `riepilogo`, `task` (`id`: its uuid), `ai_privacy`, `riepilogo_refresh`; `id` required for `tab` and `task` |
| `pisa.app.result` `{actionId, ok, reason?}` | client custom | the app's report, at once; `reason` `unsupported`, `not_found`, `not_now`, `error`. No report within about 3 s: Pisa says "not confirmed" |
| `pisa.app.changed` `{views, at}` | server CUSTOM, on the notices thread | the tasks or the agenda changed: read again `riepilogo` (`GET /v1/briefings/latest`), `plan`, `tasks`, `agenda`; ids only, at most about once a second |
| `$defs/AppMap`, `TurnProps.app` | `forwardedProps.pisa.app` | the app's screen map with each run: `version`, `build?`, `tabs` (1-6 `{id, title}`), `current`, `cards` (0-12 ids), `settings` (0-16 titles); ids `^[a-z][a-z0-9_]{0,31}$`, titles 1-40 characters without control characters. Untrusted data for the server: it never changes tools or rules |
| approval kind `setting_change` | `ApprovalInterrupt.metadata.pisa.kind` | one of Pisa's server settings (the briefing's rules, the reminders' lead times), made only on the user's yes, with Undo for 24 hours |

Features in discovery: `app.actions` and `briefing.view` (version 1). Fixtures: `fixtures/gaps/{valid,invalid}/app_*`;
the kit's `test_app_actions_and_the_screen_map_are_additive_in_contract_2_2`.

## Contract 2.3: local notifications (`pisa.notify`)

Additive over 2.2 (a client of 2.0, 2.1 or 2.2 is served its own). Client guide: `docs-site/build-a-client/notify.md`.
2.3 also added the phone's own maps; 2.12 removed them (below).

| Addition | Where | |
|---|---|---|
| extension `pisa.notify` (major 1) | `x-pisa-extensions`, the hello | the client lists it to get the events below; the welcome grants it |
| `pisa.notify.schedule` `{revision, items}` | server CUSTOM, on the notices thread | 1-50 `$defs/NotifyItem` `{id, fireAt, title, body?, kind, deepLink?}`: `kind` `reminder`, `task`, `calendar`, `leave`; `title` 1-80, `body` 1-200 (lock-screen text, kept minimal) |
| `pisa.notify.cancel` `{revision, ids}` | server CUSTOM, on the notices thread | 1-50 ids |
| `pisa.notify.regions` `{revision, regions}` | server CUSTOM, on the notices thread | the whole set, 0-20 `$defs/NotifyRegion` `{id, lat, lon, radiusMeters, title, on, deepLink?}`: `radiusMeters` 100-5000, `on` `enter` or `exit` |
| `pisa.notify.ack` `{revision, scheduled, failed}` | client custom | ids applied (0-50) and `{id, reason}` failures (0-50): `denied`, `limit`, `past`, `invalid`, `unsupported`, `error` |

`revision` is one counter per device shared by the three `pisa.notify.*` frames; the phone applies a frame only
above the last revision it applied (contract 2.5: unless the frame's optional `epoch` changed, which resets it). Ids are 1-64 of `[A-Za-z0-9_-]`. `deepLink` is one of `pisa://chat`,
`pisa://riepilogo`, `pisa://task/<uuid>`, `pisa://reminder/<uuid>` and nothing else. What the phone sends back
(an ack) is untrusted input to the server: bounded, closed (no other property), quarantined as
outside text; no coordinate goes into a log on either side. Patterns that end in `$` also refuse a trailing
newline (`not: {pattern: "\\n"}`), since some regex engines let `$` match before one.

Features in discovery: `notify.local` (version 1), listed by a server that serves it. Fixtures:
`fixtures/gaps/{valid,invalid}/notify_*`, the server events in `fixtures/events/pisa_server_events.jsonl`;
the kit's `test_local_notifications_are_additive_in_contract_2_3`.

## Contract 2.4: a presence with no event, a talk's MCP Apps

Additive over 2.3 (a client of 2.0 to 2.3 is served its own; every 2.3 frame stays valid).

| Addition | Where | |
|---|---|---|
| `pisa.presence`'s `event` is optional | client custom (`$defs/c_pisa_presence`) | a change with no event of its own (a route change: CarPlay, AirPods out; a lock) sends `state` alone. The server keeps the state; the app, glasses, earbuds and companion fields change only with an event, and only an event starts a briefing. Still closed: no other property, `event` from its set |
| `mcpApps` on `POST /v1/talk/sessions` | REST (`protocol/openapi.json`, `TalkMcpApps`) | `{protocolVersions, mimeTypes, bundledLibraries?}`, the live hello's shape: the MCP Apps the phone renders in that talk. A talk's channel takes no hello, so this is where the phone declares them. Fail closed: without it (or without Pisa's version and `text/html;profile=mcp-app`), a drawing in the talk comes as a ring-1 note card (its title and summary), never as an `mcp-apps` view |

Fixture: `fixtures/gaps/valid/presence_state_only.json`; the kit's
`test_a_presence_with_no_event_is_valid_in_contract_2_4`.

## Contract 2.5: an epoch on the notify frames

Additive over 2.4 (a client of 2.0 to 2.4 is served its own; every 2.3 and 2.4 frame stays valid).

| Addition | Where | |
|---|---|---|
| `epoch` (optional) on `pisa.notify.schedule`, `.cancel` and `.regions` | server CUSTOM (`$defs/s_pisa_notify_*`) | an opaque string of 1-64 of `[A-Za-z0-9_-]`, the same on every frame until the server's notify state is restored or reset. When it differs from the epoch the phone last saw, the phone resets its last applied revision (to 0) and applies the frame. A frame with no epoch leaves the phone as it was |

Fixtures: `fixtures/gaps/valid/notify_cancel_epoch.json`, `fixtures/gaps/invalid/notify_epoch_free_text.json`; the
kit's `test_the_notify_frames_may_carry_an_epoch_in_contract_2_5`.

2.5 also adds three REST routes (`protocol/openapi.json`, tag `owner`, a session token and no signature; no
frame, schema or catalog changes, so `FROZEN.json` is as it was): `GET /v1/owner/aliases` (`state`: `pending`,
the default, `confirmed` or `all`) lists the addresses Pisa saw the user write from, `POST
/v1/owner/aliases/{address}/confirm` says one is theirs, `POST /v1/owner/aliases/{address}/forget` says it is
not. Bodies: `OwnerAliases` and `OwnerAlias`. Guide: `docs-site/build-a-client/owner.md`.

## Contract 2.6: docs address, signed Google tier and slot, notices

Additive over 2.5 (a client of 2.0 to 2.5 is served its own; every 2.5 frame and document stays valid), with two
named tightenings of REST routes a 2.5 client could call unsigned (below). This section is the 2.6 changelog:
each later task of the 2.6 minor appends its own rows here, and nothing in it is final until the minor ships.

| Addition | Where | |
|---|---|---|
| `docsUrl` (optional) | `$defs/ServerDiscovery` | an https address of at most 200 characters, present only when the operator set one (`PISA_DOCS_URL`). A client shows its help link only when it is there |
| `ApprovalErrorCode`'s text | `$defs/ApprovalErrorCode` | `biometric_required` is "a valid device-key signature (Face ID in the PISA app)". The wire is as it was |
| `PUT /v1/ai/google-tier`, `GET /v1/ai/google-tier` | REST, tag `ai` | the Google AI tier as a declaration; the feature `ai.google_tier`. **Tightening:** `PATCH /v1/settings` refuses `google_ai_tier` (400 `validation_failed`) |
| signed device op `google_ai_tier` | `POST /v1/phone/challenge` | target the new tier; a change **to** `free_eea_own_use` (from any tier, `paid` included) or to `paid` from a lower tier is signed, always; a change to `free` or `unknown` is not. Who declared it and when is recorded and read back as `declared` |
| signed device op `ai_slot` | `POST /v1/phone/challenge` | `PUT /v1/ai/slots/{id}`, target `<slot id>:<SHA-256 hex of the body as sent>`. **Tightening:** unsigned once the server holds a Face ID key is 403 `biometric_required` |
| `GET /v1/notices`, `DELETE /v1/notices/{id}` | REST, tag `notices` | what waits to reach the user, and cancelling it; the feature `notices`. New code `notice_delivered` (409) |
| `secrets_key_missing` (409) | REST error | a route that seals a secret on a server with `PISA_SECRETS_KEY` unset (was 500 `internal`) |
| `tier` on the `ai.google` entry | `GET /v1/connections` | `{value, declared}`, so the screen needs no second call |
| `GET /v1/forse`, `GET /v1/forse/{id}`, `POST /v1/forse/{id}/answer`, `POST /v1/forse/{id}/undo`, `DELETE /v1/forse/rules/{id}` | REST, tag `forse` | the Forse lane: what Pisa is not sure enough of to act on, with four answers (`yes`, `no` with a reason code, `not_now`, `always_sender`), an undo for 24 hours, and the sender rule; the feature `forse`. New code `forse_decided` (409; `decided.action` and `decided.at` in the body). Not signed |
| `GET /v1/items/{id}/evidence?chunks=…` | REST, tag `forse` | the item and only the chunks an evidence cites; after the 30 days `available` is false and every `text` is null; the feature `evidence`. `GET /v1/tasks/{id}/evidence` answers the evidence of a task |
| `tier`, `ai`, `storyline`, `evidence_count` on `Task` | `GET /v1/tasks` and the others | optional, with defaults: the lane it came through (`act`, `owner`, or null), the AI marker, the storyline it serves, how many evidence rows it has |
| `GET /v1/storylines`, `GET /v1/storylines/{id}` | REST, tag `storylines` | the storylines Pisa follows, read only; the feature `storylines` |
| `forse` and `storylines` views | `$defs/s_pisa_app_changed` | `pisa.app.changed.views` names up to six views (it named four) |
| a vector where only the kind differs | `fixtures/approval_vectors.json`, `digestBindsKind` | the digest binds the kind; no wire change |
| `field_provenance`, `via`, `plan_id`, `after_outside` (all required) | `GET /v1/approvals/{id}` (`ApprovalDetail` in `protocol/openapi.json`) | where each field of the approval's `payload` came from, by its payload path: `{origin, label, items, spans}` with `origin` one of `owner`, `pisa`, `records`, `thread`, `outside`, `derived`, `system`. `via` says whether the conversation (`chat`) or a program Pisa wrote for one request (`code`, with its `plan_id`) made it; `after_outside` says the card was prepared after outside text. Display data written once by the server: **not in the digest** (`pisa-approval-digest/2` is as it was), no new error code. A client must not offer Approve on a `to`, `cc`, `attachments`, `event_id` or `calendar_id` whose origin is `outside` or `derived`, or on an origin it does not know |

Fixtures: `fixtures/device_ops/google_ai_tier.json` and `ai_slot.json`, `fixtures/discovery/valid/docs_url.json`
and `invalid/docs_url_not_https.json`; the kit's `test_the_discovery_may_carry_a_docs_url_in_contract_2_6` and
`test_the_digest_binds_the_kind`. The pairing vectors' relay 404 row now says `log` (the PISA relay never answers
404; only 410 deletes a registration).

## Contract 2.7: task proposals, the voice budget guard, two more signed ops, Google's prompts

Additive over 2.6 (a client of 2.0 to 2.6 is served its own), with one tightening of a REST route a 2.6 client could
call unsigned (below). The schema changes only in its version; the frames, the catalogs and the discovery are as
they were.

| Addition | Where | |
|---|---|---|
| `GET /v1/task-proposals`, `POST /v1/task-proposals/{id}/accept` | REST, tag `forse` | the tasks Pisa proposes on a storyline's card, and accepting one; not signed |
| `conversation.budget_guard` (`on` or `off`) | `GET`/`PATCH /v1/settings` | whether natural voice on a paid talker may stop at half a cap. Free Gemini voice is never stopped by it |
| signed device op `voice_budget_guard` | `POST /v1/phone/challenge` | target the new value, `on` or `off`. **Tightening:** any change of `conversation.budget_guard`, either way, is signed, always (a fresh install too: with no device key it is refused); a PATCH that leaves it as it is needs no signature |
| signed device op `ai_caps_raise` | `POST /v1/phone/challenge` | `PUT /v1/ai/caps`, target `<daily>:<monthly>`, the new caps in euros with two decimals (`1.50:20.00`). **Tightening:** raising either cap is signed, always; lowering both is not |
| `GET /v1/connectors/google/prompts`, `POST /v1/connectors/google/prompts/{id}` | REST, tag `connectors` | Google's own approval prompts for the background reads over its Workspace MCP servers, and the user's answer to one (once, saved or no); not signed |
| `gmail_url` on a draft (`DraftItem`) | REST | where the user opens the draft in Gmail, when Pisa can't send it |
| signed device op `google_saved_approval` | `POST /v1/phone/challenge` | `POST /v1/connectors/google/prompts/{id}` with choice `saved`, target `<product>:<prompt id>` (`gmail:5b0e…`). Signed, always (a fresh install too), never from the watch; `saved` is offered only for a background read. `once` and `no` are unsigned |

Fixtures: `fixtures/device_ops/voice_budget_guard.json`, `ai_caps_raise.json` and `google_saved_approval.json`.

## Contract 2.8: the draft link, four feature ids, one yes then act

Additive over 2.7 (a client of 2.0 to 2.7 is served its own).

| Addition | Where | |
|---|---|---|
| `draft_ref`, `gmail_url` on an approval (`Approval`, `ApprovalDetail`) | REST: `GET /v1/approvals`, `GET /v1/approvals/{id}` | an email approval's draft (the draft's `id`, for `GET /v1/drafts/{id}`) and where it opens in Gmail; both null for every other approval, while no draft exists, and when the draft's link is not stored (`gmail_url`) |
| `draftRef`, `gmailUrl` in the approval interrupt's `metadata.pisa` | `/v2/live`, `ApprovalInterrupt` | the same two values, present only for an email approval that has a draft (`gmailUrl` only when one is stored); **not in the digest** |
| features `approvals.draft_link`, `tasks.proposals`, `google.prompts` (all version 1) | discovery, `/v2/live` welcome | the three above; `google.prompts` is listed only while Google is on. See `../FEATURES.md` |
| `pisa.approval.state`: states `handed_over` and `signature_needed`; optional `failureCode` (`not_done`, `auth`, `changed`, `outcome_unknown`), `retry` (boolean), `required` (`device`, `presence`, `biometric`) | `/v2/live`, the approval's thread | one yes, then act: how an approved action ended (with `failed`, its code and whether its one Retry is offered), and a yes said to pisa that needs a signature now (`required`: the key's kind; the app opens the signing sheet at once) |
| `end_state`, `failure_code`, `retry_available`, `latched` on an approval; `POST /v1/approvals/{id}/retry` | REST: `GET /v1/approvals*`, the retry route | the same ends; the one Retry with the yes already given; the latch (a second ask for the same action gets this approval) |
| feature `approvals.one_yes` (version 1) | discovery, `/v2/live` welcome | the two rows above. See `../FEATURES.md` and `docs-site/build-a-client/approvals.md` |

## Contract 2.12: a Google place's directions are its link; the phone's own maps removed

Over 2.11 (2.9 to 2.11 changed REST only: `protocol/openapi.json`). The schema's `x-pisa-contract` is `2.12`.

| Change | Where | |
|---|---|---|
| `pisa.directions.url` (optional) | server CUSTOM | a Google place's Google Maps link (by its place_id, `https://www.google.com/maps/...`), opened in Google Maps. Google's terms keep its coordinates off any other map, so a frame has `lat` and `lon` or `url`: never both, never neither. Sent only to a client at 2.12 or later; an older one gets the place's card with the link |
| removed: the extension `pisa.maps`, the events `pisa.maps.search`, `pisa.maps.eta` and `pisa.maps.result`, `$defs/MapsPlace`, `$defs/MapsEta`, the feature `maps.phone` | schema, discovery, the welcome | not additive. Apple's terms: the phone's MapKit answers are Apple Map Data, which never reaches the server. The welcome never grants `pisa.maps`; a `pisa.maps.result` an older app still sends is dropped quietly (logged by its kind), never an error |
| a place's `provider` (`google`, `osm` or `user`) | REST: the card's `sources.search` (never null), each `GET /v1/places/search` row; v1 frames: each place of `places` and `card`, each `compare` row (optional) | the map a place may be shown on: `google` (it has a Google id: Google's map and link only), `osm` (OpenStreetMap's), `user` (a place no provider found: the owner's own). A frame from an older server has none: the app applies Google's rule |

Fixtures: `fixtures/gaps/{valid,invalid}/directions_*` (gap `directions.url`); the kit's
`test_the_phone_s_maps_are_gone_and_a_google_place_s_directions_are_its_link_in_contract_2_12`.

## Contract 2.13: a places card's pick, and one surface for places and their findings

Over 2.12, additive. The schema's `x-pisa-contract` is `2.13`.

| Change | Where | |
|---|---|---|
| `pisa.pick` (optional, a placeId) on a places surface | `/v2/live`, `$defs/A2UISurfaceActivity` | the one place pisa recommends in this answer (the model's own pick); absent when it recommends none |
| `pisa.findings {surfaceId}` (optional) on a places surface | `/v2/live`, `$defs/A2UISurfaceActivity` | a turn that shows places and the findings about them sends one surface in front, the card: the findings go first with focus `quiet` (kept, a tap on them grounded) and the app opens them from the card |
| `pick` (boolean, on at most one place) and `findings {object_id}` | v1 frames: each place of `places` and `card`; the `places` object's data | the same two, for the frame-shaped clients and a turn's kept frames (`GET /v1/conversations/{id}/turns`) |

Only to a client at 2.13 or later. An older one gets neither, and the turn's two surfaces as in 2.12 (the card
offered, the findings in front). Fixtures: `fixtures/gaps/{valid,invalid}/places_*` (gap `places.pick`); v1
`fixtures/valid/present_places_pick_findings.json`, `fixtures/invalid/present_places_*`.

## Regenerate and check

```sh
python3 protocol/v2/tools/generate.py           # schema, catalog, AsyncAPI, OpenAPI delta
python3 protocol/v2/tools/generate.py --check   # what CI runs: fails on drift
cd protocol/v2/conformance && pip install -e '.[test]' && python -m pytest -q
swift test --package-path protocol/v2/swift
```

CI: `.github/workflows/protocol-v2.yml` (GitHub-hosted `ubuntu-latest`), on every pull request or push that touches
`protocol/`.

## For a backend

Install the kit from a path or from git (pinned by sha) and run it: `conformance/README.md`.

For the app: SwiftPM resolves a git package only at a repository's root, so until `protocol/` has its own repository
(D-128 §2) the app depends on `PisaAGUI` by local path, `.package(path: "<checkout>/protocol/v2/swift")`, as
`prototypes/contract-2/renderer-swift` does.
