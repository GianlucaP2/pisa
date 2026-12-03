"""What every adapter shares: the observation's envelope, the segment list, the selectors and the clocks.

Adapters are pure: raw item and context in, one observation out. No file, clock, network or model is touched,
and no id is computed here except through `pisa.perception.observation` (`observation_id`).
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, get_args

from pisa.catalog.models import AccountClass, Sense
from pisa.perception.observation import (
    JSON_POINTER,
    MEDIA_FRAGMENTS,
    PDF_FRAGMENT,
    canonical,
    observation_id,
)

Json = dict[str, Any]


def text_selector(start: int, end: int) -> Json:
    return {"type": "TextPositionSelector", "start": start, "end": end}


def pointer_selector(pointer: str) -> Json:
    return {"type": "FragmentSelector", "conformsTo": JSON_POINTER, "value": pointer}


def media_selector(value: str) -> Json:
    return {"type": "FragmentSelector", "conformsTo": MEDIA_FRAGMENTS, "value": value}


def page_selector(number: int) -> Json:
    return {"type": "FragmentSelector", "conformsTo": PDF_FRAGMENT, "value": f"page={number}"}


def escape_token(token: str) -> str:
    """One JSON Pointer reference token (RFC 6901)."""
    return token.replace("~", "~0").replace("/", "~1")


def seconds(value: float) -> str:
    """A number of seconds for a `t=` fragment: at most three decimals, no trailing zeros."""
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


def parse_time(value: str) -> datetime:
    """An RFC 3339 time as a UTC datetime."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("time_without_zone")
    return moment.astimezone(UTC)


def iso(moment: datetime) -> str:
    """RFC 3339 UTC to the second, with `Z`."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Segments:
    """The segments of one observation: local ids `s1`, `s2`, ...; a span named twice is one segment."""

    def __init__(self) -> None:
        self.items: list[Json] = []
        self._seen: dict[str, str] = {}

    def add(
        self,
        part: str,
        kind: str,
        selector: Json | list[Json],
        author: str,
        origin: str,
        outside: bool,
    ) -> str:
        key = canonical([part, selector])
        if key in self._seen:
            return self._seen[key]
        sid = f"s{len(self.items) + 1}"
        self._seen[key] = sid
        self.items.append(
            {
                "id": sid,
                "part": part,
                "kind": kind,
                "selector": selector,
                "author": author,
                "origin": origin,
                "outside": outside,
            }
        )
        return sid


def placement(entry: Sense, channel: str, context: Mapping[str, Any]) -> tuple[str, str]:
    """(channel, account class) of an observation: the channel the adapter names (from its context, or its own
    fixed one), the class from `context.account_class` (default `personal`). A channel the sense does not list
    is `channel_not_allowed`; a class it does not list (`work`, until the catalog enables it) is
    `account_class_disabled`; a class that is no class at all is `account_class_unknown`."""
    account_class = context.get("account_class", "personal")
    if account_class not in get_args(AccountClass):
        raise ValueError("account_class_unknown")
    if account_class not in entry.source.account_classes:
        raise ValueError("account_class_disabled")
    if channel not in entry.source.channels:
        raise ValueError("channel_not_allowed")
    return channel, account_class


def assemble(
    entry: Sense,
    *,
    channel: str,
    account_class: str,
    source: str,
    record: str,
    subject: str,
    ref: Json,
    times: Json,
    actor: Json,
    trust: Json,
    parts: Sequence[Mapping[str, Any]],
    segments: Sequence[Json],
    descriptions: Sequence[Json] = (),
    privacy: Json | None = None,
    adapter: tuple[str, int],
) -> Json:
    """The observation: the envelope around `data`, the id from `observation_id`, the policy defaults from
    the sense's catalog entry (its retention class and its cloud ceiling)."""
    sense = entry.source.sense
    data: Json = {
        "sense": sense,
        "channel": channel,
        "account_class": account_class,
        "ref": ref,
        "times": times,
        "actor": actor,
        "trust": trust,
        "parts": list(parts),
        "segments": list(segments),
        "privacy": privacy
        if privacy is not None
        else {"people": entry.policy.people, "cloud": entry.policy.cloud},
        "retention": {"class": entry.policy.retention},
        "adapter": {"name": adapter[0], "version": adapter[1]},
    }
    if descriptions:
        data["descriptions"] = list(descriptions)
    return {
        "specversion": "1.0",
        "id": observation_id(source, subject, ref["revision"], parts, channel),
        "source": source,
        "type": f"pisa.obs.{sense}.{record}",
        "subject": subject,
        "time": times["captured"],
        "datacontenttype": "application/json",
        "dataschema": "urn:pisa:schema:observation:1",
        "data": data,
    }


def blob_part(part_id: str, role: str, blob: Mapping[str, Any]) -> Json:
    """A source blob part for the blob object of a raw item: `file` (`blobs/<sha256>`), `media_type` and
    `size` (the adapter reads no file, so the size is the item's own)."""
    digest = blob["file"].rsplit("/", 1)[-1]
    size = blob.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or len(digest) != 64:
        raise ValueError("blob_unknown")
    return {
        "id": part_id,
        "role": role,
        "fidelity": "source",
        "blob": {"mediaType": blob["media_type"], "digest": f"sha256:{digest}", "size": size},
    }
