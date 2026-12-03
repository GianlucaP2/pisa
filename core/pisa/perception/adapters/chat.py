"""Chat: one turn the owner typed in the signed app (spec 2.3 b)."""

from collections.abc import Mapping
from typing import Any

from pisa.catalog.models import Sense
from pisa.perception.adapters.common import Json, Segments, assemble, placement, text_selector
from pisa.perception.observation import normalise_text


def chat(raw: Mapping[str, Any], context: Mapping[str, Any], entry: Sense) -> Json:
    text = normalise_text(raw["text"])
    segments = Segments()
    segments.add("p1", "turn", text_selector(0, len(text)), "owner", "new", False)
    body: Json = {"id": "p1", "role": "body", "fidelity": "source", "text": text}
    if raw.get("lang"):
        body["lang"] = raw["lang"]
    said = raw["said_at"]
    ref: Json = {"revision": ""}
    if raw.get("conversation"):
        ref["thread"] = raw["conversation"]
    channel, account_class = placement(entry, "chat", context)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:chat/{raw['device']}",
        record="turn",
        subject=raw["turn_id"],
        ref=ref,
        times={"valid": {"start": said}, "captured": said, "clock": {"basis": "device"}},
        actor={"role": "owner", "ids": [{"scheme": "device", "value": raw["device"]}]},
        trust={"proof": "device_signature", "proof_ref": raw["op_id"]},
        parts=[body],
        segments=segments.items,
        adapter=("chat.turn", 1),
    )
