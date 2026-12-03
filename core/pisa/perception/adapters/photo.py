"""Photo: a glasses capture (spec 2.3 d). The capture act is the owner's; everything in the picture is outside
text. Each reading is a description of a `region` segment; a caption describes the whole picture. A
`decoded_code` is `decoded` only when its own check is ok, else a `reading`."""

from collections.abc import Mapping
from typing import Any

from pisa.catalog.models import Sense
from pisa.perception.adapters.common import (
    Json,
    Segments,
    assemble,
    blob_part,
    media_selector,
    parse_time,
    placement,
)

# The phone's clock handshake is good to about this much (spec 2.3 d); the raw item carries no figure.
HANDSHAKE_UNCERTAINTY_MS = 1500


def _fidelity(reading: Mapping[str, Any]) -> str:
    if reading["kind"] == "decoded_code" and (reading.get("json") or {}).get("check") == "ok":
        return "decoded"
    return "reading"


def photo(raw: Mapping[str, Any], context: Mapping[str, Any], entry: Sense) -> Json:
    image = raw["image"]
    flt = raw.get("filter")  # a frame with no filter result is still described: the validator refuses it
    taken, received = raw["taken"], raw["received"]
    segments = Segments()
    whole = segments.add("p1", "whole", media_selector("xywh=percent:0,0,100,100"), "unknown", "scene", True)
    descriptions: list[Json] = []
    for reading in raw["readings"]:
        if reading["kind"] == "caption":
            target = whole
        else:
            x, y, w, h = reading["region"]
            target = segments.add(
                "p1", "region", media_selector(f"xywh=pixel:{x},{y},{w},{h}"), "unknown", "scene", True
            )
        engine = reading["engine"]
        description: Json = {
            "id": f"d{len(descriptions) + 1}",
            "segment": target,
            "kind": reading["kind"],
            "fidelity": _fidelity(reading),
            "generated_by": {"agent": "device", "name": engine["name"], "version": engine["version"]},
        }
        for key in ("text", "json"):
            if key in reading:
                description[key] = reading[key]
        if reading.get("partial"):
            description["partial"] = True
        if "score" in reading:
            description["score"] = reading["score"]
        descriptions.append(description)

    offset_ms = round((parse_time(received) - parse_time(taken)).total_seconds() * 1000)
    redacted = flt is not None and flt["result"] == "redacted"
    privacy: Json = {"people": "others_removed" if redacted else "owner_only", "cloud": entry.policy.cloud}
    if flt is not None:
        privacy["filter"] = {
            "name": flt["name"],
            "version": flt["version"],
            "result": flt["result"],
            "regions": flt["regions"],
        }
    if raw.get("tags"):
        privacy["origin_tags"] = list(raw["tags"])
    channel, account_class = placement(entry, "app_capture", context)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:photo/{raw['device']}",
        record="glance",
        subject=raw["capture_id"],
        ref={"revision": ""},
        times={
            "valid": {"start": taken},
            "captured": taken,
            "clock": {
                "basis": "handshake",
                "offset_ms": offset_ms,
                "uncertainty_ms": HANDSHAKE_UNCERTAINTY_MS,
            },
        },
        actor={"role": "owner", "ids": [{"scheme": "device", "value": raw["device"]}]},
        trust={"proof": "device_signature", "proof_ref": raw["op_id"]},
        parts=[blob_part("p1", "media", image)],
        segments=segments.items,
        descriptions=descriptions,
        privacy=privacy,
        adapter=("app.capture", 1),
    )
