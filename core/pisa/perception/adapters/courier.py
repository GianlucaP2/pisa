"""api.courier: a tracking record (spec 2.3 g). One `field` segment per pointer the sense's catalog entry
names (its id, `when`, facet and key pointers and its free-text pointers) that the record holds, in the
entry's order; the field map itself is not run here (that is the describe step). The free-text note stays
outside text."""

from collections.abc import Iterator, Mapping
from typing import Any

from pisa.catalog.models import MapEvent, MapKey, Sense
from pisa.perception.adapters.common import Json, Segments, assemble, placement, pointer_selector


def _resolves(doc: Any, pointer: str) -> bool:
    node = doc
    for raw in pointer.split("/")[1:]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and token in node:
            node = node[token]
        else:
            return False
    return True


def named_pointers(entry: Sense) -> Iterator[str]:
    """The JSON Pointers a catalog entry names, in its order."""
    ids = entry.ids
    for ref in (ids.subject, ids.revision, ids.valid):
        if ref is not None and ref.startswith("/"):
            yield ref
    for rule in entry.map:
        if isinstance(rule, MapEvent):
            yield from rule.when
            for facet in rule.facets:
                yield facet.pointer
        elif isinstance(rule, MapKey):
            yield rule.pointer
    yield from entry.text.free_text


def courier(raw: Mapping[str, Any], context: Mapping[str, Any], entry: Sense) -> Json:
    """`context`: `source` (the adapter instance), `revision`, `fetched_at`."""
    record = dict(raw)
    segments = Segments()
    for pointer in dict.fromkeys(named_pointers(entry)):
        if _resolves(record, pointer):
            segments.add("p1", "field", pointer_selector(pointer), "system", "structured", True)
    source = context["source"]
    channel, account_class = placement(entry, "api", context)
    return assemble(
        entry,
        channel=channel,
        account_class=account_class,
        source=source,
        record="tracking",
        subject=record["tracking_number"],
        ref={"revision": str(context["revision"])},
        times={
            "valid": {"start": record["status_time"]},
            "captured": context["fetched_at"],
            "clock": {"basis": "source_api"},
        },
        actor={"role": "system", "ids": [{"scheme": "account", "value": source.rsplit("/", 1)[-1]}]},
        trust={"proof": "source_auth"},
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
        adapter=("mcp.record", 1),
    )
