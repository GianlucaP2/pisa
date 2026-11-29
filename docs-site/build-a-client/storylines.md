# Storylines

A storyline is one thing Pisa follows from the mail: a sale, a purchase, a refund, an appointment, a request. It
has a state, the user's next move, and the words that moved it. These routes are read only. Listed as the feature
`storylines`; refresh on `pisa.app.changed` with the view `storylines`.

```
GET /v1/storylines?state=open&limit=50
GET /v1/storylines/{id}
```

`state` is `open` (the default: open or waiting), `closed` or `all`. Most recently moved first; `next_cursor`
is passed back as `cursor`.

```json
{"storylines": [{
   "id": "5b0a…", "ref": "s5b0a1c", "playbook": "marketplace_sale", "playbook_label": "sale",
   "key": "ORD-12345", "counterpart": "Mercatino Nova", "state": "open", "standing": "confirmed",
   "waiting_on": "owner",
   "next_move": {"key": "ship", "label": "ship", "task_id": "0b4e…"},
   "dates": [{"kind": "last_event", "at": "2026-12-03T08:10:00+01:00"}],
   "last_evidence": { … }, "source": "mail", "ai": true}],
 "next_cursor": null}
```

- `state` is `open`, `waiting`, `done` or `cancelled`; `waiting_on` is `owner`, `other` or `none`.
- `standing` is `confirmed`, or `provisional`: Pisa is not sure of the reading it rests on and nothing has
  confirmed it yet. Its actions are proposals, it closes nothing, and its question is in the
  [Forse lane](forse.md). Show it as tentative.
- `dates[].kind` is `last_event`, `not_before` or `window_closes`.
- `key` and `counterpart` are the other side's words: show them as text, never as markup or a link.
- `last_evidence` is an item of the [evidence](forse.md#evidence); `ai` is always true.

The detail adds `events`, in order, the ones the user took back included and marked with `undone_at`; an event
with `proposed: true` is a proposal on the card, not yet part of the storyline. An event with `pending` set is
evidence that waits on the storyline and moved nothing: `pending` is the code of why (`unexpected`,
`medium_confidence`, `provisional`, `nothing_changed` for a message that only was read, ...; show an unknown one
as "check this"). `404 not_found` for an unknown id.
