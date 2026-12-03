"""The worked examples of the observation format (a to g, and the calendar update), each a whole observation.

Invented content only. Digests are full, ids are computed (`seal`); a test pins them. Offsets are found in the
text, not counted by hand."""

import base64
import copy
import hashlib
from typing import Any

from pydantic import SecretStr

from pisa.perception.observation import observation_id

SPEC = "urn:pisa:schema:observation:1"
# Root secrets for the blob store's tests: obviously fake (32 ASCII bytes, Fernet-shaped), never a server's.
FAKE_ROOT_SECRET = SecretStr(base64.urlsafe_b64encode(b"fake-root-secret-for-tests-only!").decode())
OTHER_FAKE_ROOT_SECRET = SecretStr(base64.urlsafe_b64encode(b"another-fake-root-secret-tests!!").decode())
RFC6901 = "https://www.rfc-editor.org/rfc/rfc6901"
FRAGS = "http://www.w3.org/TR/media-frags/"
RFC3778 = "http://tools.ietf.org/rfc/rfc3778"


def digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


def seal(obs: dict[str, Any]) -> dict[str, Any]:
    """Set `id` from the content, as the format says."""
    data = obs["data"]
    obs["id"] = observation_id(
        obs["source"], obs["subject"], data["ref"]["revision"], data["parts"], data["channel"]
    )
    return obs


def span(text: str, needle: str) -> dict[str, Any]:
    start = text.index(needle)
    return {"type": "TextPositionSelector", "start": start, "end": start + len(needle)}


def quote(exact: str) -> dict[str, Any]:
    return {"type": "TextQuoteSelector", "exact": exact}


def frag(conforms: str, value: str) -> dict[str, Any]:
    return {"type": "FragmentSelector", "conformsTo": conforms, "value": value}


def envelope(source: str, kind: str, subject: str, captured: str, data: dict[str, Any]) -> dict[str, Any]:
    return seal(
        {
            "specversion": "1.0",
            "id": "sha256:" + "0" * 64,
            "source": source,
            "type": kind,
            "subject": subject,
            "time": captured,
            "datacontenttype": "application/json",
            "dataschema": SPEC,
            "data": data,
        }
    )


def seg(
    i: int, part: str, kind: str, selector: Any, author: str, origin: str, outside: bool
) -> dict[str, Any]:
    return {
        "id": f"s{i}",
        "part": part,
        "kind": kind,
        "selector": selector,
        "author": author,
        "origin": origin,
        "outside": outside,
    }


def order_mail() -> dict[str, Any]:
    body = (
        "Hi Luca, yes, we can ship to a pickup point.\n"
        "Your order LO-48213 is confirmed: Arco desk lamp, brass, €89.00.\n\n"
        "On 11 Nov 2026 Luca wrote:\n> Can you ship to a pickup point?\n"
    )
    subject = "Re: Pickup point? Order LO-48213 confirmed"
    confirmed = "Your order LO-48213 is confirmed: Arco desk lamp, brass, €89.00."
    quoted = "On 11 Nov 2026 Luca wrote:\n> Can you ship to a pickup point?"
    return envelope(
        "pisa:mail/acct-1",
        "pisa.obs.mail.message",
        "<b7f2@lumen-oak.example>",
        "2026-11-12T08:14:09Z",
        {
            "sense": "mail",
            "channel": "google_api",
            "account_class": "personal",
            "ref": {"revision": "", "thread": "<a001@mail.example>", "parent": "<a001@mail.example>"},
            "times": {
                "valid": {"start": "2026-11-12T08:14:09Z"},
                "captured": "2026-11-12T08:14:09Z",
                "clock": {"basis": "header"},
            },
            "actor": {
                "role": "counterpart",
                "name": "Lumen & Oak",
                "ids": [
                    {"scheme": "mailto", "value": "orders@lumen-oak.example"},
                    {"scheme": "domain", "value": "lumen-oak.example"},
                ],
            },
            "trust": {"proof": "none"},
            "parts": [
                {"id": "p1", "role": "subject", "fidelity": "source", "text": subject},
                {
                    "id": "p2",
                    "role": "body",
                    "fidelity": "rendition",
                    "source_part": "1.1",
                    "lang": "en",
                    "generated_by": {"agent": "code", "name": "mail.html_to_text", "version": "5"},
                    "text": body,
                },
            ],
            "segments": [
                seg(1, "p1", "whole", span(subject, subject), "counterpart", "new", True),
                seg(
                    2,
                    "p2",
                    "sentence",
                    span(body, "Hi Luca, yes, we can ship to a pickup point."),
                    "counterpart",
                    "new",
                    True,
                ),
                seg(
                    3, "p2", "sentence", [span(body, confirmed), quote(confirmed)], "counterpart", "new", True
                ),
                seg(4, "p2", "block", span(body, quoted), "owner", "quoted", True),
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "text_30d"},
            "adapter": {"name": "mail.jmap_shape", "version": 1},
        },
    )


def chat_turn() -> dict[str, Any]:
    text = "I ordered a brass desk lamp from Lumen & Oak yesterday, it should come by Friday."
    return envelope(
        "pisa:chat/app-1",
        "pisa.obs.chat.turn",
        "turn-0007",
        "2026-11-13T07:02:11Z",
        {
            "sense": "chat",
            "channel": "chat",
            "account_class": "personal",
            "ref": {"revision": "", "thread": "conv-41"},
            "times": {
                "valid": {"start": "2026-11-13T07:02:11Z"},
                "captured": "2026-11-13T07:02:11Z",
                "clock": {"basis": "device", "offset_ms": -180},
            },
            "actor": {"role": "owner", "ids": [{"scheme": "device", "value": "iphone-1"}]},
            "trust": {"proof": "device_signature", "proof_ref": "op-5f0c"},
            "parts": [{"id": "p1", "role": "body", "fidelity": "source", "lang": "en", "text": text}],
            "segments": [seg(1, "p1", "turn", span(text, text), "owner", "new", False)],
            "privacy": {"people": "owner_only", "cloud": "allowed"},
            "retention": {"class": "owner_statement"},
            "adapter": {"name": "chat.turn", "version": 1},
        },
    )


def _event(sequence: int, updated: str, start: str) -> dict[str, Any]:
    return {
        "@type": "Event",
        "uid": "c9a1@cal.example",
        "sequence": sequence,
        "updated": updated,
        "title": "Dentist",
        "start": start,
        "timeZone": "Europe/Rome",
        "duration": "PT45M",
        "locations": {"l1": {"@type": "Location", "name": "Studio Denti, Via Example 4"}},
    }


def _calendar(revision: str, captured: str, record: dict[str, Any], supersedes: str | None) -> dict[str, Any]:
    ref: dict[str, Any] = {"revision": revision}
    if supersedes:
        ref["supersedes"] = supersedes
    fields = [(1, "/start"), (2, "/title"), (3, "/locations/l1/name")]
    return envelope(
        "pisa:calendar/cal-acct-1",
        "pisa.obs.calendar.event",
        "c9a1@cal.example",
        captured,
        {
            "sense": "calendar",
            "channel": "google_api",
            "account_class": "personal",
            "ref": ref,
            "times": {
                "valid": {"start": captured},
                "captured": captured,
                "clock": {"basis": "source_api"},
            },
            "actor": {"role": "owner", "ids": [{"scheme": "account", "value": "cal-acct-1"}]},
            "trust": {"proof": "source_auth"},
            "parts": [
                {
                    "id": "p1",
                    "role": "record",
                    "fidelity": "source",
                    "media_type": "application/jscalendar+json",
                    "json": record,
                }
            ],
            "segments": [
                seg(i, "p1", "field", frag(RFC6901, ptr), "owner", "structured", True) for i, ptr in fields
            ],
            "privacy": {"people": "none_possible", "cloud": "codes_only"},
            "retention": {"class": "structured_matter"},
            "adapter": {"name": "calendar.jscalendar", "version": 1},
        },
    )


def calendar_event() -> dict[str, Any]:
    return _calendar(
        "0", "2026-11-10T09:00:00Z", _event(0, "2026-11-10T09:00:00Z", "2026-11-20T10:30:00"), None
    )


def calendar_update() -> dict[str, Any]:
    first = calendar_event()
    return _calendar(
        "1", "2026-11-14T16:20:00Z", _event(1, "2026-11-14T16:20:00Z", "2026-11-21T09:00:00"), first["id"]
    )


def photo_glance() -> dict[str, Any]:
    pct = frag(FRAGS, "xywh=percent:0,0,100,100")
    label = frag(FRAGS, "xywh=pixel:212,640,388,214")
    code = frag(FRAGS, "xywh=pixel:236,872,340,96")
    return envelope(
        "pisa:app/iphone-1",
        "pisa.obs.photo.glance",
        "cap-0042",
        "2026-11-17T17:40:12Z",
        {
            "sense": "photo",
            "channel": "app_capture",
            "account_class": "personal",
            "ref": {"revision": ""},
            "times": {
                "valid": {"start": "2026-11-17T17:40:12Z"},
                "captured": "2026-11-17T17:40:12Z",
                "clock": {"basis": "handshake", "offset_ms": 420, "uncertainty_ms": 1500},
            },
            "actor": {"role": "owner", "ids": [{"scheme": "device", "value": "iphone-1"}]},
            "trust": {"proof": "device_signature", "proof_ref": "op-77a2"},
            "parts": [
                {
                    "id": "p1",
                    "role": "media",
                    "fidelity": "source",
                    "blob": {
                        "mediaType": "image/jpeg",
                        "digest": digest("synthetic jpeg 42"),
                        "size": 412066,
                    },
                }
            ],
            "segments": [
                seg(1, "p1", "whole", pct, "unknown", "scene", True),
                seg(2, "p1", "region", label, "unknown", "scene", True),
                seg(3, "p1", "region", code, "unknown", "scene", True),
            ],
            "descriptions": [
                {
                    "id": "d1",
                    "segment": "s2",
                    "kind": "scene_text",
                    "fidelity": "reading",
                    "partial": True,
                    "text": "Lumen & Oak\nZX-7731-2",
                    "generated_by": {"agent": "device", "name": "edge.scene_text", "version": "3"},
                    "score": 0.71,
                },
                {
                    "id": "d2",
                    "segment": "s3",
                    "kind": "decoded_code",
                    "fidelity": "decoded",
                    "json": {"symbology": "code128", "value": "ZX-7731-204", "check": "ok"},
                    "generated_by": {"agent": "device", "name": "edge.barcode", "version": "2"},
                },
                {
                    "id": "d3",
                    "segment": "s1",
                    "kind": "caption",
                    "fidelity": "reading",
                    "json": {"objects": [{"type": "box", "material": "cardboard"}]},
                    "generated_by": {"agent": "device", "name": "edge.classify", "version": "1"},
                },
            ],
            "privacy": {
                "people": "others_removed",
                "filter": {"name": "edge.people_mask", "version": "2", "result": "redacted", "regions": 1},
                "origin_tags": ["glasses"],
                "cloud": "never",
            },
            "retention": {"class": "media_short"},
            "adapter": {"name": "app.capture", "version": 1},
        },
    )


def voice_note() -> dict[str, Any]:
    return envelope(
        "pisa:app/iphone-1",
        "pisa.obs.voice.note",
        "cap-0043",
        "2026-11-17T17:41:09Z",
        {
            "sense": "voice",
            "channel": "app_capture",
            "account_class": "personal",
            "ref": {"revision": "", "thread": "conv-41"},
            "times": {
                "valid": {"start": "2026-11-17T17:41:03Z", "end": "2026-11-17T17:41:09Z"},
                "captured": "2026-11-17T17:41:09Z",
                "clock": {"basis": "device"},
            },
            "actor": {"role": "owner", "ids": [{"scheme": "device", "value": "iphone-1"}]},
            "trust": {"proof": "device_signature", "proof_ref": "op-77a9"},
            "parts": [
                {
                    "id": "p1",
                    "role": "media",
                    "fidelity": "source",
                    "blob": {"mediaType": "audio/mp4", "digest": digest("synthetic audio 43"), "size": 48211},
                }
            ],
            "segments": [seg(1, "p1", "time_span", frag(FRAGS, "t=0.2,5.8"), "owner", "new", False)],
            "descriptions": [
                {
                    "id": "d1",
                    "segment": "s1",
                    "kind": "transcript",
                    "fidelity": "reading",
                    "lang": "en",
                    "text": "The Lumen and Oak parcel arrived, but the lamp is black.",
                    "align": [[0, 3, 0.2, 0.4], [4, 9, 0.4, 0.8], [10, 13, 0.8, 0.9]],
                    "generated_by": {"agent": "device", "name": "edge.transcribe", "version": "4"},
                }
            ],
            "privacy": {"people": "owner_only", "cloud": "allowed"},
            "retention": {"class": "audio_short"},
            "adapter": {"name": "app.capture", "version": 1},
        },
    )


def invoice_mail() -> dict[str, Any]:
    subject = "Invoice 2026-1187 for order LO-48213"
    body = "Hi Luca, the invoice for your order is attached.\n"
    layer = (
        "Lumen & Oak S.r.l.\nInvoice no. 2026-1187\nOrder LO-48213\n"
        "Arco desk lamp, brass  1  €89.00\nTotal due: €89.00\n"
    )
    return envelope(
        "pisa:mail/acct-1",
        "pisa.obs.mail.message",
        "<d4e8@lumen-oak.example>",
        "2026-11-13T09:30:00Z",
        {
            "sense": "mail",
            "channel": "imap_owned",
            "account_class": "personal",
            "ref": {"revision": "", "thread": "<a001@mail.example>", "parent": "<b7f2@lumen-oak.example>"},
            "times": {
                "valid": {"start": "2026-11-13T09:30:00Z"},
                "captured": "2026-11-13T09:30:00Z",
                "clock": {"basis": "header"},
            },
            "actor": {
                "role": "counterpart",
                "name": "Lumen & Oak",
                "ids": [{"scheme": "mailto", "value": "orders@lumen-oak.example"}],
            },
            "trust": {"proof": "none"},
            "parts": [
                {"id": "p1", "role": "subject", "fidelity": "source", "text": subject},
                {
                    "id": "p2",
                    "role": "body",
                    "fidelity": "source",
                    "lang": "en",
                    "source_part": "1",
                    "text": body,
                },
                {
                    "id": "p3",
                    "role": "attachment",
                    "fidelity": "source",
                    "parent": "p2",
                    "source_part": "2",
                    "name": "invoice-2026-1187.pdf",
                    "blob": {
                        "mediaType": "application/pdf",
                        "digest": digest("synthetic pdf 1187"),
                        "size": 38112,
                    },
                },
                {
                    "id": "p4",
                    "role": "rendition",
                    "fidelity": "rendition",
                    "derived_from": "p3",
                    "generated_by": {"agent": "code", "name": "pdf.text_layer", "version": "2"},
                    "text": layer,
                },
            ],
            "segments": [
                seg(1, "p1", "whole", span(subject, subject), "counterpart", "new", True),
                seg(2, "p2", "sentence", span(body, body.strip()), "counterpart", "new", True),
                seg(
                    5,
                    "p4",
                    "sentence",
                    [span(layer, "Invoice no. 2026-1187"), quote("Invoice no. 2026-1187")],
                    "counterpart",
                    "new",
                    True,
                ),
                seg(6, "p4", "sentence", span(layer, "Order LO-48213"), "counterpart", "new", True),
                seg(7, "p4", "sentence", span(layer, "Total due: €89.00"), "counterpart", "new", True),
                seg(8, "p3", "page", frag(RFC3778, "page=1"), "counterpart", "new", True),
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "text_30d"},
            "adapter": {"name": "mail.jmap_shape", "version": 1},
        },
    )


def courier_status() -> dict[str, Any]:
    record = {
        "tracking_number": "ZX-7731-204",
        "status": "delivered",
        "status_time": "2026-11-17T14:02:00Z",
        "place": "Pickup point 12",
        "note": "Left with the shop next door",
    }
    return envelope(
        "pisa:mcp/courier-1",
        "pisa.obs.api.courier.tracking",
        "ZX-7731-204",
        "2026-11-17T14:05:31Z",
        {
            "sense": "api.courier",
            "channel": "api",
            "account_class": "personal",
            "ref": {"revision": "3"},
            "times": {
                "valid": {"start": "2026-11-17T14:02:00Z"},
                "captured": "2026-11-17T14:05:31Z",
                "clock": {"basis": "source_api"},
            },
            "actor": {"role": "system", "ids": [{"scheme": "domain", "value": "pacco-rapido.example"}]},
            "trust": {"proof": "source_auth"},
            "parts": [
                {
                    "id": "p1",
                    "role": "record",
                    "fidelity": "source",
                    "media_type": "application/json",
                    "json": record,
                }
            ],
            "segments": [
                seg(i, "p1", "field", frag(RFC6901, ptr), "system", "structured", True)
                for i, ptr in ((1, "/status"), (2, "/tracking_number"), (3, "/note"))
            ],
            "descriptions": [
                {
                    "id": "d1",
                    "segment": "s1",
                    "kind": "fields",
                    "fidelity": "rendition",
                    "json": {"event": "delivered", "key": {"name": "tracking_number", "pointer": "s2"}},
                    "generated_by": {"agent": "code", "name": "catalog.field_map", "version": "1"},
                }
            ],
            "privacy": {"people": "none_possible", "cloud": "allowed"},
            "retention": {"class": "structured_matter"},
            "adapter": {"name": "mcp.record", "version": 1},
        },
    )


EXAMPLES = {
    "a_order_mail": order_mail,
    "b_chat_turn": chat_turn,
    "c_calendar_event": calendar_event,
    "c_calendar_update": calendar_update,
    "d_photo_glance": photo_glance,
    "e_voice_note": voice_note,
    "f_invoice_mail": invoice_mail,
    "g_courier_status": courier_status,
}


def fresh(name: str) -> dict[str, Any]:
    return copy.deepcopy(EXAMPLES[name]())
