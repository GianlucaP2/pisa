# Changelog

All notable changes to PISA are written here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). From the first release on, release-please writes the entries from the
Conventional Commit titles.

## [Unreleased]

### 0.1.23

Contract 2.16. Apps on 2.15 keep working.

- **A drawing can be opened again.** Any of your paired devices can read a drawing pisa showed by its id, for example from a space that holds it; once it has been removed with your old messages, the app says it is no longer here.
- **A space's PDF can offer to name its unnamed stops.** A stop with no name of yours stays "a place on Google Maps" with its link; with an app build on contract 2.16 you can name them in one step, in your own words, without holding up the PDF.

- **Each Gmail read keeps its own saved approval.** Google saves an approval per tool: saving one for searching your mail no longer replaces the one for reading conversations, and each has its own 90 days, re-check and pause.
- **"Allow once" moves your mail sync forward.** The conversation you allowed is kept, so the next round goes on with the next one instead of asking about the same one again.
- **A request met while reading the rest of a conversation now shows too.** Before, the sync went on without asking you and that mail was never read.
- **The request says what it is for.** Google's request in the app, and `pisa doctor`, say whether it is for searching your mail or for reading your conversations.

- **Erasing your mail now also removes what arrived while it ran.** Mail that pisa fetched while the erase was waiting or running, and was older than the date, is removed with the rest, and nothing is read from it.
- **Erased mail stays erased:** pisa never copies back mail older than an erase, even when a new reply arrives in an old conversation.

### 0.1.22

Contract 2.15. No migration. Apps on 2.14 keep working, except that downloading all your data needs an app build on contract 2.15.

- **In a voice conversation, findings name their places too.** What pisa found and shows during a voice conversation opens each place in the app, as it does in a written one, with an app build on contract 2.14.
- **Downloading all your data now needs your phone's confirmation, as other sensitive acts do.** An older app gets a message asking you to update it first.
- **The night's changes say what they changed.** Each change pisa made overnight (a taste or a dislike kept, two that said the same merged, a recipe drafted, kept or removed) now carries a short label in your own words, so the app can show it instead of an id.
- **A place's own page counts its photos.** Opening a single place now says how many photos Google has of it, as the places card does; the photos themselves are still fetched only when shown, never kept.
- **The spaces' progress marks are documented.** What a progress mark follows (the time, where you are, or a day of your agenda) is now described for app builders.
- **Asking about a drawing or a space too quickly, or about something gone, gets its own answer.** A second tap within two seconds is answered as "too soon, tap again", and a tap on a drawing or a part of a space that is no longer there as "not found, tell pisa instead", instead of the same generic error.
- **pisa never says navigation has started.** It opens the route in Google Maps; setting off is your tap, so a reply saying navigation is starting or running is left out.
- **Asking to be taken there asks Google Maps to navigate.** "Naviga", "portami lì" or "take me there" open the directions with turn-by-turn requested; "come ci arrivo?" still shows the route first.
- **No codes in place of names.** pisa no longer reads out or writes internal ids, such as a place's code where its name should be.
- **Distances and travel times come from what pisa actually looked up.** A distance, a travel time or "the nearest" that neither the map, your records nor your own words support is left out, in statements and questions alike; when nothing else is left, pisa says it hasn't checked that on the map yet and asks whether to.

### 0.1.21

Contract 2.14. No migration. Apps on contract 2.13 keep working; findings that name their places and the directions card that names the place need an app build with contract 2.14.

- **Directions with an unknown travel mode are refused plainly.** If your saved travel mode isn't walking, transit, driving or cycling, pisa says it can't open the directions and asks how you travel, instead of failing.
- **Findings name their places.** In what pisa found, each row about a place now opens that place in the app.
- **The directions card names the place.** When your phone can't open a Google place's route by itself, the card with the Google Maps link also opens the place in pisa.

### 0.1.20

Contract 2.13. Migrations 0052, 0053 and 0054. Apps on contract 2.12 keep working; spaces, the pick, the linked findings card and one-yes calendar events need an app build with contract 2.13.

- **Spaces.** pisa keeps a lasting page for a trip, a project or a week: a schedule, a checklist, a map with the walk between places, events and sources. You tick, reorder and remove its parts in the app, and undo a change. When Google places are on (your key and your OK in Settings → Places), a schedule's hours at each place come from Google, and the walking times from Google's routes.
- **Events from Ticketmaster.** Ask what's on, and pisa finds concerts and shows near you, with a link to buy on Ticketmaster. It needs a Ticketmaster key that you add to your server.
- **Several calendar events with one yes.** pisa puts a space's schedule into your calendar on one card; you can still undo each event on its own.
- **pisa's pick on a places card.** When pisa recommends one of the places it shows, the card marks it.
- **One card for places and their findings.** An answer that shows places and what pisa found about them sends one card, which opens the findings.
- **Older conversations no longer keep the phone's and Apple's map results.** pisa rewrites them once when it starts. Place details whose map pisa can't tell are left as they are, and `pisa doctor` says how many.
- **Erasing your places also erases the cities looked up where they were.**
- **pisa learns recipes and tidies up at night.** When pisa does something well with the tools it already has, it keeps the steps as a recipe and uses them next time; the morning briefing says what it learned. At night it also keeps the tastes you showed that day and merges duplicates, and each change can be undone. What a recipe would need and pisa can't add stays on a list. For now you see them and act on them on your server: `pisa recipes list` shows your recipes, that list and the night's changes; `pisa recipes remove <id>` removes a recipe; `pisa recipes undo <change_id>` undoes a night's change. The app's screen for them comes with a later app build.
- **Directions to a Google place open the route.** The link pisa sends now opens Google Maps' directions from where you are, in your mode (walking, transit, driving or cycling), not just the place.
- **pisa never says it started a route the phone didn't open.** Besides "opened", pisa no longer says it started, activated, set or put the route on your screen unless the phone took the directions.
- **Recipes leave your old messages free to go.** When your messages' retention removes old messages, recipes keep their rows and lose only the link to the message.

### 0.1.19.1

Contract 2.12, unchanged. No migration. Use it with the pisa app build 78 or 79.

- **In a voice conversation, pisa no longer says it couldn't show something that is on your phone.** What an earlier turn of the same conversation put on the screen, and you haven't closed, counts when pisa says it's there.
- **A voice conversation's own cards are confirmed by the phone,** like any other view.
- **pisa never says it opened directions the phone didn't open.** With the pisa app build 78, directions to a Google place come as a card to open in Google Maps, and pisa says so.
- **A voice conversation that started before the app connected** shows Google's places as the place card once the app connects, not as a plain list.
- **Correction to the 0.1.19 notes:** with the pisa app build 78, the open-matters list is in a conversation (ask pisa what's still open from your mail), and the past-days read starts only with the `pisa perception backfill` command on the server; from build 79 the app starts it too. No conversation starts the past-days read.
- **Clearer logs for the owner's diagnostics** (codes only): the contract and kinds a voice conversation opened with, which screen each turn used, and the kind and status of an acknowledgment the server didn't expect.

### 0.1.19

Contract 2.12: it removes `Place.apple_id`, `PlaceDetails.apple_place_id` (both required in 2.11) and `PlaceKey.key_id`, and the phone's `pisa.maps` frames; the rest is additive. Migration 0051; the second reading's store gains one change (0027). Use it with the pisa app build 79.

- **"What's still open from my mail?"** pisa lists the orders, parcels, refunds, bookings and requests your mail left open, and those closed in the last week: who, where each one stands, what it waits for and by when, and the mails it rests on. Ask it in a conversation, or open the list in the app. It needs the second reading on.
- **The second reading can read your last days once.** You choose 1 to 30 days. pisa first shows how many mails and the most it will cost, then reads them after a separate signed yes, oldest first, with the same rules as new mail. You can stop it while it runs. Mail it fetched beyond what pisa already kept is deleted as soon as it's read.
- **A parcel waiting at a pickup point stays open until you collect it**, with the pickup deadline when the mail gives one. A refund the shop approved stays open until the money arrives.
- **Apple Maps is gone from the server.** The server's Apple Maps search, its key command and the phone's maps lookups are removed, and the places they had stored keep no Apple coordinates or names. Older conversations may still name places Apple Maps found, until their retention ends. Apple's maps stay on your phone.
- **Directions to a Google place open Google Maps** (with the pisa app build 79).
- **Every place says whose it is** (Google, OpenStreetMap or your own), so the app offers the right map for it.
- **The city you are in is looked up once per area,** not on every briefing.
- **A briefing that names a Google place keeps it the way a conversation does.**

### 0.1.18

Contract 2.11 (additive). Migrations 0048, 0049 and 0050. Use it with the pisa app build 78.

- **Places run on Google Maps.**
  - Put the restricted keys in your configuration: `PISA_GOOGLE_MAPS_SERVER_KEY` for the server and `PISA_GOOGLE_MAPS_IOS_KEY` for the app.
  - Google runs after your OK in Settings → Connections, within the monthly cap you set.
  - A place's details are read fresh each time you open it. In its places list and research notes, pisa keeps Google's place ids, and coordinates for at most 30 days; in conversations, Google's names and values are stored as marks. pisa keeps its own reasons, not Google's facts.
  - Apps before 2.11 see Google's places as a list credited Google Maps, without the map.
  - The server no longer stores Apple Maps results; Apple's maps stay on the phone. The city you are in is named by OpenStreetMap when it is on, or not at all.
- **What pisa shows reaches your phone, or it says why not.** A view the phone doesn't confirm comes back with a reason. A place card with a line that is too long is trimmed, no longer refused.
- **Your earlier conversations can be read back,** with what each answer showed, so the app keeps them after a relaunch.
- **Every write says what it did.** Tasks told apart only by a number ("phase 1", "phase 2") are no longer taken for duplicates, and a write that doesn't happen says why.
- **Errors arrive as codes the app shows in your language,** with what to do next. A model answer pisa can't use is retried once.
- **pisa no longer says a capability is off when it works.** Its place, web and display tools are always at hand; the rest are listed for it to load.
- **A place Google says is closed now is shown as closed,** even when its usual hours say open.

### 0.1.17

Contract stays 2.10, no new migration. 0.1.17 is 0.1.16 with a build fix; install 0.1.17 (the v0.1.15.1 and v0.1.16 tags have no build).

- **The build no longer depends on a voice model's upstream download.** One of the voice models' upstream release files changed after it was pinned, so it no longer matched its checksum. pisa now ships the same verified copy it already shipped in 0.1.15, still checked against the same pinned checksum.

### 0.1.16

Contract 2.10 (additive: apps before 2.10 see what they saw). Migrations 0046 and 0047; the second reading's store gains one change (0026). Use it with the pisa app build 77. With build 76, Undo above device keys no longer works; update the app.

- **Above device keys, a change you ask for in words becomes a card you sign,** also for changes that only affect you and can be undone. A retry is checked against your current signing policy.
- **Above device keys, Undo is signed on your iPhone** (Face ID or your passcode). Every Undo in the app asks for it; Undo from the computer or by voice is refused at those policies.
- **The second reading shows its questions** in the app (build 77), at most three a day.
- **A new, optional setting lets pisa mark a final step done on its own** when a source you connected reports it and the same order or tracking number confirms it, never for anything that moves money. It is off until you turn it on, and turning it on or off is signed. Each step it marks shows as a card you can undo for two days.
- **A courier mail that arrived before its purchase now joins it** once the purchase's mail comes in.
- **You can export what the second reading worked out:** `pisa data export perception` prints matters, steps, people and things as JSON, never the mail's text.
- **Erasing your mail is complete even while new mail arrives,** and finished intake records are deleted after 30 days.
- **Saving Google's approval for pisa's background reads always asks for Face ID or your passcode.**
- Drawings are checked against the app's limits the way the app counts them, and a provider outage after a refused drawing is shown, not hidden.
- Phone keys can be listed, and registering the same key again succeeds.
- `export.sh` runs on macOS's bash 3.2.
- Includes 0.1.15.1.

### 0.1.15.1

Contract stays 2.9, no migration.

- **pisa reads your Gmail again over Google's MCP server.** Google now asks for your approval before pisa reads mail in the background. Answer it once in the app: Settings → Connections → Health and other sources → Google, "Allow for 90 days". After 90 days pisa asks whether to keep reading. Saying no is always possible.
- pisa's connection to Google's MCP servers (Gmail and Calendar) now speaks Google's current protocol version.
- **After your approval, pisa catches up** on the mail Google held back, up to 14 days.
- **`pisa doctor` says when Gmail holds mail back from pisa**, with Google's reason and the count, and fails until it stops. It also says when a Google question is waiting in the app.
- **pisa warns when Gmail brings far less mail than before**, until it recovers.
- A Gmail listing is now followed to its end, however sparse its pages.
- **Approving a card above device keys** now asks for Face ID on the card's iPhone, instead of failing.

### 0.1.15

Contract stays 2.9 (additive: `restore_to` on the signing policy). Migration 0045; the second reading's store gains one table.

- **Gmail over Google's MCP server no longer misses mail.** pisa looks at the last two days each time and moves on only once everything listed is checked. After the upgrade it looks back one week, once, to bring in what it missed.
- **pisa says when Gmail stops bringing mail.** `pisa doctor` shows `gmail_sync_stalled` when Gmail lists conversations pisa hasn't stored for hours.
- The daily Gmail check never deletes mail because of a listing that was cut short.
- **Above device keys, approving a card needs your signature.** At a signing policy of presence or biometric, a tap, a typed yes or a spoken yes no longer approves a card: the app asks for Face ID. Undoing stays possible from the iPhone that holds the key.
- **`pisa phone-keys reset` asks before lowering your signing policy** (`--lower-policy`) and shows it before and after. Once your iPhone has its key again, the app can offer the raise back.
- **A drawing that can't be shown after pisa read mail ends in plain words, never an error.** pisa says to start a new conversation to draw.
- **You can ask for a drawing in a voice talk.**
- pisa's second reading points at a mail's words more reliably.

### 0.1.14

Contract stays 2.9, no migration.

- **Mail from a look-alike of a shop you wrote to is held.** pisa now treats the addresses you mailed about a matter as that matter's known parties, so a sender whose address only looks like one of them never moves the matter on its own.
- Only addresses you added yourself count: an address carried over from someone else's To or Cc into your reply-all does not.
- **pisa keeps the To and Cc addresses of mail you receive**, addresses only and never Bcc, so it can tell an address you added from one carried over. They stay on your server and are erased with the mail.
- **A stranger's first mail never skips a matter's first step.** If an unknown sender's first mail says, for example, that an order has shipped, pisa holds it as a proposal instead of moving the order.
- pisa's second reading tells the model which rule its answer broke, so a retry can fix it.
- The home canvas asks for large drawings.
- Erasing never makes pisa ask a question.

### 0.1.13

Contract 2.9 (additive: a 2.8 app is served as before and never sees the new routes).

- **A second reading of your mail, off until you turn it on.** With the experimental feature `perception` on, and
  once you sign "turn on" in the pisa app (or run `pisa perception on` where the signing policy lets this server
  act for it), pisa reads each new mail a second time to follow what is still open (orders, deliveries, refunds,
  appointments) and prepares its own questions. It reads only mail that arrives after you turn it on, never the
  past, never acts and never sends anything. `pisa perception status` and `pisa perception off` are there too.
- **A folder for the copies.** The compose file mounts a volume `perception-blobs` at `/var/lib/pisa/perception` in the api and the worker and sets `PISA_PERCEPTION_BLOBS` to it, so a server installed from the bundle can turn the second reading on; the copies are not in the `pg_dump` backup.
- **Nothing is shown yet.** In this release the questions and the "maybe late" lines are not shown anywhere: for a
  user who turned the second reading on, pisa reads and keeps its notes, and `GET /v1/questions` and the maybe-late
  route answer empty lists. They are shown in a later release.
- **Compliance: a model sees your mail.** The second reading sends each new mail's text, and the names,
  addresses and reference numbers pisa already holds about the same matter, to the model you chose for the slot
  "Second reading of mail". There is no default model: with none chosen, nothing is sent. Choosing one asks for
  your AI consent afresh, and the consent sheet and `pisa consent` say so. It costs at most 1 cent per mail and 30
  cents per day, inside your AI caps.
- **Compliance: what is kept and for how long.** pisa's copy of a mail's text and attachments expires 30 days after
  the mail (attachments are encrypted on disk); what pisa worked out from them stays until you erase it. Turning
  the reading off stops it and keeps that data under the same retention; "Turn off and delete" also erases it.
  There is a new erase family, "What pisa worked out from your mail", signed like every erase, and the `mail`
  erase takes pisa's copy of a mail with it. Disconnecting Google removes what pisa read through it. There is no
  export of this data yet.
- **Compliance: your answers.** An answer to one of pisa's questions is signed by your phone, is recorded only in
  pisa's own store, never produces a send or a payment, and is undone by erasing it.
- `pisa doctor --live` says when pisa cannot read or write the store of this reading as the role the server runs
  as (a missing GRANT, or `pisa migrate` not run).
- **The home canvas draws after mail too.** In a conversation that read mail or another outside text, pisa can still
  draw, with shapes and symbols only.
- Compliance: the drawing stays on your own phone, carries the AI mark, and after outside text can hold no text,
  link or scannable code (anti-injection; App Store 2.5.2; AI Act Art. 50).

### 0.1.12

- **A phone that held a Face ID key before 0.1.10 could not register its new key.** The 0.1.10 update labelled
  that key `biometric` without proof, so every new key needed a vouch from a key that no longer signs, and the
  pisa app's registration (build 74, App Attest only) was refused with 403 `biometric_required`; the only way out
  was `pisa phone-keys reset`. After an update from 0.1.9, a phone that held a Face ID key registers its new key
  by itself: pisa accepts it once, in place of the old key, only from that same phone and only with Apple's
  attestation of the pisa app, tells every device, and leaves the signing policy as it was. The new key is no
  stronger than the old one and no weaker than the policy asks; its usable old Face ID keys are deleted in the
  same step, so a second key needs a vouch again. No contract change (2.8), no change to the app.
- pisa init asks for the pisa app's App ID (or takes --app-id) and pisa doctor checks it.
- Quiet hours are your setting, kept on your server: 22:00 to 07:00 unless you choose other times in Settings, and during them pisa holds its notices and asks nothing unasked; notices about your signing keys still arrive.
- **The A2UI catalog `core:4`: a glyph canvas.** `core:4`'s `GlyphMatrix` (120 columns by 216 rows, up to 16 frames,
  30 seconds and 256 KiB, tool `show_glyph_matrix`) replaces `core:3`'s pixel matrix, which no released app listed;
  `core:3` and `show_pixels` are gone. pisa draws only in a turn, never from a turn that read outside text (an email,
  a page, an invite's title), and never draws a link that is not yours or words quoted from outside text. The
  drawing stays out of the saved conversation and out of the logs, and the frame stays on the phone: the server
  keeps no copy. A drawing during a talk is limited to what one data-channel message holds (64 KiB); a larger
  one is not cut: pisa simplifies it.
- Compliance: the drawing a turn made stays on the phone that received it until pisa draws again or you clear it; the
  server keeps no copy, and pisa never draws from a turn that read outside text.

### 0.1.11

A fix of 0.1.10's upgrade; everything else is as 0.1.10 (contract 2.8, the pisa app build 74).

- **The upgrade to 0.1.10 failed on a server with a failed approval.** Its migration `0043_one_yes.sql` wrote the
  new end state of a failed approval before its failure code, which the new constraint refuses, so the upgrade
  stopped and the server didn't start. 0.1.11's `0043` sets both at once. It also upgrades a server that stopped
  half-way (0042 applied, 0043 not) and keeps one where 0.1.10's `0043` did complete (no approval had failed).
- Upgrades are now tested on data: a database of the previous release, with every state the new migrations
  touch, is migrated to the new one on every change.
- The export script needs Python 3.10 or newer, and says so; it uses core's environment by default.

### 0.1.10

Contract 2.8. **Server 0.1.10 and the pisa app build 74 go together: update both.** Approvals are signed as
`pisa-approval/3`; `pisa-approval/2` is refused.

- **The signing policy.** A signed action is accepted only from a key of the kind the server's policy asks for its
  class: `device` (any paired device's own key), `presence` (a key that needs you present: Face ID or the passcode in
  the pisa app) or `biometric`. A key's kind is proven (Apple's App Attest, or a vouch by a key at least as strong),
  never declared. Sends, money, where your data goes (model servers, provider and places keys, connectors, Google's
  connection), keys, the policy itself and deleting data have their own floor. Raising the policy applies at once;
  lowering it waits 24 hours, every device is told, and any device at the current minimum can cancel it. Every new
  key and every revoked device is told to every device. `GET /v1/signing/policy`; `/readyz` shows the minimum.
  - **If your server has the pisa app with a Face ID key**, 0.1.10 sets the policy to `presence`: a computer's key
    (`pisa client`, scripts) no longer signs account changes, deletions or approvals, and a computer's tap or yes
    no longer approves a card (only a device holding a key the policy accepts does); it still reads and rejects. To let a computer sign again, set the minimum to `device` from the phone (Settings → Devices
    → Signing): it is a lowering (24 hours, cancellable). Sends, money, where your data goes, keys, the policy and
    deleting data keep their `presence` floor unless you lower them too.
  - **A server that never had the pisa app's Face ID key** stays at `device` everywhere: your clients sign as before.
    When a phone enrols a key that needs you present, pisa offers once to raise the minimum; it never raises it by
    itself.
  - Computers unused for 30 days are signed out (`PISA_DEVICE_IDLE_DAYS`). If no key can sign any more,
    `pisa phone-keys reset --keep <iPhone id>` on the server puts the policy back to `device`.
  - A signed approval is recorded with the kind of key that signed it. No text claims Face ID where the policy
    decides.
  - Every route that takes a signature documents its 403 (`biometric_required`, `signature_kind_required`) in
    `protocol/openapi.json`: connectors and Google's connection, model servers and their keys, places keys, devices,
    settings and erase now say so too.
- **One yes, then act.** The approval card is the one question: pisa never asks it again in words or by voice. With
  exactly one card waiting, your typed or spoken yes decides it; with several, each is answered on its own card. A
  card that needs a signature opens the signing sheet at once (a word never decides it). Asking twice for the same
  action returns the existing card. Every action ends done, failed (with one Retry when nothing was sent) or handed
  over to Gmail, and runs at most once: when Google's answer is lost, pisa reads back and reports instead of sending
  again. Only your own voice decides an approval, never pisa's speech heard back. A calendar change that emails the
  attendees always waits on its card, whoever asks for it (choosing an option that names the invited included);
  changes to your own calendar that notify no one run as before. Undoing a change that emailed the attendees (it
  emails them again) counts only from a device holding a key the policy accepts for sends.
- **Google over MCP, as Google documents it.** A send no longer fails before Google's approval (the draft's files are
  read from the draft itself), a file you attach is stored and fetched again by Google's own part numbers, and senders'
  and recipients' names arrive again. A tool failure is logged by its code (`google_mcp_tool_error`).
- **An email approval links its draft** (`draft_ref`, `gmail_url`). Discovery lists `approvals.draft_link`,
  `approvals.one_yes`, `signing.policy`, `tasks.proposals` and, while Google is on, `google.prompts`.
- The A2UI catalog `core:3` (a pixel canvas) is offered to an app that asks for it; never drawn in a turn that read
  outside text.

### 0.1.9

- Sending over Google's MCP servers reaches Google's own approval at your first yes. Pisa now checks the draft Gmail
  holds by Google's own fields (the recipients, the subject and the text, without the quote Gmail adds to a reply),
  reads it once more if it comes back empty, and otherwise stops: "Not sent: Pisa couldn't confirm that the draft in
  Gmail is the one you approved. Open the draft in Gmail, check it and press Send." It never asks you again in a
  loop. Drafts go to Google in the shape it documents (plain addresses, attachments as their content), so a file you
  attach reaches the mail, and a replaced draft's message is moved to the bin.
- Changing `PISA_GOOGLE_TRANSPORT`, or a Google client or project that the MCP servers refuse (no agent tick, the API
  not enabled), now shows "Connect Google again" at once instead of retrying.
- Google's failures are logged by their codes only (`error`, `reason`, `status`), never Google's sentences.
- `/health` reports the running version (0.1.9). The contract is still 2.7: `protocol/openapi.json` changes only in
  `info.version`. A release tag that differs from the version the server reports fails the release.
- Chat can write a mail to you: "me" is the address of the Google account you connected.
- Docs: "Google over MCP" in Connections and Connectors (the agent client, `gmailmcp.googleapis.com` and
  `calendarmcp.googleapis.com`, and connecting again after a transport switch).

### 0.1.8

- Turning natural voice's half-budget guard (`conversation.budget_guard`) off or back on is now signed by the phone
  either way, always (a fresh install too), and so is raising a daily or monthly AI cap. Contract 2.7: the signed ops
  `voice_budget_guard` (target the new value, `on` or `off`) and `ai_caps_raise` (target `<daily>:<monthly>`), the
  task-proposals routes (`GET /v1/task-proposals`, `POST /v1/task-proposals/{id}/accept`) and
  `conversation.budget_guard`, Google's own approval prompts for the background reads
  (`GET /v1/connectors/google/prompts`, `POST /v1/connectors/google/prompts/{id}`) and a draft's `gmail_url`.
  Saving Google's approval of a background read (90 days) is offered only for a read, and is signed by the phone,
  always (the signed op `google_saved_approval`, target `<product>:<prompt id>`); a send always needs your fresh
  answer.

- A storyline's opening subject (it is then called by its playbook's word, such as "Sale") and the keys and sender name kept on its events now stay for as long as the storyline lives, and are cleared 30 days after it closes (done or cancelled). Events that belong to no storyline lose their keys and sender name 30 days after the mail, as the mail's own text does. A storyline a chat turn opened no longer goes when mail is disconnected, and the database log no longer carries the text of a failed statement.

## [0.1.7] - 2026-11-26

- Storylines come from a catalog of playbooks. Each kind of story Pisa follows (a sale, a purchase, a refund
  case, an appointment, and a general "matter" for anything else) is a small TOML package: its steps, its
  rules and the words on its card, in English and Italian. A story that fits no other playbook is a `matter`
  (it replaces the old `conversation_request`, and your existing ones are carried over). You can add your
  own playbooks, skills and languages in a folder, with `PISA_CATALOG_DIRS`; a bad package stops Pisa at
  start-up and lists every problem.
- Mail is cut into pieces by its structure alone: who wrote each piece, and whether it is new, quoted,
  forwarded or a signature. Pisa reads no list of words in any language to do it, and a forwarded message
  keeps its own author.
- What Pisa reads from a mail has a contract. The model is asked once, in one fixed prompt, for what
  happened and what is asked, each with a quote; then a structural gate checks the answer in code: the quote
  must be in the pieces it cites, from one author who may say it, on a kind the playbook knows, and the
  storyline it names must exist. An answer that fails the gate is not used. The prompt keeps the same start on
  every call, so the provider can cache it.
- Dates are worked out by code, with ICU, not by the model: "next Tuesday" or "il 3 gennaio" is turned into a
  date by the calendar rules of your language; if the code cannot find it, the date stays as words and is
  never guessed. ICU is now needed to build Pisa (`libicu`; the image has it).
- Four tiers of sureness for everything read from a message. A sure fact moves its storyline and makes its
  task. One Pisa is sure of the storyline for but may not move alone (a closing without an exact link, a
  status the kind does not assert, forwarded words) is a proposal on the storyline's own card. One it is
  unsure of waits in the Forse lane, where you answer yes, no (with a reason), not now, or "always trust this
  sender". One too unsure to show is kept unseen and judged again when its thread moves, never because time
  passed. A forwarded or non-asserted statement never replays on its own.
- Your own words in chat move a storyline through the same gate: what you tell Pisa ("ho già spedito") is
  checked as an event with a quote, like a mail.
- The chat adapter: a typed turn is read as one piece of your own words, so the same storyline code serves
  mail and chat.
- Tools are offered by what the turn holds, not by the words you typed. A tool says when it is useful (you
  have courses, a kind of row exists), and Pisa no longer matches keywords to reveal it; eleven rules with no
  structural replacement stay for now. `read_my_email` and `app_help` are always available in typed chat.
  The list of tools is the same on every turn, so the provider's cache stays warm.
- One path for every tool call. The checks around a call (who may call it, limits, approvals, outside text,
  logging) are one chain, and a call made by Pisa's chat, by a program, or through MCP runs the same chain.
  Pisa now has an in-process MCP face for its tools.
- Skills are folders in the Agent Skills format: `SKILL.md` with a name, a description and a metadata block.
  Pisa's own skills moved to the catalog; you can add yours with `PISA_CATALOG_DIRS`.
- The executor, off by default (`PISA_EXPERIMENTAL=executor`; it needs a matching test stamp). For a request
  that takes many steps, Pisa may write a small program (`run_plan`) and run it in a local sandbox. The
  program never holds text from your mail: a read gives it a handle, a write a ref, and each call's arguments
  are labelled as yours, Pisa's, from your records, from the thread, from outside text, or worked out from it.
  A recipient, a target or a calendar must be clean; anything touching outside text is held for your yes, and
  every approval of a program is its own question. `pisa doctor` says whether it is off, and what its stamp
  vouches for.
- Approvals show where each field came from. The approval detail carries `field_provenance` (one of seven
  origins for each field you decide on, with the plain source for outside text), `via` (chat or program),
  `plan_id` and `after_outside`.
- Contract 2.6 (see Protocol below): the Google AI tier is a signed declaration, model slots are signed,
  there is a list of notices, the Forse lane and the evidence of a task or an item, storylines read-only, and
  `docsUrl` in discovery.
- Smaller fixes:
    - The Google AI key is named in the tier wording ("your Google AI (Gemini API) key, from Google AI Studio"),
      and where billing is mentioned it says to look at AI Studio, API keys, the key's plan. English and Italian
      say the same.
    - Pisa's own prompts and tool descriptions say "they/them" for you, never "he".
    - The 30-day mail purge now blanks the subject and the sender's name too, not only the body.
    - An error in Pisa's own code is no longer reported as the AI provider's failure: only the provider's own
      failures are, and anything else says "internal" and logs the error's class only.
    - A turn that was refused because AI consent was missing runs once when you allow it (the request is held
      in memory for five minutes, for that device only).
    - A history list that names a stranger's title is treated as outside text.
    - The category of a mail is read from what the mail said; the stored copy is gone (`intake_category`).
    - A route that seals a secret on a server with no `PISA_SECRETS_KEY` answers 409 `secrets_key_missing`
      (it was 500 `internal`).
    - The conformance kit refuses to load without `rfc3339-validator`, rather than passing frames with bad
      timestamps.
- `/health` reports 0.1.7.

### Protocol (contract 2.6, additive)

- `GET /v1/server` may carry `docsUrl`, the operator's documentation address (https; set with `PISA_DOCS_URL`).
  The schema's text for `biometric_required` now says "a valid device-key signature (Face ID in the PISA app)";
  the wire is as it was.
- The Google AI tier is a declaration: `PUT /v1/ai/google-tier` (feature `ai.google_tier`), with `GET` for the
  last one. The change is a signed device op, `google_ai_tier` (target the new tier), as the rule below
  says: to `paid` from lower, or to `free_eea_own_use` from any tier, is signed; to `free` or `unknown` is not. Who declared it and when is kept in an
  append-only log and shown as `declared`. `PATCH /v1/settings` no longer takes `google_ai_tier` (400
  `validation_failed`); `GET /v1/settings` still returns it, read-only. `GET /v1/connections` carries it on the
  `ai.google` entry as `tier`.
- `PUT /v1/ai/slots/{id}` is a signed device op, `ai_slot` (target `<slot id>:<SHA-256 hex of the body as
  sent>`), once the server holds a Face ID key. Which model serves a slot decides which provider receives the
  user's words.
- `GET /v1/notices` and `DELETE /v1/notices/{id}` (feature `notices`): what waits to reach the user (stored,
  held by quiet mode, or scheduled on the phone), and cancelling it. A notice that already reached the user
  answers 409 `notice_delivered`.
- A new error code, `secrets_key_missing` (409), for a route that seals a secret on a server whose
  `PISA_SECRETS_KEY` is unset (it was 500 `internal`).
- The tiers: each fact Pisa reads from a message is placed in one of four lanes by how sure it is. A sure one
  moves the storyline and makes its task; one it is sure of the storyline for but may not move alone (a closing
  without an exact link, a status the kind does not assert, forwarded words) is a proposal on the storyline's own
  card; one it is unsure of waits in the Forse lane; one too unsure to show is kept unseen and judged again when
  its thread moves. `GET /v1/forse`, `GET /v1/forse/{id}`, `POST /v1/forse/{id}/answer` (`yes`; `no` with a
  reason code; `not_now`; `always_sender`), `POST /v1/forse/{id}/undo` and `DELETE /v1/forse/rules/{id}` (feature
  `forse`; new code `forse_decided`, 409). `GET /v1/items/{id}/evidence?chunks=…` answers an item and only the
  chunks an evidence cites, and `GET /v1/tasks/{id}/evidence` the evidence of a task (feature `evidence`). `Task`
  carries `tier`, `ai`, `storyline` and `evidence_count`. `GET /v1/storylines` and `GET /v1/storylines/{id}`, read
  only (feature `storylines`). `pisa.app.changed` may name the views `forse` and `storylines`.
- The Google AI tier: any change to `free_eea_own_use`, from any tier, `paid` included, is signed and needs both
  confirmations; a change to `paid` from a lower tier is signed; a change to `free` or `unknown` is not.
- A conformance vector where only the approval's kind differs (`digestBindsKind`): the digest binds the kind. The
  pairing vectors' relay 404 row says `log`: only a 410 deletes a registration.
- `ApprovalDetail` carries `field_provenance`, `via` (`chat` or `code`), `plan_id` and `after_outside`: for each
  field the user decides on, one of seven origins (`owner`, `pisa`, `records`, `thread`, `outside`, `derived`,
  `system`), with a plain `label` for `outside` and `derived`, one mark for each element of an array, and
  `spans` for an email body of mixed origin. Set when the approval is made; not in the digest.
- `POST /v1/ai/consent` sends again, on the device's live socket, the turn that was refused for lack of consent.

## [0.1.6] - 2026-11-26

- Mail becomes storylines. Each new email is read once, for what happened in it and what it asks; Pisa links
  it by its exact order, tracking or booking number to a storyline (a sale, a purchase, a refund case, an
  appointment, a request) and follows it to its end. A task comes only from a step that needs you, with the
  email's own words as its evidence, and you can take any change back. Nothing closes because time passed,
  and a storyline closes only on its exact number; otherwise Pisa asks.
- Checks are tasks too: after "refund granted" Pisa reminds you to check the money arrived, and after a
  delivery to check the item before the return window closes.
- Tell Pisa "ho già spedito", "l'ho pagato" or "risolto" and the storyline moves; the morning briefing lists
  what moved since yesterday.
- What you wrote earlier, quoted in a reply, is never taken as a request to you, and a forwarded message's old
  text is never read at all: only what its sender wrote on top counts. Mail text is kept 30 days at
  most, and everything read from Gmail goes when you disconnect it.
- A reply you send is read as your answer: the request it answers stops asking you, and what you promise in it
  stays yours to do. A mailed "done" counts as your reply; to close a storyline yourself, tell Pisa in chat.
- One language per answer, no progress line in casual talk, and asked for your day's count, Pisa names the
  tasks. A typed question that waits for a list waits for the whole answer, and an answer that came in
  another language than the one you wrote in is asked again in yours, never dropped.
- A reminder is said at the time it was set ("12:29 AM (00:29)" in English, never "12:29" for just after
  midnight).
- Place search with OpenStreetMap works in Italian again (Photon was asked in a language it does not take).
- Google AI only within the Gemini API's terms, on the operator's own declaration (`google_ai_tier`): `paid`
  (billing on: Google's models and Gemini Live), or `free_eea_own_use` ("I am in the EEA, Switzerland or the
  UK, and I am the only person who uses this Pisa with this key": Gemini Live only). `pisa setup` asks
  whether billing is on, and otherwise both questions of the declaration; two yeses are needed. Until then
  (`unknown`, or `free`), nothing goes to Google, and an existing Google slot stops. Anyone serving other users
  must use a paid key.
- `/health` reports the real version.

### Known issues

- One sentence of a reply can still mix two languages ("Per your list, domani…"): Pisa checks a reply's
  language sentence by sentence, so it is said as written.

### Protocol (contract 2.5, additive)

- The `pisa.notify` frames (`schedule`, `cancel`, `regions`) carry an optional `epoch`: when it changes, the phone
  resets its last applied revision. A restore of the database makes a new one (`pisa notify reset-epoch`).
- A new error code, `google_ai_tier_not_paid` (409): a model slot on Google while `google_ai_tier` isn't `paid`,
  or a Gemini Live talk while it is neither `paid` nor `free_eea_own_use`. The app shows its message and
  action as for any error; a talk takes economy.

### REST (additive)

- `GET/PATCH /v1/settings`: `google_ai_tier` (`unknown` by default, `free`, `free_eea_own_use` or `paid`). The
  app shows no control for it yet: set it with `pisa setup` or a PATCH.
- `GET /v1/connections`: each entry has an optional `setup` (short setup steps in the user's language) and
  `free_tier` (its free quota, or null), from what the guides already state.
- `GET /v1/owner/aliases`, `POST /v1/owner/aliases/{address}/confirm` and `POST
  /v1/owner/aliases/{address}/forget` (contract 2.5): the addresses Pisa saw the user write from, confirmed or
  forgotten once. A confirmed one makes the sent mail from it the user's own words; confirming is always signed
  (`device` challenge, op `alias_confirm`, target the address in lowercase).

## [0.1.5] - 2026-11-25

- Reminders you ask for are set again. Since 0.1.0, a reminder you asked for, at a time or at a place, could
  be refused («Non ci sono riuscito»), mostly when your task list held tasks made from email. Now a reminder,
  a place note or a task you ask for is set, as long as its words and its time are yours and not only in an
  email or page Pisa read. Anything that leaves your server still waits for your yes.
- A reminder you confirm is said with the time it was really set for ("Reminder set for 5:57 PM.").
- A spoken answer starts as soon as its first sentence is ready, and nothing said aloud is said again later in
  the same answer. A typed answer is one reply, in the language you typed.
- Places: OpenStreetMap results carry their opening hours, and "open now" with OpenStreetMap only keeps the
  places that are open. "No ratings or prices" is said only when you asked for them.
- Dependencies: pyjwt, cryptography and pytest have minimum versions without known vulnerabilities.

### Protocol (contract 2.4, additive)

- `pisa.presence`'s `event` is optional: a route change or a lock with no event of its own sends `state` alone.
- `POST /v1/talk/sessions` takes an optional `mcpApps` (the live hello's shape). A talk sends drawings as
  `mcp-apps` views only to a phone that declared them; otherwise as a note card with the drawing's title and
  summary.

### Known issues

- A reply can still mix Italian and English, or add a short line of its own in casual talk.
- Asked for today's count, Pisa can give the number without naming the tasks.
- Both are fixed in 0.1.6.

## [0.1.4] - 2026-11-25

- Places from your phone first: with the PISA app (contract 2.3, `pisa.maps`), place search and travel times
  use the phone's own maps, with no key. Then Google or Apple with your key, then OpenStreetMap as a free
  fallback (Photon search, OpenRouteService travel times with your free key). OpenStreetMap results carry their
  credit.
- Notifications scheduled on the phone (`pisa.notify`): reminders, dated tasks, event leads and leave alerts
  for the next 7 days are scheduled by the phone itself, with no push key. Lock-screen text is minimal by
  default. Pisa says "te lo ricordo" only when the reminder will really reach you, otherwise "lo vedrai quando
  apri l'app". `pisa setup` defaults to it.
- Collegamenti (Connections): one view of every connection (`GET /v1/connections`), each one's state, cost
  and what leaves your server. A delete for every key. Google Maps and Tavily are called only after you OK
  them and their own monthly cap (`pisa client paid-ack` from the command line). `pisa google setup --gcloud`
  enables the Google APIs for you.
- Conversations: "Nuova conversazione" starts fresh without deleting anything (`POST /v1/conversations/new`);
  deleting a device's conversations is a signed action (`DELETE /v1/conversations/{threadId}`). Tasks,
  reminders and Memoria stay.
- Your own model server: tested with llama.cpp and Ollama. Tool calls never leak into what Pisa says; a long
  prompt a server cuts off is noticed and reported; a per-server read timeout; thinking switchable per slot;
  memory embeddings from your own server; `pisa setup --ai own` fills every slot it can. vLLM, SGLang and LM
  Studio are untested on a live server so far.
- `pisa setup` follows the app's Collegamenti, and the docs state who runs what: you operate your server and
  choose your providers; PISA is provided as is (AGPL-3.0). No push relay is offered by the project today.
- Since 0.1.3's audit: a reminder is cancelled by voice ("annulla il promemoria per Anna"); with no maps or
  web provider set up, Pisa says so in one line instead of asking where you are; asked about your day, the
  answer carries the total of your tasks.

## [0.1.3] - 2026-11-24 (not released on its own; shipped in 0.1.4)

- Security: protobuf, pyasn1, dnspython and opentelemetry-api are updated to their patched versions (ortools
  moves to 9.15 with protobuf). The test suite builds every credential-shaped value at run time, so the secret
  scanners run with no exclusions.
- Asked what the day holds, Pisa names the tasks on your list; it never says there is nothing to do while there
  is.
- An answer written beside a tool call is no longer lost when the next step says something else.
- A promised reminder must match the reminder it names; "te lo ricorderò" and "ti avviso alle 18" are checked
  too.
- Revoking a device while its talk is still opening ends that talk as soon as it opens.
- On the Apple Watch, answers are short (at most 25 words, two sentences), with the rest on the phone; a watch
  answer is never only a card.
- A missing places provider is said plainly as not set up, not reported as a failure; place failures are logged
  with a reason code.
- Google setup: the sign-in window (10 minutes) and `redirect_uri_mismatch` are explained in the app, the
  `pisa google setup` guide and the docs.
- `pisa setup`: direct notifications name what is missing and how to set it; each model slot offers its current
  model.
- A new README.

## [0.1.2] - 2026-11-24

- Memoria: standing instructions ("d'ora in poi rispondimi sempre in modo breve") that every turn follows, and
  free notes Pisa keeps and finds again ("annota il codice del cancello"). Settings → Memoria lists, edits and
  deletes them (`/v1/memoria`). A brevity instruction is enforced, not only suggested; an instruction can shape
  style and content, never tools, consent or approvals. The v0.1 note is moved into Memoria.
- Timed reminders are real: "ricordami tra 2 minuti", "fra un'ora", "domani alle 9" are stored and fire at that
  minute, as a push when the app is closed. Pisa says "te lo ricordo alle …" only for the time it set.
- The chat holds what Pisa said: a correction is one short line of its own, never spliced into the answer, and
  in a talk the stored reply is what you heard. Claims about a task follow what happened to it.
- One answer per turn: an earlier offer never opens or splits a reply.
- Talks: typing into an open talk (`talk.text`, contract 2.1); a talk's turns are shown once; ending a talk
  never brings a late answer; "e poi…" at the end of a sentence waits for the rest; revoking a device ends its
  talk at once.
- The app as context (contract 2.2): the app sends its screen map, so app help describes the app you have; the
  riepilogo follows the current plan; Pisa can open a tab, the riepilogo, a task or AI e privacy; a server
  setting (the briefing's time and rules, reminder lead times) changes only after your yes, with Undo.
- Messages, calls and directions are offered only for the phone extensions the app granted.
- A weather card (catalog core:2, `WeatherSummary`); Google tells each device whether it started a pending
  sign-in; `pisa setup` explains the places providers.
- Logs hold no user data at any level, debug included; provider failures are logged by status only.
- AI consent covers Pisa Learn (checked again when a source is read), briefings, place research and Memoria
  notes; the server's voice provider is named in the disclosure.
- A model slot that rests is reported once an hour and counted in `/readyz`; quick model calls leave room for
  reasoning.
- `install.sh` works piped (`curl … | PISA_REPO=… PISA_VERSION=… bash`).
- App Store review mode: Pisa Learn, handoffs and server settings are off; a review database used for real
  refuses review mode again.

## [0.1.1] - 2026-11-22

- Features that are only stubs or were never built (Garmin, Polar, Withings, bank linking, PEC and the admin
  radar, the cassetto fiscale, the xAI voice) are off by default. Everything built is on. An operator turns an
  off one on with `PISA_EXPERIMENTAL` (`docs-site/experimental.md`). An off feature has no routes (404), no
  tools and no settings card, and Pisa says it isn't available on PISA instead of sending you to Settings.
- A reminder is promised only when one was set. "I'll remind you tomorrow" with only a task on the list becomes
  "it's on your list; you won't get an alert at a set time", and offers of a feature this server doesn't have
  are held back.
- One turn, one answer: a sentence is never said twice in a reply, and a continuation never repeats the reply
  it continues.
- A search for a feature that is off gets one plain answer, so Pisa stops looking.
- Messages, calls and directions are offered only to an app that can show them. Over plain HTTP Pisa gives
  you the text instead of saying "tap Send".
- Google uses your own OAuth client (Personal mode): the sign-in returns to your server, and a new account is
  confirmed before it's kept.
- The AI disclosure names the server's voice (OpenAI speech or ElevenLabs) when one is chosen, and picking a
  voice provider you haven't agreed to asks first. Pisa Learn, briefings and place research ask for AI consent
  too.
- Consent given for one set of AI providers covers a smaller set later: switching from the natural voice to
  the economy one doesn't ask again.
- The night stops once your daily or monthly AI caps are reached.
- App Store review mode (`PISA_REVIEW_MODE=1`, `docs-site/app-review.md`): a fresh demo database, review pairing
  codes for up to 3 devices for 30 days, no connectors and nothing that reaches outside the server. Review
  devices can't pair others or register Face ID keys, and `pisa pair --review --revoke` ends them all. It
  refuses to start on a database that already holds data.
- A documentation site (`docs-site/`, built with MkDocs).

## [0.1.0] - 2026-11-20

- The first public version of PISA: the server (`core/`), the push relay (`relay/`), and the device protocol
  (`protocol/`).
- Replies never contain tool-call syntax: a call the model writes as text is said as its words, or not at all.
- "What can you do" and every reply name only what this install and this client can do. A client that didn't
  pick the phone's extensions (any run over HTTP) is never offered messages, calls or directions, and an offer
  Pisa holds back takes its follow-up question with it.
- When a reply already says something isn't connected, Pisa doesn't repeat it; the notice names only what was
  claimed.
- A task title written in another language than the user's words is restated in theirs. A title they said word
  for word stays as it is.
- One message that names several tasks marks each one done ("I bought milk, bread and eggs").
- "Undo" right after Pisa added a task removes that task; it can be restored for 24 hours.
