# Notices

A notice is something Pisa means to say to the user and has not yet said: a message stored and not yet
delivered, one held back by quiet mode, or an alert the phone holds itself (the schedule of
[local notifications](notify.md)). A client lists them and lets the user cancel one. Listed as the feature
`notices`; show the screen only when it is.

Both routes need a session token ([Pairing and sessions](pairing.md#session-tokens)). No signature: cancelling
only stops something.

## List

```
GET /v1/notices?state=pending&limit=50
Authorization: Bearer <session token>
```

`state` is `pending` (the default: stored, not yet delivered), `held` (kept back by quiet mode), `scheduled`
(alerts the phone holds itself) or `all`. `limit` is 1 to 200. Soonest first.

```json
{"notices": [{"id": "6f1c0a52-3c1e-4d75-9a3e-5b1f7c2d9e10", "kind": "reminder",
              "text": "Call the dentist", "priority": "normal", "state": "queued",
              "fire_at": "2026-12-04T09:00:00+01:00", "device_id": null,
              "created_at": "2026-12-03T18:20:00+01:00",
              "source": {"kind": "reminder", "id": "0b4e6c9a-1d2f-4a8b-8c3d-7e5f9a1b2c3d"}}],
 "next_cursor": null}
```

- `state` of a notice is `queued`, `held` or `scheduled_on_phone`. The id of a phone alert starts with `local:`.
- `text` is Pisa's wording and may carry words from outside (a task's title taken from a mail): show it as a
  quotation, never as markup or a link.
- `fire_at` is when it goes out, in the server's zone. `created_at` is null for an alert on the phone.
- `source` says what it is about: a `reminder` or `task` by its id, an `event` or a `trip` by the phone's own
  id for it, or a `check_in`; null when it is about nothing else.
- `next_cursor`: pass it as `cursor` for the next page; null when that was the last.

## Cancel

```
DELETE /v1/notices/{id}
```

`204`. A stored or held notice is closed as never delivered. An alert on the phone (`local:<id>`) is left out of
the next schedule, so the server sends a `pisa.notify.cancel` for it and the phone clears it. Cancelling never
closes or deletes the task, event or reminder behind it. A repeat of a cancel that went through is `204` again.

- `404 not_found`: no such notice (or the alert is no longer on the phone).
- `409 notice_delivered`: it already reached the user; refresh the list.
