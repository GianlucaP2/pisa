"""Calendar: one JSCalendar event per revision (spec 2.3 c). The part is the event as the source gave it;
the segments point into it by JSON Pointer. Title and place may come from an invitation: outside text."""

import copy
from collections.abc import Mapping
from typing import Any

from pisa.catalog.models import Sense
from pisa.perception.adapters.common import (
    Json,
    Segments,
    assemble,
    escape_token,
    placement,
    pointer_selector,
)

JSCALENDAR = "application/jscalendar+json"
# The channel when the context names none: the one whose data keeps the most rules (never under-labelled).
DEFAULT_CHANNEL = "google_api"


def calendar(raw: Mapping[str, Any], context: Mapping[str, Any], entry: Sense) -> Json:
    """`context.supersedes` is the earlier revision's observation id, passed by the caller (the adapter
    keeps no state); `context.channel` is `google_api`, `ms_graph` or `calendar_eventkit` (default
    `google_api`)."""
    event: Json = copy.deepcopy(dict(raw))
    account = context["account"]
    updated = event["updated"]
    pointers = [p for p in ("/start", "/title") if p[1:] in event]
    for key, place in (event.get("locations") or {}).items():
        if isinstance(place, Mapping) and "name" in place:
            pointers.append(f"/locations/{escape_token(key)}/name")
    segments = Segments()
    for pointer in pointers:
        segments.add("p1", "field", pointer_selector(pointer), "owner", "structured", True)
    ref: Json = {"revision": str(event["sequence"])}
    if context.get("supersedes"):
        ref["supersedes"] = context["supersedes"]
    if event.get("status") == "cancelled":
        ref["deleted"] = True
    channel, account_class = placement(entry, str(context.get("channel", DEFAULT_CHANNEL)), context)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:calendar/{account}",
        record="event",
        subject=event["uid"],
        ref=ref,
        times={"valid": {"start": updated}, "captured": updated, "clock": {"basis": "source_api"}},
        actor={"role": "owner", "ids": [{"scheme": "account", "value": account}]},
        trust={"proof": "source_auth"},
        parts=[{"id": "p1", "role": "record", "fidelity": "source", "media_type": JSCALENDAR, "json": event}],
        segments=segments.items,
        adapter=("calendar.jscalendar", 1),
    )
