"""Voice: a push-to-talk note from the signed app (spec 2.3 e). The audio is a blob part, the speech one
`time_span` segment, the words a `transcript` description (a reading) with their alignment."""

from collections.abc import Mapping
from typing import Any

from pisa.catalog.models import Sense
from pisa.perception.adapters.common import (
    Json,
    Segments,
    assemble,
    blob_part,
    media_selector,
    placement,
    seconds,
)


def voice(raw: Mapping[str, Any], context: Mapping[str, Any], entry: Sense) -> Json:
    audio = raw["audio"]
    t0, t1 = raw["speech"]
    transcript = raw["transcript"]
    engine = transcript["engine"]
    segments = Segments()
    sid = segments.add(
        "p1", "time_span", media_selector(f"t={seconds(t0)},{seconds(t1)}"), "owner", "new", False
    )
    description: Json = {
        "id": "d1",
        "segment": sid,
        "kind": "transcript",
        "fidelity": "reading",
        "text": transcript["text"],
        "align": transcript["align"],
        "generated_by": {"agent": "device", "name": engine["name"], "version": engine["version"]},
    }
    if transcript.get("lang"):
        description["lang"] = transcript["lang"]
    ref: Json = {"revision": ""}
    if raw.get("conversation"):
        ref["thread"] = raw["conversation"]
    channel, account_class = placement(entry, "app_capture", context)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:voice/{raw['device']}",
        record="note",
        subject=raw["capture_id"],
        ref=ref,
        times={
            "valid": {"start": raw["started"], "end": raw["ended"]},
            "captured": raw["ended"],
            "clock": {"basis": "device"},
        },
        actor={"role": "owner", "ids": [{"scheme": "device", "value": raw["device"]}]},
        trust={"proof": "device_signature", "proof_ref": raw["op_id"]},
        parts=[blob_part("p1", "media", audio)],
        segments=segments.items,
        descriptions=[description],
        adapter=("app.capture", 1),
    )
