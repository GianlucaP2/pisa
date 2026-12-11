# Configuration

Pisa reads its settings from environment variables, or from a `.env` file beside it (`deploy/.env` with docker
compose). [`.env.example`](../.env.example) lists them all with a comment each; this page is the reference.
Pisa refuses to start on a value it can't use and names the variable.

## Settings

Read once at start (`core/pisa/settings.py`). Change one, then `docker compose up -d` again.

| Variable | Default | What it does |
|---|---|---|
| `PISA_TIMEZONE` | none: required | Your home time zone, an IANA name (`Europe/London`). While you travel Pisa follows the time zone your client reports. |
| `PISA_LANGUAGE` | `en` | The language Pisa speaks and writes by default: `en` or `it`. A turn in the other language is answered in it; a language set from a client (`PATCH /v1/settings`) wins once made. |
| `PISA_COUNTRY` | empty | Your country, ISO 3166-1 alpha-2 (`GB`, `US`, `IT`). The default region of phone numbers written without `+`, and the switch for features made for one country (with `IT`: public transport and weather feeds, certified email, the tax calendar). Empty: none of them. |
| `PISA_ENV` | `dev` | `dev`, `test` or `prod`. In `prod`, `PISA_SECRETS_KEY` is required. `.env.example` sets `prod`. |
| `PISA_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`. The commands you run and read (`pisa setup`, `pair`, `secrets`, `doctor`, `models`, `catalog`, `consent`) log to stderr, warnings and up only (everything at `debug`). No level logs user data, `debug` included: never your words, Pisa's replies, titles, notes, names, places or addresses; only ids, counts, lengths, kinds and error codes. At `debug`, failures are logged with their traceback (frames and the error's class, never its message), and other libraries stay at `info`. |
| `PISA_TRUSTED_PROXIES` | empty | Comma-separated addresses or CIDRs whose `X-Forwarded-For` Pisa believes. Empty: the client is the TCP peer. See [HTTPS](self-hosting.md#3-https). |
| `PISA_CATALOG_DIRS` | empty | Comma-separated directories, each laid out like Pisa's own catalog (`playbooks/`, `sources/`, `skills/`, `locales/`, `parties.toml`), loaded after the built-in one in the order given. Empty: the built-in catalog alone. A bad package stops Pisa at start-up with every problem listed. Your carriers' mail domains go in `parties.toml` ([below](#your-carriers-partiestoml)). |
| `PISA_DATABASE_URL` | `postgresql://pisa_app@localhost:5432/pisa` | The app role's connection (read/write, no DDL). Docker compose builds it from `PISA_APP_PASSWORD`. |
| `PISA_MIGRATE_DATABASE_URL` | empty | The migration role's connection (DDL), used by `pisa migrate` only. |
| `PISA_DBOS_DATABASE_URL` | empty | The worker's scheduling database (`pisa_dbos`), used by `pisa worker` only. |
| `PISA_SECRETS_KEY` | empty | A Fernet key (44 characters) that encrypts provider keys and tokens at rest. Without it provider keys can't be stored and pairing codes are kept in plaintext for their 10 minutes (`pisa doctor` warns). |
| `PISA_API_HOST` | `127.0.0.1` | Where the API listens. Docker compose sets it. |
| `PISA_API_PORT` | `8000` | The API's port. |
| `PISA_API_TLS_CERT` | empty | The API serves HTTPS itself with this certificate (a PEM file's path), with `PISA_API_TLS_KEY`. Docker compose's `local` mode sets both to the pair `pisa init` makes in `deploy/tls/`. Both empty: plain http, for a TLS proxy in front. |
| `PISA_API_TLS_KEY` | empty | That certificate's private key (a PEM file's path, readable by the API's user only). |
| `PISA_APNS_TEAM_ID` | empty | The Apple Developer team id (10 capitals and digits) of the pisa app, which is its App ID's first half: copy the App ID from the pisa app (Settings), or give it to `pisa init` as `--app-id`. It has three uses: App Attest (the App ID below), direct push, and the Apple Maps key, which is signed with the same team, so the app and the Maps key must come from the same team. See [Notifications](notifications.md) and [Places and web search](places-and-web.md). |
| `PISA_APNS_TOPIC` | empty | The app's bundle id alone (e.g. `com.example.pisa`, without the team id in front): the App ID's second half, for App Attest and for direct push. |
| `PISA_APP_ATTEST_ENV` | `production` | The App Attest environment of the iOS app's signing keys (contract 2.8): `production` for an App Store or TestFlight build, `development` for one run from Xcode. The App ID is `PISA_APNS_TEAM_ID.PISA_APNS_TOPIC`; with either unset, no key is attested and every phone key is a device key. `pisa init` sets all three (`--app-id`, `--app-attest-env`) and `pisa doctor` checks them. |
| `PISA_PUSH_RELAY_URL` | empty | The push relay's https origin, for relay push. Empty: relay mode is off. |
| `PISA_EXPERIMENTAL` | empty | The experimental features to turn on, by id, comma-separated (`garmin,bank`), or `all`. Empty: only the supported features, which is everything built; the stubs and the integrations never built or never used (Garmin, Polar, Withings, the banks, the tax drawer, the admin radar, the xAI talker) are hidden (their connectors, routes and setup questions). See [Experimental features](experimental.md). The ids are in `core/pisa/domain/experimental.py`, the reasons in `docs/pisa/SUPPORT-MATRIX.md`. An unknown id is ignored with a warning in the log. Discovery (`GET /v1/server`) lists each one that is on as `experimental.<id>`. |
| `PISA_GOOGLE_TRANSPORT` | `mcp` | How pisa reaches Google's mail and calendar: `mcp` (Google's Workspace MCP servers, which Google requires of AI agents from 1 February 2027) or `rest` (the Gmail and Calendar APIs, removed after 1 February 2027). `mcp` needs an OAuth client marked "Use this client for an AI-powered agent", so every Google connection is made again. Over `mcp` mail is read every 10 minutes (the servers allow 5,000 requests a day per project and product), and a mail deleted in Gmail can stay in pisa up to a day. Over `mcp` a send goes through the draft: your yes in pisa, then Google's own approval prompt, which you answer in pisa every time (decline it and the draft stays in Gmail for you to send). Google may also ask you to allow pisa's background reads: the sync pauses until you answer, and an approval you save lasts 90 days (pisa reminds you 7 days before). Saving is offered only for a read, never for a send or a change, and is signed by a key the signing policy accepts ([Pairing](pairing.md#signed-operations)). |
| `PISA_GOOGLE_RAW_MAX_MB` | `10` | Over `mcp`, the largest mail Pisa fetches whole, in MB (1 to 25). Pisa fetches a whole mail only for the one mail a task points at, to read its attachment; a larger one is refused, and you open it in Gmail. The sync never downloads attachments. |
| `PISA_REVIEW_MODE` | `false` | App Store review mode: a demo server for Apple's reviewer, with synthetic data only. On (`1`): a few invented tasks are seeded into a database that has none (once), `pisa pair --review` makes a code valid 30 days that pairs up to 3 devices without the 6-digit check, and every connector and outbound write is off whatever `PISA_EXPERIMENTAL` says (no mail, no calendar, no push relay, no web or places provider; only your AI provider and the weather). The app can't change the AI keys or add a model server. Discovery lists the feature `review_mode`. Never on a server with anyone's real data. See [For App Store reviewers](app-review.md). |
| `PISA_DOCS_URL` | empty | Where this server's documentation is: an https address of at most 200 characters. Discovery (`GET /v1/server`) carries it as `docsUrl`, and a client shows its help link only when it is there. Empty: none. |
| `PISA_ADDRESSES` | empty | How clients reach the server, shown in the pairing QR: comma-separated `https://` URLs and `relay://<host>/<handle>` addresses, at most 6. |
| `PISA_DEVICE_IDLE_DAYS` | `30` | A client that is not a phone or a watch (a computer, `pisa client`) and was not seen for this many days is signed out at its next session and pairs again; never the device holding the only key that needs you present. |
| `PISA_TLS_CERT` | empty | The TLS certificate clients pin, or its public key (its key must stay the same: [the pin](self-hosting.md#the-pin-read-this-before-you-choose)): a PEM file's path (docker compose: `/etc/pisa/tls/<file>`, from `deploy/tls/`) or the PEM itself (`\n` for its line breaks). Empty: QR pairing is off. |
| `PISA_TLS_PIN_FROM` | empty | Without `PISA_TLS_CERT`: the TLS proxy to read the certificate from, `host:port` (docker compose's `caddy` mode: `caddy:443`). Pisa pins the leaf certificate it presents for the first `https://` address in `PISA_ADDRESSES`, and only after WebPKI verification (the system's roots and the host name); read again every 10 minutes. |
| `PISA_TLS_NEXT_KEY` | empty | The next TLS key, the same way, announced to paired clients before a rotation. |
| `PISA_INSECURE_LOOPBACK_GATEWAY` | `false` | With insecure loopback mode in a container: also answer the container's default gateway, where the host's own loopback connections arrive under rootful Docker on Linux with the port published on `127.0.0.1` only. Not for Docker Desktop, rootless Docker or Podman, where other machines can arrive from the gateway too. Off: only loopback inside the container (`docker compose exec`). |
| `PISA_INSECURE_LOOPBACK_PAIRING` | `false` | A developer's machine: pair and talk over plain http on loopback, without a certificate. Refused unless `PISA_TLS_CERT` is empty and every `PISA_ADDRESSES` entry is `http://` on loopback; the API then answers only this machine. See [Pairing](pairing.md#a-developers-machine-no-tls). |
| `PISA_OLLAMA_BASE_URL` | empty | An Ollama server's root (`http://127.0.0.1:11434`). Empty: no Ollama provider. |
| `PISA_TALK_ICE_SERVERS` | `[]` | The WebRTC ICE servers for voice talks, a JSON list (`[{"urls": ["turn:..."], "username": "...", "credential": "..."}]`). `[]`: the client must reach the server directly (a VPN). |
| `PISA_VOICE_UDP_PORTS` | empty | The voice talks' UDP port range (`40000-40019`, or one port), one port per talk. Empty: any free port. The compose file sets `40000-40019`. |
| `PISA_ICE_HOST` | empty | The address the client reaches those ports at, offered as the talk's ICE candidate (an IP, or a name resolved at each talk): the public domain or the LAN address (with `tailscale`, leave it empty: see `PISA_ICE_HOST_FILE`). Empty: the address in `PISA_ICE_HOST_FILE`, else each interface's own address. |
| `PISA_ICE_HOST_FILE` | empty | When `PISA_ICE_HOST` is empty: a file holding that address (one IPv4 address), read at each talk. The compose file sets `/etc/pisa/ts-cert/ip`, which the `tailscale` profile's sidecar writes with the node's tailnet IP once it has logged in. Empty, missing, or not an IPv4 address: each interface's own address. |
| `PISA_VOICE_CONNECT_TIMEOUT_S` | `15` | A talk whose audio hasn't connected this many seconds after Pisa's answer ends (`fallback`: the client goes on without live voice; text works). |
| `PISA_AGENT_URL` | empty | Pisa's own public https origin, where its agent card and signing keys are published. Empty: Pisa signs nothing. |
| `PISA_VOICE_GATE` | `true` | On: once your voice is enrolled, a voice talk answers only your voice. Off: it answers anyone. |
| `PISA_VOICE_MODELS_DIR` | `/app/models/voice` | Where the voice gate's speaker models are (the image fetches them at build time). |
| `PISA_VOICE_EMBEDDER` | `resnet34` | The voice gate's speaker model: `resnet34` (the only one shipped). |
| `PISA_PERCEPTION_BLOBS` | `/var/lib/pisa/perception` in the compose file; empty elsewhere | The folder where pisa keeps its encrypted copies of mail for the second reading (the experimental feature `perception`, see [Experimental features](experimental.md)). With the compose file it is the volume `perception-blobs`, and an `.env` from before this variable works as it is. Empty: the second reading cannot be turned on. The copies are in that volume, **not** in the `pg_dump` backup: back the volume up too, if you want them kept. They are erased with the mail, with "Turn off and delete" and by erasing everything, and pisa's copy expires 30 days after the mail. |
| `PISA_PERCEPTION_PROFILE` | `full` | The retention profile of the second reading's store: `full`, `knowledge` or `google-addendum`. Leave it at `full`. |
| `PISA_PERCEPTION_CORROBORATION` | `strict` | How the second reading grades what it worked out: `strict` or `two_reads`. Leave it at `strict`: with any other value the second reading does not run. |
| `PISA_LEARN_CONTACT_EMAIL` | empty | The contact address Unpaywall asks callers for (finding open copies of papers). Empty: Unpaywall is skipped. |
| `PISA_MODEL_CATALOG` | empty | A JSON file laid over the shipped model catalog (`core/pisa/domain/model_catalog.json`): per-model reasoning effort and the voice connectors' default models, per provider; an empty string removes a shipped value. Empty: the shipped catalog. |
| `PISA_TALKER_MODEL_GEMINI` | empty | The Gemini Live model natural voice talks open (as Google names it). Empty: the model catalog's (`defaults.talker.gemini`). `pisa setup` offers the Live models the catalog knows; `pisa doctor --live` opens it once to check. |
| `PISA_TALKER_MODEL_XAI` | empty | The same for Grok Voice (`defaults.talker.xai`). |
| `PISA_HARD_DAILY_EUR` | `3` | The hard daily spending limit over every paid service together (AI, voice, maps, web), in euros. The caps a client sets (`PUT /v1/ai/caps`) can only be lower. |
| `PISA_HARD_MONTHLY_EUR` | `30` | The same, per calendar month. |
| `PISA_PHONE_NOTIFY_ENABLED` | `true` | The phone schedules Pisa's reminders, timed tasks, calendar events and time-to-leave alerts itself (local notifications, the next 7 days, at most 50) and watches your places (at most 20), with no key on the server (contract 2.3, `pisa.notify`; the feature `notify.local`), on an app that grants it. Off (`0`): never sent, the extension never granted, the feature not listed. Off in review mode. See [Notifications](notifications.md). |
| `PISA_PHONE_NOTIFY_DETAILS` | `false` | What those notifications show on the lock screen. Off: the kind only ("Promemoria", "Attività", "Evento", "È ora di uscire"; in English "Reminder", "Task", "Event", "Time to leave") and no text. On: also the item's own words (what to remember, the task's or the event's title), never a stranger's (an invite's or an email's title). |
| `PISA_PHONE_MAPS_ENABLED` | `true` | Place searches and travel times asked of the phone's own maps first, with no key (contract 2.3, `pisa.maps`; the feature `maps.phone`), on an app that grants it. Off (`0`): never asked, the extension never granted, the feature not listed. Off in review mode. See [Places and web search](places-and-web.md). |
| `PISA_GOOGLE_MAPS_SERVER_KEY` | empty | The Google Maps Platform key the server uses for places and routes. |
| `PISA_GOOGLE_MAPS_IOS_KEY` | empty | The Google Maps key the iOS app receives from /v1/app/config to draw the map. |
| `PISA_OSM_ENABLED` | `true` | The OpenStreetMap fallback for places (search, places nearby, travel times with your OpenRouteService key): free, no key. Off (`0`): no OpenStreetMap service is ever called. See [Places and web search](places-and-web.md#openstreetmap). |
| `PISA_OSM_GEOCODER` | `photon` | Which OpenStreetMap service answers place searches: `photon` (komoot's Photon) or `nominatim`. |
| `PISA_OSM_PHOTON_URL` | `https://photon.komoot.io` | Photon's root: the public instance, or your own. |
| `PISA_OSM_NOMINATIM_URL` | `https://nominatim.openstreetmap.org` | Nominatim's root: the public instance, or your own. |
| `PISA_OSM_OVERPASS_URL` | `https://overpass-api.de/api/interpreter` | The Overpass API endpoint that finds places of a kind nearby (a pharmacy, fuel, a cash machine): the public instance, or your own. |
| `PISA_OPENROUTESERVICE_URL` | `https://api.openrouteservice.org` | OpenRouteService's root, for travel times with your own key: the public service, or your own instance. |
| `PISA_OSM_PROJECT_URL` | empty | A URL about your install or the project, written into the User-Agent the OpenStreetMap services see (`PISA/<version> (+<url>)`), as their usage policies ask. Never a person's name or email address (one with `@` is refused). Empty: `PISA/<version> (self-hosted personal assistant)`. |

## Your carriers (`parties.toml`)

The couriers that bring your parcels write to you from their own mail domains. List those domains in a
`parties.toml` file in one of your catalog directories (`PISA_CATALOG_DIRS`), and pisa's perception store
takes a mail from one of them (or from another name of the same organization, such as `tracking.` before the
domain) as coming from the carrier of each purchase or sale it follows, without waiting to see that sender
twice. The built-in list is empty: only you know which couriers you use.

```toml
# parties.toml in your catalog directory
carrier_domains = ["parcels.example", "courier.example"]
```

Write each domain in lower case; a domain with letters outside ASCII is written in its `xn--` form. Your
list is added to the built-in one. A sender whose domain only looks like one of yours (one letter changed,
a digit for a letter, a letter from another alphabet) is never taken for that carrier.

## Read where they are used

These are read when the feature runs, not at start.

| Variable | Default | What it does |
|---|---|---|
| `PISA_DRAWING_BOX` | empty | `on`: drawings are offered in a sealed box on the client. Turn it on only once your client (or your PISA app version) supports it. |
| `PISA_CLIENT_FILE` | `~/.config/pisa/client.json` | Where `pisa client` keeps its device key and what it paired with. |
| `PISA_HOST_NAME` | this machine's hostname | `pisa init --mode local`: the name its default `--lan-host` is made from (`<name>.local`). The install scripts pass the host's, since a container has a name of its own. |
| `PISA_HOST_TZ` | none | `pisa init`: the host's time zone (an IANA name), the default its time zone question offers. The install scripts pass the host's, since a container has a zone of its own; a value that is not a valid IANA name is ignored. |
| `PISA_VOICE_UDP_PORTS` | none: required | `pisa voice-relay` (the compose `tailscale` profile): the range it relays from the tailnet to the API. |
| `PISA_VOICE_RELAY_TO` | `api` | `pisa voice-relay`: the host it relays to, at the same ports. |

## Docker compose only

Read by `deploy/docker-compose.yml`, never by Pisa itself.

| Variable | What it does |
|---|---|
| `POSTGRES_PASSWORD` | The database superuser's password. No Pisa process gets it. |
| `PISA_MIGRATE_PASSWORD` | The migration role's password (`pisa_migrate`). |
| `PISA_APP_PASSWORD` | The app role's password (`pisa_app`). |
| `PISA_READONLY_PASSWORD` | Optional: a read-only login for your own queries. |
| `COMPOSE_PROFILES` | The way in, exactly one of `tailscale` (the default), `caddy` or `local` ([Self-hosting](self-hosting.md#the-way-in-compose-profiles)). |
| `TS_AUTHKEY`, `TS_HOSTNAME` | `tailscale`: the auth key for the sidecar's first login, and its name on the tailnet (`pisa`). |
| `PISA_DOMAIN`, `PISA_ACME_EMAIL` | `caddy`: the domain Caddy gets a certificate for, and the contact address of its ACME account (required). |
| `PISA_LAN_BIND`, `PISA_LAN_PORT` | `local`: where the API is published (`127.0.0.1`, `8443`). `0.0.0.0` opens it to your network. |
| `PISA_LAN_UID`, `PISA_LAN_GID` | `local`: who `api-lan` runs as, the owner of `deploy/tls/key.pem` (`pisa init` writes them; default `10001`, the image's user). |
| `PISA_LAN_TLS_CERT`, `PISA_LAN_TLS_KEY` | `local`: the certificate and key `api-lan` serves HTTPS with (default `/etc/pisa/tls/cert.pem` and `key.pem`). Both set and empty: plain http, for a developer's loopback setup or your own TLS proxy on the host. |
| `PISA_VOICE_UDP_BIND` | `caddy` (and `tailscale`): where the API's voice range is published (`127.0.0.1`; `pisa init` writes `0.0.0.0` for `caddy`). `local` publishes it on `PISA_LAN_BIND`. |
| `PISA_IMAGE` | The image to run. Empty: built from `core/` as `pisa:local`. A release is `ghcr.io/<owner>/pisa:<version>`. |
| `PISA_SUBNET`, `PISA_GATEWAY`, `PISA_IP_RANGE`, `PISA_PROXY_IP` | The compose network's subnet (`172.29.0.0/24`); its gateway (`.1`), where a proxy on the host comes from; the range the containers' own addresses come from (`172.29.0.128/25`); and the fixed address of the profile's proxy (`.10`: the Tailscale container or Caddy, whichever profile runs), outside that range, the only address `PISA_TRUSTED_PROXIES` names. Change them together. |

[`deploy/.env.example`](../deploy/.env.example) lists these with the settings every install needs.

The three role passwords are used when the data volume is first created (`deploy/postgres/init`).
