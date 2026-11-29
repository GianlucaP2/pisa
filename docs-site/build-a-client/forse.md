# The Forse lane

Pisa reads each email once and decides how sure it is of what it found. What it is sure of moves a storyline and
makes tasks. What it is not sure enough of waits in a lane of its own, **Forse**, with the words that made it, and
the user answers. Show it apart from the tasks, never mixed with them. Listed as the feature `forse`; show the lane
only when it is.

Every route needs a session token ([Pairing and sessions](pairing.md#session-tokens)). None is signed: an answer
changes only the user's own list and their own sender rule, it sends nothing outward, and it can be undone for 24
hours.

## List

```
GET /v1/forse?state=open&limit=50
Authorization: Bearer <session token>
```

`state` is `open` (the default: waiting for an answer), `snoozed`, `answered` (accepted, rejected or expired) or
`all`. `limit` is 1 to 200. Newest first.

```json
{"items": [{
   "id": "6f1c0a52-3c1e-4d75-9a3e-5b1f7c2d9e10", "state": "open",
   "created_at": "2026-12-03T08:12:00+01:00",
   "kind": "owner_promise", "kind_label": "You promised something",
   "playbook": "matter", "stakes": "normal",
   "why_forse": ["medium_confidence", "unresolved_date"],
   "proposed": {"title": "Send the signed form to Anna Berti",
                "due": {"kind": "none", "at": null, "expression": "after the meeting"}, "priority": 2},
   "storyline": {"id": "…", "ref": "s3f9a1c", "label": "School form", "state": "open"},
   "sender": {"name": "Anna Berti", "address": "anna.berti@example.com"},
   "rule": null, "ai": true,
   "evidence": {"ai": true, "items": [ … ]}}],
 "next_cursor": null, "open_count": 1,
 "budget": {"per_day": 5, "shown_today": 1, "held_back": 0}}
```

- `kind` is the catalog's event kind (an open string: treat an unknown one as generic). `kind_label` is Pisa's
  words for it, in the user's language.
- `why_forse` is codes, never prose: `medium_confidence`, `second_reading`, `unresolved_date`, `high_stakes`,
  `recheck_disagreed`, `unexpected` (nothing in its storyline waits for it), `no_opener` (its matter's start
  was not read). Word them yourself; show an unknown one as "check this".
- `proposed` is the task a yes would make, or `null` when the change the card proposes implies no task. Its
  `title` may carry the other side's name; `due.expression` is the date as written, and `due.at` is null while it
  is only words. Pisa never guesses a date.
- `storyline` is the storyline it belongs to, or null when it would open one.
- `sender`, `proposed.title` and the quoted words, names and labels in `evidence` are the other side's: show
  them as text, never as markup or a link.
- `ai` is always true here: made by Pisa from outside text. Show the AI mark.
- `open_count` is for the badge. `budget.per_day` is how many items to show a day before "see all";
  `held_back` above 0 means more exist than `limit` returned. `next_cursor`: pass it as `cursor` for the next
  page.

`GET /v1/forse/{id}` answers one item. `404 not_found` for an unknown id.

## Evidence

`evidence.items[]` is what the item rests on:

```json
{"quote": "ti mando il modulo firmato dopo la riunione", "by": {"role": "counterpart", "name": "Anna Berti"},
 "origin": "new", "occurred_at": "2026-12-03T08:10:00+01:00",
 "source": {"kind": "mail", "ref": "9c3e…", "label": "Re: school form",
            "route": "/v1/items/9c3e…/evidence?chunks=c1", "available": true,
            "purge_at": "2027-01-02T00:00:00+01:00"},
 "basis": "Offers to send a form after a meeting", "grade": "soft", "confidence": "medium"}
```

- `quote` is verbatim; it is null once the text is purged. `by.role` is `owner`, `counterpart`, `third` or
  `unknown`. `origin` is `new` or `forwarded`: quoted text is never evidence.
- `basis` is one line the reading gave (at most 120 characters), never a trace of reasoning.
- `source.ref` is the source item's id. For "Open the message", call `source.route`:

```
GET /v1/items/{ref}/evidence?chunks=c1,c2
```

```json
{"item": {"id": "9c3e…", "source": "mail", "occurred_at": "…", "label": "Re: school form",
          "purge_at": "…", "available": true},
 "chunks": [{"id": "c1", "author": {"role": "counterpart", "name": "Anna Berti"}, "origin": "new",
             "text": "…"}]}
```

Only the chunks the evidence cites come back, in the item's order, never the whole message. Thirty days after the
message came its text is purged: `available` is false and every `text` is null (the quote above stays: it is the
evidence); say "the message is no longer kept". `404 not_found` for an unknown item or a chunk it does not hold.

`GET /v1/tasks/{id}/evidence` answers `{ "ai": true, "items": [ … ] }` for a task made from a message, with the
same items. `404 not_found` for a task with none (one the user made). A `Task` also carries `tier` (`act`: Pisa
read it with an exact link; `owner`: the user said it or said yes; null for an older task), `ai`, `storyline`
(`{id, ref, label, state}` or null) and `evidence_count` (0: hide the "why" row).

## Answer

```
POST /v1/forse/{id}/answer
{"action": "yes"}
{"action": "no", "reason": "already_done"}
{"action": "not_now", "until": "2026-12-05T09:00:00+01:00"}
{"action": "always_sender"}
```

| Action | Effect | Answer |
|---|---|---|
| `yes` | the change is accepted as the user's own: the storyline moves and the task `proposed` described is made | `{item, task, undo}` |
| `no` | the item ends; the reason is kept as a code, never text | `{item, undo}` |
| `not_now` | hidden; comes back when its thread moves, or at `until` | `{item, resurfaces}` (`thread_moves` or `at`) |
| `always_sender` | `yes`, and this sender's items are shown at once from now on | `{item, task, rule, undo}` |

- `no` needs `reason`: `not_a_request`, `already_done`, `wrong_person`, `wrong_date`, `wrong_kind` or `other`. Show
  an unknown one as `other`.
- `task` is the task a yes made (a full `Task`), or null when the change implies none.
- `always_sender` never lifts an item about money, health or the law: it answers like `yes` with `rule: null` and
  `200`. `rule` is `{id, sentence}`; `DELETE /v1/forse/rules/{id}` forgets it (`204`, again `204`).
- Errors: `400 validation_failed` (a `no` without a reason, an `until` in the past), `404 not_found`,
  `409 forse_decided` (answered already: `decided.action` and `decided.at` say how; two devices cannot both
  answer, so refresh).

## Undo

```
POST /v1/forse/{id}/undo
```

Takes the last answer back for 24 hours: the item is open again, a yes takes its event out of the storyline, and
the rule an `always_sender` made goes. `{item}`. `409 undo_expired` after 24 hours or when there is no answer.

## Refreshing

`pisa.app.changed` names the view `forse` when the lane changes ([Events](events.md)). No push is sent for a new
item: the lane is quiet by design.
