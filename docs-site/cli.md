# The `pisa` command

Every command runs where Pisa runs; with docker compose, inside the `worker` container (it runs under every profile):

```bash
cd deploy
alias pisa='docker compose exec worker pisa'
```

`pisa <command> --help` shows each command's options.

| Command | What it does |
|---|---|
| `pisa setup` | The connection guide: your place (language, time zone, country); then the app's Connections, in its order: AI models (every feature's, from your provider's catalog), Voice (natural with Gemini Live when a Google key is set, else economy), Maps & places (the phone's maps, OpenStreetMap, Apple Maps, Google Maps: `--places google`), Web research (Tavily: `--places tavily`; a key stored encrypted, with `--places-key-stdin`), Accounts (Google, connected from the app), Notifications (`--push`); each says what is set and what is next; then pairing. `--yes` with flags runs it without questions; `--skip place,ai,talk,maps,web,accounts,push,pair` skips sections (`places` is maps and web). |
| `pisa doctor [--live]` | Checks the configuration for weak spots, each with what to do, among them the pisa app's App ID (`PISA_APNS_TEAM_ID`, `PISA_APNS_TOPIC`, `PISA_APP_ATTEST_ENV`). Exit code 1 when it found something. `--live` also opens and closes a real session with natural mode's talker (it spends a little) and prints the provider's exact error, keys hidden; it also finds a paired iPhone with no App ID set. See [Troubleshooting](troubleshooting.md). |
| `pisa consent [--device <id>] [--health] [--yes]` | Shows the AI disclosure (each provider, model and what it receives) and records your consent for a paired device, as the app does. `--health` also allows health; `--yes` doesn't ask. See [Troubleshooting](troubleshooting.md#pisa-consent). |
| `pisa google setup [--lang it] [--gcloud [--maps] [--project <id>] [--yes]]` | Prints the steps to make your own Google project and OAuth client, with this server's redirect URI ([Connectors](connectors.md#google)). `--gcloud`, with the gcloud CLI installed and logged in: enables the Gmail and Calendar APIs (`--maps`: also Places (New) and Routes) with `gcloud services enable`, after showing the exact command and asking (or `--yes`); nothing gcloud prints is shown. |
| `pisa migrate` | Applies pending database migrations (needs `PISA_MIGRATE_DATABASE_URL`). Docker compose runs it in the `migrate` container. |
| `pisa serve-api` | Runs the HTTP API and the clients' live socket (`/v2/live`). |
| `pisa worker` | Runs the background worker (schedules: email intake, reminders, the night's work, the catalog refresh, pruning). |
| `pisa pair [name]` | Pairs a client (your own, the PISA app, or `pisa client`): a QR code (or typed code), confirmed by its 6 digits. See [Pairing](pairing.md). |
| `pisa pair --review [--devices N]` / `--review --revoke` | App Store review mode only (`PISA_REVIEW_MODE=1`): a code valid 30 days that pairs up to 3 devices (`--devices`) without the 6-digit check; `--revoke` ends it and unpairs the devices paired with it. See [For App Store reviewers](app-review.md). |
| `pisa devices list` / `revoke <id>` / `purge <id>` | Lists paired devices; cuts one off; removes a throwaway device and everything it made. |
| `pisa client pair` / `token` / `call` | A developer and testing tool: this machine as a paired device with its own key: pair with a code, print a 1-hour session token, make one REST request (`--sign OP TARGET` signs it with the device key). |
| `pisa client approve` / `reject <id>`, `pisa client erase <family\|all>` | Decide an approval, signed with the device key when it needs a signature; delete a family of data (or all), signed. |
| `pisa client paid-ack <provider> <cap_cents>`, `pisa client delete-conversation [--thread conversation:<deviceId>]` | Give the OK of a paid maps or web provider (`google`, `tavily`) and its monthly cap in cents ([Connections](connections.md#the-paid-ok)); delete this client's own conversations (tasks, reminders and Memoria stay). Both signed with the device key. `pisa client new-conversation` starts a new conversation (nothing deleted, no signature). |
| `pisa data export perception` | What the second reading worked out from your mail (matters, steps, people and things), as JSON; never the mail's text. |
| `pisa phone-keys reset --keep <device id>` | Removes every phone key (the pisa app's), revokes every device but one and puts the signing policy back to `device` everywhere; the device kept is told. The recovery when no key can sign any more. |
| `pisa secrets set <provider>` | Stores a provider's API key, read from a hidden prompt or stdin. |
| `pisa secrets set-apns`, `set-maps` | Stores the APNs or the Apple Maps `.p8` key, read from stdin ([Places and web search](places-and-web.md#apple-maps)). |
| `pisa catalog refresh` | Refreshes the models, their prices and the USD→EUR rate now. |
| `pisa models list` / `available` / `set <slot> <provider:model>` / `probe <server:model>` / `server <id> [--read-timeout N] [--thinking SLOT=on\|off]` | The model of each feature slot; an own server's read timeout and thinking switches. See [AI providers](ai-providers.md). |
| `pisa identity show` / `rotate` / `revoke` | Pisa's own signing key (Web Bot Auth, with `PISA_AGENT_URL`). |
| `pisa intake retriage --since <date> [--until <date>]` with `--dry-run`, `--apply` or `--read` | The email tasks made before pisa followed storylines, looked at again. `--dry-run` says what it would change from what pisa has already stored: no model call, nothing changed, and the ids of the tasks that need a reading first. `--apply` makes those changes (one task at a time, no model call). `--read` reads the mails never read (this calls the model) and writes proposals only. One of the three is required. Tasks you already decided on (a no in the Forse lane, a correction, a rule for the sender, a refused proposal) are skipped and counted. |

Secrets are never passed on the command line: `pisa secrets` reads them from a hidden prompt or stdin.
