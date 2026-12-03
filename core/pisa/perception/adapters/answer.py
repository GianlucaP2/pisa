"""Answer: the user's reply to a question, or a correction, tapped in the signed app (spec 4.4, M6).

The raw item is a JSON record of codes and ids, never text: `answer_id` (the app's id of the tap: the
subject), `said_at` (RFC 3339), `device`, `op_id` (the signed device op), and either `question` (the
question's id) with `reply` (yes, no, not_now, never) and, for a contradiction, `choice` (a or b), or
`correction` (unlink, move, split, merge, forget) with the ids it names (`edge`, `matter`, `node`, `a`, `b`).
The record is one `record` part; each of those fields it holds is one `field` segment, the user's own new
words (`author = owner`, `origin = new`, not outside: an `owner_proven` capture's new text). The core sets
its trust to `owner_proven` from the device signature (spec 2.2 rule 3).
"""

from collections.abc import Mapping
from typing import Any

from pisa.catalog.models import Sense
from pisa.perception.adapters.common import Json, Segments, assemble, placement, pointer_selector

FIELDS = ("question", "reply", "choice", "correction", "edge", "matter", "node", "a", "b")
REPLIES = ("yes", "no", "not_now", "never")
CORRECTIONS = ("unlink", "move", "split", "merge", "forget")


def answer(raw: Mapping[str, Any], context: Mapping[str, Any], entry: Sense) -> Json:
    record = {k: raw[k] for k in ("answer_id", "said_at", *FIELDS) if k in raw}
    if not all(isinstance(v, str) for v in record.values()):
        raise ValueError("raw_item_invalid")
    if ("question" in record) == ("correction" in record):
        raise ValueError("answer_shape")
    if "question" in record and record.get("reply") not in REPLIES:
        raise ValueError("answer_reply_unknown")
    if "correction" in record and record["correction"] not in CORRECTIONS:
        raise ValueError("answer_correction_unknown")
    if record.get("choice") not in (None, "a", "b"):
        raise ValueError("answer_choice_unknown")
    segments = Segments()
    for name in FIELDS:
        if name in record:
            segments.add("p1", "field", pointer_selector(f"/{name}"), "owner", "new", False)
    said = record["said_at"]
    channel, account_class = placement(entry, "app_capture", context)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=f"pisa:app/{raw['device']}",
        record="answer" if "question" in record else "correction",
        subject=record["answer_id"],
        ref={"revision": ""},
        times={"valid": {"start": said}, "captured": said, "clock": {"basis": "device"}},
        actor={"role": "owner", "ids": [{"scheme": "device", "value": raw["device"]}]},
        trust={"proof": "device_signature", "proof_ref": raw["op_id"]},
        parts=[
            {
                "id": "p1",
                "role": "record",
                "fidelity": "source",
                "media_type": "application/json",
                "json": record,
            }
        ],
        segments=segments.items,
        adapter=("app.answer", 1),
    )
