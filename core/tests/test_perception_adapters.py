"""The adapters (T0.3): each on a small inline raw item, and what makes them safe."""

import io
import json
import re
import shutil
from collections.abc import Mapping
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pypdf
import pytest

from pisa.catalog import BUILTIN_ROOT, load
from pisa.perception.adapters import observe
from pisa.perception.observation import observation_id, validate

CATALOG = load()
OWNER = "luca@mail.example"
SHOP = "orders@shop.example"
BLOB = "blobs/" + "ab" * 32


def _check(obs: Mapping[str, Any]) -> None:
    assert validate(obs, CATALOG) == []


def _mail(
    *,
    sender: str = SHOP,
    subject: str = "Order confirmed",
    text: str | None = "Your order is confirmed.\nIt ships on Friday.\n",
    html: str | None = None,
    reply: bool = True,
    attach: bytes | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = f"Shop <{sender}>"
    msg["To"] = "Luca <luca@mail.example>"
    msg["Subject"] = subject
    msg["Date"] = "Thu, 12 Nov 2026 08:14:09 +0000"
    msg["Message-ID"] = "<m1@shop.example>"
    if reply:
        msg["In-Reply-To"] = "<q0@mail.example>"
        msg["References"] = "<q0@mail.example>"
    if text is not None:
        msg.set_content(text)
        if html is not None:
            msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(html or "", subtype="html")
    if attach is not None:
        msg.add_attachment(attach, maintype="application", subtype="pdf", filename="doc.pdf")
    return msg.as_bytes(policy=policy.SMTP)


def _mail_ctx(folder: str = "inbox") -> dict[str, Any]:
    return {"account": "acct-1", "owner_addresses": [OWNER], "folder": folder}


def _text_of(obs: Mapping[str, Any], seg: Mapping[str, Any]) -> str:
    part = next(p for p in obs["data"]["parts"] if p["id"] == seg["part"])
    sel = seg["selector"]
    sel = sel[0] if isinstance(sel, list) else sel
    return part["text"][sel["start"] : sel["end"]]


def _pdf(text: str | None) -> bytes:
    """A one-page PDF: with a text layer when `text` is given, else a blank page (a scan has no text)."""
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(300, 300)
    if text is not None:
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 250 Td ({text}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


# -- mail ---------------------------------------------------------------------------------------------------


def test_mail_plain_body_segments_resolve_to_exact_text() -> None:
    obs = observe("mail", _mail(), _mail_ctx(), CATALOG)
    _check(obs)
    assert obs["type"] == "pisa.obs.mail.message"
    assert obs["data"]["ref"] == {
        "revision": "",
        "thread": "<q0@mail.example>",
        "parent": "<q0@mail.example>",
    }
    segs = obs["data"]["segments"]
    assert [s["part"] for s in segs] == ["p1", "p2"]
    assert _text_of(obs, segs[0]) == "Order confirmed"
    assert _text_of(obs, segs[1]) == "Your order is confirmed.\nIt ships on Friday."
    assert obs["data"]["times"]["clock"] == {"basis": "header"}
    assert obs["data"]["trust"] == {"proof": "none"}


@pytest.mark.parametrize(
    ("message", "body", "html", "want"),
    [
        ("de", None, False, ("de", "de")),  # the message's language, on the subject and the body
        (None, None, False, (None, None)),  # none: untagged, the reader's lazy order applies
        ("de", "it", True, ("de", "it")),  # the plain part names its own (a multipart/alternative body)
        ("de, en", None, False, (None, None)),  # a list of several names none
        ("x-klingon", None, False, (None, None)),  # not a language tag's shape
        ("en-GB", None, False, ("en-GB", "en-GB")),
    ],
)
def test_mail_parts_take_the_language_content_language_names(
    message: str | None, body: str | None, html: bool, want: tuple[str | None, str | None]
) -> None:
    raw = EmailMessage()
    raw["From"] = f"Shop <{SHOP}>"
    raw["To"] = "Luca <luca@mail.example>"
    raw["Subject"] = "Bestellung"
    raw["Date"] = "Thu, 12 Nov 2026 08:14:09 +0000"
    raw["Message-ID"] = "<m1@shop.example>"
    raw.set_content("Ihre Bestellung ist bestätigt.\n")
    if html:
        raw.add_alternative("<p>Ihre Bestellung ist bestätigt.</p>", subtype="html")
    if body is not None:
        next(p for p in raw.walk() if p.get_content_type() == "text/plain")["Content-Language"] = body
    if message is not None:
        raw["Content-Language"] = message
    obs = observe("mail", raw.as_bytes(policy=policy.SMTP), _mail_ctx(), CATALOG)
    _check(obs)
    parts = obs["data"]["parts"]
    assert (parts[0].get("lang"), parts[1].get("lang")) == want


def test_mail_crlf_and_non_ascii_are_counted_in_code_points() -> None:
    raw = _mail(text="Costs €89.00 today.\nIt is brass.\n", reply=False)
    obs = observe("mail", raw, _mail_ctx(), CATALOG)
    _check(obs)
    body = obs["data"]["parts"][1]["text"]
    assert "\r" not in body
    seg = obs["data"]["segments"][1]
    assert _text_of(obs, seg) == "Costs €89.00 today.\nIt is brass."
    assert seg["selector"]["end"] == len("Costs €89.00 today.\nIt is brass.")


def test_mail_html_only_body_is_a_rendition_with_a_generator() -> None:
    raw = _mail(
        text=None, html="<html><body><p>Hello Luca.</p><p>Your parcel is on its way.</p></body></html>"
    )
    obs = observe("mail", raw, _mail_ctx(), CATALOG)
    _check(obs)
    body = obs["data"]["parts"][1]
    assert body["fidelity"] == "rendition"
    assert body["generated_by"]["agent"] == "code"
    assert body["generated_by"]["name"] == "mail.html_to_text"
    assert body["generated_by"]["input"].startswith("sha256:")
    texts = [_text_of(obs, s) for s in obs["data"]["segments"] if s["part"] == "p2"]
    assert texts == ["Hello Luca.", "Your parcel is on its way."]


def test_quoted_owner_line_stays_quoted_and_outside() -> None:
    text = "Yes, we can.\n\nOn 11 Nov 2026 Luca wrote:\n> Can you ship to a pickup point?\n"
    obs = observe("mail", _mail(text=text), _mail_ctx(), CATALOG)
    _check(obs)
    quoted = [s for s in obs["data"]["segments"] if s["origin"] == "quoted" and s["part"] == "p2"]
    assert quoted, "the quote is cut"
    assert all(s["outside"] for s in quoted)
    assert (
        "Can you ship"
        in obs["data"]["parts"][1]["text"][quoted[0]["selector"]["start"] : quoted[0]["selector"]["end"]]
    )
    new = [s for s in obs["data"]["segments"] if s["origin"] == "new" and s["part"] == "p2"]
    assert [_text_of(obs, s) for s in new] == ["Yes, we can."]


def test_quote_in_a_sent_mail_is_outside_even_when_the_user_sent_it() -> None:
    text = "Thanks, noted.\n\nOn 11 Nov 2026 Shop wrote:\n> Your order is confirmed.\n"
    obs = observe("mail", _mail(sender=OWNER, text=text), _mail_ctx("sent"), CATALOG)
    _check(obs)
    by_origin = {s["origin"]: s for s in obs["data"]["segments"] if s["part"] == "p2"}
    assert by_origin["new"]["outside"] is False
    assert by_origin["quoted"]["outside"] is True


def test_account_sent_mail_new_text_is_not_outside() -> None:
    obs = observe(
        "mail",
        _mail(sender=OWNER, text="Can you ship to a pickup point?\n", reply=False),
        _mail_ctx("sent"),
        CATALOG,
    )
    _check(obs)
    assert obs["data"]["trust"] == {"proof": "account_sent", "proof_ref": "acct-1"}
    assert obs["data"]["actor"]["role"] == "owner"
    assert [s["outside"] for s in obs["data"]["segments"]] == [False, False]


def test_the_owner_address_in_the_inbox_proves_nothing() -> None:
    obs = observe("mail", _mail(sender=OWNER), _mail_ctx("inbox"), CATALOG)
    _check(obs)
    assert obs["data"]["trust"] == {"proof": "none"}
    assert obs["data"]["actor"]["role"] == "counterpart"
    assert all(s["outside"] for s in obs["data"]["segments"])


CARRIER = "tracking@parcels.example"


def _authors(obs: Mapping[str, Any]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for s in obs["data"]["segments"]:
        out.setdefault(s["origin"], set()).add(s["author"])
    return out


def test_a_carriers_mail_is_a_third_partys_by_its_declared_domain() -> None:
    text = "Your parcel is on its way.\n\nOn 11 Nov 2026 Luca wrote:\n> Which day will it come?\n"
    ctx = {**_mail_ctx(), "carrier_domains": ["parcels.example"]}
    obs = observe("mail", _mail(sender=CARRIER, text=text), ctx, CATALOG)
    _check(obs)
    plain = observe("mail", _mail(sender=CARRIER, text=text), _mail_ctx(), CATALOG)
    assert obs["data"]["actor"]["role"] == "third_party" and plain["data"]["actor"]["role"] == "counterpart"
    assert _authors(obs)["new"] == {"third_party"} and _authors(plain)["new"] == {"counterpart"}
    # what the carrier quotes keeps the cut's author: only the sender's own words change
    assert _authors(obs)["quoted"] == _authors(plain)["quoted"] != {"third_party"}


@pytest.mark.parametrize(
    ("sender", "role"),
    [
        ("notice@eu.parcels.example", "third_party"),  # a subdomain of the declared domain
        ("Tracking@PARCELS.example", "third_party"),  # domains compare without case
        ("help@notparcels.example", "counterpart"),  # a look-alike that only ends with the same letters
        ("orders@shop.example", "counterpart"),
    ],
)
def test_only_the_declared_domain_and_its_subdomains_are_the_carrier(sender: str, role: str) -> None:
    ctx = {**_mail_ctx(), "carrier_domains": ["parcels.example"]}
    obs = observe("mail", _mail(sender=sender, reply=False), ctx, CATALOG)
    _check(obs)
    assert obs["data"]["actor"]["role"] == role
    assert {s["author"] for s in obs["data"]["segments"]} == {role}


def test_the_users_own_sent_mail_is_never_a_carriers() -> None:
    ctx = {**_mail_ctx("sent"), "carrier_domains": ["mail.example"]}
    obs = observe("mail", _mail(sender=OWNER, reply=False), ctx, CATALOG)
    assert obs["data"]["actor"]["role"] == "owner"
    assert {s["author"] for s in obs["data"]["segments"]} == {"owner"}


def test_signature_is_cut_and_outside() -> None:
    text = "Hello.\n\n-- \nShop team\nshop.example\n"
    obs = observe("mail", _mail(text=text, reply=False), _mail_ctx(), CATALOG)
    _check(obs)
    sig = [s for s in obs["data"]["segments"] if s["origin"] == "signature"]
    assert [_text_of(obs, s) for s in sig] == ["Shop team\nshop.example"]
    assert sig[0]["outside"] is True


def test_pdf_text_layer_is_a_rendition_with_line_and_page_segments() -> None:
    obs = observe("mail", _mail(attach=_pdf("Invoice no. 2026-1187")), _mail_ctx(), CATALOG)
    _check(obs)
    parts = {p["id"]: p for p in obs["data"]["parts"]}
    assert parts["p3"]["role"] == "attachment" and parts["p3"]["parent"] == "p2"
    assert parts["p3"]["blob"]["mediaType"] == "application/pdf" and parts["p3"]["name"] == "doc.pdf"
    assert parts["p4"]["fidelity"] == "rendition" and parts["p4"]["derived_from"] == "p3"
    assert parts["p4"]["generated_by"]["name"] == "pdf.text_layer"
    lines = [_text_of(obs, s) for s in obs["data"]["segments"] if s["part"] == "p4"]
    assert lines == ["Invoice no. 2026-1187"]
    pages = [s for s in obs["data"]["segments"] if s["part"] == "p3"]
    assert [s["selector"]["value"] for s in pages] == ["page=1"] and pages[0]["kind"] == "page"


def test_scanned_pdf_has_page_segments_and_no_rendition() -> None:
    obs = observe("mail", _mail(attach=_pdf(None)), _mail_ctx(), CATALOG)
    _check(obs)
    assert [p["id"] for p in obs["data"]["parts"]] == ["p1", "p2", "p3"]
    assert [s["selector"]["value"] for s in obs["data"]["segments"] if s["part"] == "p3"] == ["page=1"]


def test_mail_without_a_date_is_refused_with_a_code() -> None:
    raw = _mail().replace(b"Date: Thu, 12 Nov 2026 08:14:09 +0000\r\n", b"")
    with pytest.raises(ValueError, match=r"^mail_date_invalid$"):
        observe("mail", raw, _mail_ctx(), CATALOG)


# -- chat ---------------------------------------------------------------------------------------------------

CHAT = {
    "turn_id": "t-1",
    "conversation": "conv-41",
    "said_at": "2026-11-13T07:02:11Z",
    "text": "I ordered a brass desk lamp from Lumen & Oak yesterday, it should come by Friday.",
    "lang": "en",
    "device": "iphone-1",
    "op_id": "op-5f0c",
}


def test_chat_turn_matches_the_spec_example_shape() -> None:
    obs = observe("chat", CHAT, {}, CATALOG)
    _check(obs)
    data = obs["data"]
    assert obs["subject"] == "t-1" and obs["type"] == "pisa.obs.chat.turn" and obs["time"] == CHAT["said_at"]
    assert data["ref"] == {"revision": "", "thread": "conv-41"}
    assert data["trust"] == {"proof": "device_signature", "proof_ref": "op-5f0c"}
    assert data["actor"] == {"role": "owner", "ids": [{"scheme": "device", "value": "iphone-1"}]}
    assert data["times"]["clock"] == {"basis": "device"}
    (seg,) = data["segments"]
    assert seg["kind"] == "turn" and seg["outside"] is False and seg["origin"] == "new"
    assert seg["selector"] == {"type": "TextPositionSelector", "start": 0, "end": 81}
    assert data["privacy"] == {"people": "owner_only", "cloud": "allowed"}
    assert data["retention"] == {"class": "owner_statement"}


def test_chat_accepts_bytes_and_text_and_the_id_is_stable() -> None:
    a = observe("chat", CHAT, {}, CATALOG)
    b = observe("chat", json.dumps(CHAT).encode(), {}, CATALOG)
    assert a == b


# -- calendar -----------------------------------------------------------------------------------------------

EVENT = {
    "@type": "Event",
    "uid": "c9a1@cal.example",
    "sequence": 0,
    "updated": "2026-11-10T09:00:00Z",
    "title": "Dentist",
    "start": "2026-11-20T10:30:00",
    "timeZone": "Europe/Rome",
    "duration": "PT45M",
    "locations": {"l1": {"@type": "Location", "name": "Studio Denti, Via Example 4"}},
}
CAL = {"account": "cal-acct-1", "fetched_at": "2026-11-10T09:00:00Z"}


def test_calendar_event_and_its_revision() -> None:
    first = observe("calendar", EVENT, CAL, CATALOG)
    _check(first)
    assert first["data"]["ref"] == {"revision": "0"}
    assert [s["selector"]["value"] for s in first["data"]["segments"]] == [
        "/start",
        "/title",
        "/locations/l1/name",
    ]
    assert all(
        s["kind"] == "field" and s["outside"] and s["origin"] == "structured"
        for s in first["data"]["segments"]
    )
    assert first["data"]["privacy"] == {"people": "none_possible", "cloud": "codes_only"}
    update = {**EVENT, "sequence": 1, "updated": "2026-11-14T16:20:00Z", "start": "2026-11-21T09:00:00"}
    second = observe("calendar", update, {**CAL, "supersedes": first["id"]}, CATALOG)
    _check(second)
    assert second["data"]["ref"] == {"revision": "1", "supersedes": first["id"]}
    assert second["subject"] == first["subject"] and second["id"] != first["id"]
    assert second["time"] == "2026-11-14T16:20:00Z"


def test_calendar_pointer_tokens_are_escaped() -> None:
    event = {**EVENT, "locations": {"a/b": {"name": "Somewhere"}}}
    obs = observe("calendar", event, CAL, CATALOG)
    _check(obs)
    assert obs["data"]["segments"][-1]["selector"]["value"] == "/locations/a~1b/name"


# -- voice and photo ----------------------------------------------------------------------------------------

VOICE = {
    "capture_id": "v-1",
    "device": "iphone-1",
    "op_id": "op-77a9",
    "started": "2026-11-17T17:41:02.402Z",
    "ended": "2026-11-17T17:41:09Z",
    "audio": {"file": BLOB, "media_type": "audio/wav", "size": 1234},
    "speech": [0.2, 6.398],
    "transcript": {
        "text": "Il pacco di Lumen e Oak e arrivato.",
        "lang": "it",
        "align": [[0, 2, 0.2, 0.446], [3, 8, 0.486, 0.832]],
        "engine": {"name": "edge.transcribe", "version": "0"},
    },
}


def test_voice_note_is_a_time_span_with_an_aligned_transcript() -> None:
    obs = observe("voice", VOICE, {}, CATALOG)
    _check(obs)
    data = obs["data"]
    assert data["parts"] == [
        {
            "id": "p1",
            "role": "media",
            "fidelity": "source",
            "blob": {"mediaType": "audio/wav", "digest": "sha256:" + "ab" * 32, "size": 1234},
        }
    ]
    (seg,) = data["segments"]
    assert (
        seg["kind"] == "time_span" and seg["selector"]["value"] == "t=0.2,6.398" and seg["outside"] is False
    )
    (desc,) = data["descriptions"]
    assert desc["kind"] == "transcript" and desc["fidelity"] == "reading" and desc["segment"] == seg["id"]
    assert desc["align"] == VOICE["transcript"]["align"] and desc["lang"] == "it"
    assert data["times"]["valid"] == {"start": "2026-11-17T17:41:02.402Z", "end": "2026-11-17T17:41:09Z"}
    assert data["times"]["captured"] == "2026-11-17T17:41:09Z"


def test_a_blob_with_no_known_size_is_refused() -> None:
    with pytest.raises(ValueError, match=r"^blob_unknown$"):
        observe("voice", {**VOICE, "audio": {"file": BLOB, "media_type": "audio/wav"}}, {}, CATALOG)


def _photo(
    *, check: str = "ok", filter_result: str = "clean", received: str = "2026-11-17T17:40:12Z"
) -> dict[str, Any]:
    return {
        "capture_id": "p-1",
        "device": "iphone-1",
        "op_id": "op-77a2",
        "taken": "2026-11-17T17:40:12Z",
        "received": received,
        "image": {"file": BLOB, "media_type": "image/png", "size": 99},
        "filter": {"name": "edge.people_mask", "version": "0", "result": filter_result, "regions": 1},
        "readings": [
            {
                "region": [199, 359, 614, 316],
                "kind": "scene_text",
                "text": "Lumen & Oak\nZX-7731-2",
                "partial": True,
                "score": 0.71,
                "engine": {"name": "edge.scene_text", "version": "0"},
            },
            {
                "region": [273, 512, 472, 104],
                "kind": "decoded_code",
                "json": {"symbology": "code128", "value": "ZX-7731-204", "check": check},
                "partial": False,
                "score": 1.0,
                "engine": {"name": "edge.barcode", "version": "0"},
            },
            {
                "region": [0, 0, 1024, 768],
                "kind": "caption",
                "json": {"objects": [{"type": "box"}]},
                "partial": False,
                "score": 1.0,
                "engine": {"name": "edge.classify", "version": "0"},
            },
        ],
        "tags": ["glasses"],
    }


def test_photo_has_a_whole_segment_a_region_per_reading_and_descriptions() -> None:
    obs = observe("photo", _photo(), {}, CATALOG)
    _check(obs)
    data = obs["data"]
    segs = data["segments"]
    assert [s["kind"] for s in segs] == ["whole", "region", "region"]
    assert [s["selector"]["value"] for s in segs] == [
        "xywh=percent:0,0,100,100",
        "xywh=pixel:199,359,614,316",
        "xywh=pixel:273,512,472,104",
    ]
    assert all(s["outside"] and s["origin"] == "scene" for s in segs)
    d1, d2, d3 = data["descriptions"]
    assert (d1["kind"], d1["fidelity"], d1["partial"], d1["segment"]) == ("scene_text", "reading", True, "s2")
    assert (d2["kind"], d2["fidelity"], d2["segment"]) == ("decoded_code", "decoded", "s3")
    assert (d3["kind"], d3["segment"]) == ("caption", "s1")
    assert data["privacy"]["origin_tags"] == ["glasses"] and data["privacy"]["cloud"] == "never"
    assert data["privacy"]["filter"] == {
        "name": "edge.people_mask",
        "version": "0",
        "result": "clean",
        "regions": 1,
    }
    assert data["trust"] == {"proof": "device_signature", "proof_ref": "op-77a2"}


def test_a_failed_barcode_check_makes_the_code_a_reading() -> None:
    obs = observe("photo", _photo(check="bad"), {}, CATALOG)
    _check(obs)
    code = next(d for d in obs["data"]["descriptions"] if d["kind"] == "decoded_code")
    assert code["fidelity"] == "reading"


def test_photo_clock_is_a_handshake_with_the_measured_offset() -> None:
    obs = observe("photo", _photo(received="2026-11-17T17:40:13Z"), {}, CATALOG)
    _check(obs)
    clock = obs["data"]["times"]["clock"]
    assert clock["basis"] == "handshake" and clock["offset_ms"] == 1000 and clock["uncertainty_ms"] > 0
    assert obs["data"]["times"]["captured"] == "2026-11-17T17:40:12Z"


def test_a_redacted_frame_says_others_removed() -> None:
    obs = observe("photo", _photo(filter_result="redacted"), {}, CATALOG)
    _check(obs)
    assert obs["data"]["privacy"]["people"] == "others_removed"


# -- api.courier --------------------------------------------------------------------------------------------

COURIER = {
    "tracking_number": "ZX-7731-204",
    "status": "delivered",
    "status_time": "2026-11-17T14:02:00Z",
    "place": "Pickup point 12",
    "note": "Left with the shop next door",
}
COURIER_CTX = {"source": "pisa:mcp/courier-1", "revision": "3", "fetched_at": "2026-11-17T14:05:31Z"}


def test_courier_record_has_a_field_segment_per_named_pointer() -> None:
    obs = observe("api.courier", COURIER, COURIER_CTX, CATALOG)
    _check(obs)
    data = obs["data"]
    assert obs["type"] == "pisa.obs.api.courier.tracking" and obs["subject"] == "ZX-7731-204"
    assert obs["source"] == "pisa:mcp/courier-1" and data["ref"] == {"revision": "3"}
    # the entry names /tracking_number, /status_time (ids), /status, /place, and /note (free text);
    # /revision is named too but the record has none
    assert [s["selector"]["value"] for s in data["segments"]] == [
        "/tracking_number",
        "/status_time",
        "/status",
        "/place",
        "/note",
    ]
    assert all(s["author"] == "system" and s["outside"] for s in data["segments"])
    assert data["times"]["valid"] == {"start": "2026-11-17T14:02:00Z"}
    assert data["times"]["captured"] == "2026-11-17T14:05:31Z"
    assert data["trust"] == {"proof": "source_auth"}


# -- the dispatcher -----------------------------------------------------------------------------------------


def test_dispatcher_refuses_what_it_cannot_read_with_bare_codes() -> None:
    with pytest.raises(ValueError, match=r"^sense_unknown$"):
        observe("telepathy", {}, {}, CATALOG)
    with pytest.raises(ValueError, match=r"^no_adapter$"):
        observe("api.bank", {}, {}, CATALOG)
    with pytest.raises(ValueError, match=r"^raw_item_invalid$"):
        observe("chat", {"text": "x"}, {}, CATALOG)
    with pytest.raises(ValueError, match=r"^raw_item_invalid$"):
        observe("mail", {"x": 1}, {}, CATALOG)


def test_the_id_is_the_observation_id_of_the_parts() -> None:
    obs = observe("chat", CHAT, {}, CATALOG)
    d = obs["data"]
    assert obs["id"] == observation_id(
        obs["source"], obs["subject"], d["ref"]["revision"], d["parts"], d["channel"]
    )


def test_adapters_set_no_server_fields() -> None:
    for obs in (observe("chat", CHAT, {}, CATALOG), observe("mail", _mail(), _mail_ctx(), CATALOG)):
        assert "ingested" not in obs["data"]["times"] and "level" not in obs["data"]["trust"]


# -- channel and account class ---

MAIL_CHANNELS = [
    "google_api",
    "imap_owned",
    "jmap_owned",
    "apple_mail_local",
    "takeout_import",
    "ms_graph",
    "ms_imap",
]


def _placed(obs: Mapping[str, Any]) -> tuple[str, str]:
    return obs["data"]["channel"], obs["data"]["account_class"]


@pytest.mark.parametrize("channel", MAIL_CHANNELS)
def test_mail_takes_its_channel_from_the_context(channel: str) -> None:
    obs = observe("mail", _mail(), {**_mail_ctx(), "channel": channel}, CATALOG)
    _check(obs)
    assert _placed(obs) == (channel, "personal")


def test_mail_with_no_channel_in_the_context_is_google_api() -> None:
    """The channel whose data keeps the most rules: a copy is never labelled freer than it is."""
    assert _placed(observe("mail", _mail(), _mail_ctx(), CATALOG)) == ("google_api", "personal")


def test_the_same_mail_through_two_channels_is_two_observations_with_the_same_text() -> None:
    raw = _mail(attach=_pdf("Invoice no. 2026-1187"))
    a = observe("mail", raw, {**_mail_ctx(), "channel": "google_api"}, CATALOG)
    b = observe("mail", raw, {**_mail_ctx(), "channel": "imap_owned"}, CATALOG)
    assert a["id"] != b["id"] and a["subject"] == b["subject"] and a["source"] == b["source"]
    assert a["data"]["parts"] == b["data"]["parts"] and a["data"]["segments"] == b["data"]["segments"]
    assert {k: v for k, v in a["data"].items() if k != "channel"} == {
        k: v for k, v in b["data"].items() if k != "channel"
    }
    _check(a)
    _check(b)


@pytest.mark.parametrize("channel", ["chat", "app_capture", "api", "calendar_eventkit", "gmail"])
def test_mail_refuses_a_channel_it_does_not_have(channel: str) -> None:
    with pytest.raises(ValueError, match=r"^channel_not_allowed$"):
        observe("mail", _mail(), {**_mail_ctx(), "channel": channel}, CATALOG)


@pytest.mark.parametrize("sense", ["mail", "chat", "calendar", "voice", "photo", "api.courier"])
def test_work_is_refused_by_every_adapter_with_a_code(sense: str) -> None:
    raws: dict[str, Any] = {
        "mail": _mail(),
        "chat": CHAT,
        "calendar": EVENT,
        "voice": VOICE,
        "photo": _photo(),
        "api.courier": COURIER,
    }
    ctx = {**_mail_ctx(), **COURIER_CTX, "account": "acct-1", "account_class": "work"}
    with pytest.raises(ValueError, match=r"^account_class_disabled$"):
        observe(sense, raws[sense], ctx, CATALOG)


def test_an_account_class_that_is_no_class_is_refused_with_a_code() -> None:
    with pytest.raises(ValueError, match=r"^account_class_unknown$"):
        observe("chat", CHAT, {"account_class": "shared"}, CATALOG)


def test_chat_voice_photo_and_courier_have_their_own_channel() -> None:
    assert _placed(observe("chat", CHAT, {}, CATALOG)) == ("chat", "personal")
    assert _placed(observe("voice", VOICE, {}, CATALOG)) == ("app_capture", "personal")
    assert _placed(observe("photo", _photo(), {}, CATALOG)) == ("app_capture", "personal")
    assert _placed(observe("api.courier", COURIER, COURIER_CTX, CATALOG)) == ("api", "personal")
    # a context cannot move them to another channel
    assert _placed(observe("chat", CHAT, {"channel": "imap_owned"}, CATALOG))[0] == "chat"


@pytest.mark.parametrize("channel", ["google_api", "ms_graph", "calendar_eventkit"])
def test_calendar_takes_its_channel_from_the_context(channel: str) -> None:
    obs = observe("calendar", EVENT, {"account": "acct-1", "channel": channel}, CATALOG)
    _check(obs)
    assert _placed(obs) == (channel, "personal")
    assert _placed(observe("calendar", EVENT, {"account": "acct-1"}, CATALOG))[0] == "google_api"
    with pytest.raises(ValueError, match=r"^channel_not_allowed$"):
        observe("calendar", EVENT, {"account": "acct-1", "channel": "imap_owned"}, CATALOG)


# -- scan readings in a mail ---


def _reading(**change: Any) -> dict[str, Any]:
    return {
        "attachment": "doc.pdf",
        "page": 1,
        "region": [0, 0, 595, 842],
        "kind": "scene_text",
        "text": "Invoice no. 2026-1187\nTotal EUR 89,00",
        "partial": True,
        "score": 0.8,
        "engine": {"name": "edge.scene_text", "version": "0"},
        **change,
    }


def test_a_scan_reading_is_a_scene_text_description_of_the_attachment_page() -> None:
    ctx = {**_mail_ctx(), "readings": [_reading()]}
    obs = observe("mail", _mail(attach=_pdf(None)), ctx, CATALOG)
    _check(obs)
    (page,) = [s for s in obs["data"]["segments"] if s["kind"] == "page"]
    assert page["selector"]["value"] == "page=1"
    (desc,) = obs["data"]["descriptions"]
    assert desc == {
        "id": "d1",
        "segment": page["id"],
        "kind": "scene_text",
        "fidelity": "reading",
        "text": "Invoice no. 2026-1187\nTotal EUR 89,00",
        "partial": True,
        "score": 0.8,
        "generated_by": {"agent": "device", "name": "edge.scene_text", "version": "0"},
    }


def test_a_mail_with_no_readings_has_no_descriptions() -> None:
    obs = observe("mail", _mail(attach=_pdf(None)), _mail_ctx(), CATALOG)
    assert "descriptions" not in obs["data"]


def test_a_reading_with_no_attachment_name_goes_to_the_only_attachment() -> None:
    ctx = {**_mail_ctx(), "readings": [{k: v for k, v in _reading().items() if k != "attachment"}]}
    obs = observe("mail", _mail(attach=_pdf(None)), ctx, CATALOG)
    _check(obs)
    assert len(obs["data"]["descriptions"]) == 1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"attachment": "other.pdf"}, "reading_unresolved"),
        ({"page": 2}, "reading_unresolved"),
        ({"kind": "caption"}, "reading_kind_unknown"),
    ],
)
def test_a_reading_that_names_nothing_real_is_refused_with_a_code(change: dict[str, Any], code: str) -> None:
    ctx = {**_mail_ctx(), "readings": [_reading(**change)]}
    with pytest.raises(ValueError, match=rf"^{code}$"):
        observe("mail", _mail(attach=_pdf(None)), ctx, CATALOG)


# -- blob sizes are the raw item's ---


@pytest.mark.parametrize("size", [None, -1, "99", True])
def test_a_blob_whose_size_is_not_a_count_is_refused(size: Any) -> None:
    raw = _photo()
    raw["image"] = {**raw["image"], "size": size}
    with pytest.raises(ValueError, match=r"^blob_unknown$"):
        observe("photo", raw, {}, CATALOG)


def test_the_size_of_a_blob_comes_from_the_raw_item_not_the_context() -> None:
    obs = observe("photo", _photo(), {"blob_sizes": {BLOB: 5}}, CATALOG)
    assert obs["data"]["parts"][0]["blob"]["size"] == 99


# -- the catalog's per-channel retention reaches the adapters ---


def test_a_channels_retention_class_is_set_by_the_dispatcher(tmp_path: Path) -> None:
    root = tmp_path / "catalog"
    shutil.copytree(BUILTIN_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    path = root / "retention.toml"
    path.write_text(path.read_text() + '\n[channels.imap_owned.classes]\nmail = "structured_matter"\n')
    custom = load([root])
    kept = observe("mail", _mail(), {**_mail_ctx(), "channel": "imap_owned"}, custom)
    other = observe("mail", _mail(), {**_mail_ctx(), "channel": "google_api"}, custom)
    assert kept["data"]["retention"] == {"class": "structured_matter"}
    assert other["data"]["retention"] == {"class": "text_30d"}
    assert validate(kept, custom) == [] and validate(other, custom) == []


# -- the perception package imports no connector ---


def test_perception_imports_no_connector() -> None:
    root = Path(__file__).resolve().parent.parent / "pisa" / "perception"
    sources = sorted(root.rglob("*.py"))
    assert sources
    pattern = re.compile(
        r"^\s*(?:from|import)\s+pisa\.connectors\b|^\s*from\s+pisa\s+import\s+.*\bconnectors\b", re.M
    )
    assert [p.name for p in sources if pattern.search(p.read_text("utf-8"))] == []
    assert not [p.name for p in sources if "connectors" in p.read_text("utf-8")]


def _addressed(
    cc: str | None, bcc: str | None = None, folder_to: str = "Luca <luca@mail.example>, B <b@x.example>"
) -> bytes:
    msg = EmailMessage()
    msg["From"] = f"Shop <{SHOP}>"
    msg["To"] = folder_to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = "Order confirmed"
    msg["Date"] = "Thu, 12 Nov 2026 08:14:09 +0000"
    msg["Message-ID"] = "<m2@shop.example>"
    msg.set_content("Your order is confirmed.\n")
    return msg.as_bytes(policy=policy.SMTP)


def test_an_inbound_mail_keeps_its_to_and_cc_in_a_header_part_and_never_its_bcc() -> None:
    obs = observe(
        "mail", _addressed("Ann <Ann@x.example>, c@x.example", bcc="d@x.example"), _mail_ctx(), CATALOG
    )
    _check(obs)
    header = [p for p in obs["data"]["parts"] if p["role"] == "header"]
    assert len(header) == 1 and header[0]["id"] == obs["data"]["parts"][-1]["id"]
    assert header[0]["json"] == {"to": ["b@x.example"], "cc": ["Ann@x.example", "c@x.example"]}
    assert header[0]["media_type"] == "application/json" and header[0]["fidelity"] == "source"
    assert not [s for s in obs["data"]["segments"] if s["part"] == header[0]["id"]]


def test_an_inbound_mail_without_a_cc_keeps_its_to_only() -> None:
    obs = observe("mail", _addressed(None, bcc="d@x.example"), _mail_ctx(), CATALOG)
    _check(obs)
    assert [p["json"] for p in obs["data"]["parts"] if p["role"] == "header"] == [{"to": ["b@x.example"]}]
