"""The mail threading headers kept at Gmail sync: the REST read stores Message-ID, In-Reply-To and References
(without angle brackets); the MCP read has none of them and stores NULL; the perception mail item uses them,
so the same Message-ID under two Gmail ids is one item."""

import base64
from datetime import UTC, datetime
from email import message_from_bytes
from typing import Any

from pisa.connectors.google.gmail import parse_message, rfc_ids
from pisa.connectors.google.gmail_mcp import gmail_shape
from pisa.perception.live import item, queue
from pisa.services.google_sync import _upsert_messages  # pyright: ignore[reportPrivateUsage]
from tests.test_google_mcp import ROME

T0 = datetime(2026, 11, 12, 8, tzinfo=UTC)
SELECT = 'SELECT id, rfc_message_id, in_reply_to, "references" FROM email_messages ORDER BY id'


def _rest(mid: str, headers: list[tuple[str, str]], *, gmail_id: str = "g1") -> dict[str, Any]:
    text = base64.urlsafe_b64encode(b"Hello, see you Tuesday.").decode()
    return {
        "id": gmail_id, "threadId": "t1", "labelIds": ["INBOX"], "snippet": "Hello",
        "internalDate": "1794000000000",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Anna <anna@example.invalid>"},
                {"name": "To", "value": "me@example.invalid"},
                {"name": "Subject", "value": "Tuesday"},
                {"name": "Message-ID", "value": mid},
                *({"name": k, "value": v} for k, v in headers),
            ],
            "body": {"data": text},
        },
    }  # fmt: skip


def test_the_ids_are_read_without_their_angle_brackets() -> None:
    assert rfc_ids("<a@example.invalid>") == ("a@example.invalid",)
    assert rfc_ids("<a@example.invalid>\r\n <b@example.invalid>  <c@example.invalid>") == (
        "a@example.invalid", "b@example.invalid", "c@example.invalid",
    )  # fmt: skip
    assert rfc_ids("a@example.invalid b@example.invalid") == ("a@example.invalid", "b@example.invalid")
    assert rfc_ids("") == ()


def test_rest_parse_keeps_the_three_headers() -> None:
    body = _rest(
        "<m3@example.invalid>",
        [
            ("In-Reply-To", "<m2@example.invalid>"),
            ("References", "<m1@example.invalid> <m2@example.invalid>"),
        ],
    )
    m = parse_message(body)
    assert m.rfc_message_id == "m3@example.invalid"
    assert m.in_reply_to == "m2@example.invalid"
    assert m.references == ("m1@example.invalid", "m2@example.invalid")
    first = parse_message(_rest("<m1@example.invalid>", []))
    assert (first.rfc_message_id, first.in_reply_to, first.references) == ("m1@example.invalid", None, None)


def test_rest_sync_stores_the_three_headers(client, db) -> None:  # type: ignore[no-untyped-def]
    from tests.test_life_admin import rt

    m = parse_message(
        _rest(
            "<m3@example.invalid>",
            [
                ("In-Reply-To", "<m2@example.invalid>"),
                ("References", "<m1@example.invalid> <m2@example.invalid>"),
            ],
        )
    )

    async def upsert() -> None:
        async with rt(client).pool.connection() as conn:
            await _upsert_messages(conn, [m])

    client.portal.call(upsert)
    assert db.execute(SELECT).fetchall() == [
        ("g1", "m3@example.invalid", "m2@example.invalid", ["m1@example.invalid", "m2@example.invalid"])
    ]


def test_mcp_sync_stores_nulls(client, db) -> None:  # type: ignore[no-untyped-def]
    from tests.test_life_admin import rt

    mcp = {
        "id": "m-2", "threadId": "t-p", "labelIds": ["INBOX"], "snippet": "Ok", "date": "2026-10-20",
        "sender": "Marco <marco@example.invalid>", "toRecipients": ["Anna <anna@example.invalid>"],
        "subject": "Re: Tuesday", "plaintextBody": "Ok, Tuesday.",
    }  # fmt: skip
    # the shape carries a synthetic In-Reply-To (a Gmail id, not an RFC one): it must not be stored
    shaped = gmail_shape(mcp, index=1, previous="m-1", zone=ROME)
    m = parse_message(shaped, threading=False)
    assert (m.rfc_message_id, m.in_reply_to, m.references) == (None, None, None)

    async def upsert() -> None:
        async with rt(client).pool.connection() as conn:
            await _upsert_messages(conn, [m])

    client.portal.call(upsert)
    assert db.execute(SELECT).fetchall() == [("m-2", None, None, None)]


def test_a_resync_fills_the_headers_of_a_row_that_had_none(client, db) -> None:  # type: ignore[no-untyped-def]
    from tests.test_life_admin import rt

    bare = parse_message(_rest("", []), threading=False)
    full = parse_message(_rest("<m1@example.invalid>", [("References", "<m0@example.invalid>")]))

    async def upsert(*ms: Any) -> None:
        async with rt(client).pool.connection() as conn:
            await _upsert_messages(conn, list(ms))

    client.portal.call(upsert, bare)
    client.portal.call(upsert, full)
    client.portal.call(upsert, bare)  # a later read without them does not wipe them
    assert db.execute(SELECT).fetchall() == [("g1", "m1@example.invalid", None, ["m0@example.invalid"])]


def _mail(gmail_id: str, rfc: str | None, **kw: Any) -> queue.Mail:
    sender, to = "anna@example.invalid", ("me@example.invalid",)
    return queue.Mail(
        gmail_id, T0, "Anna", sender, to, "S", "Body.", (), T0, rfc, kw.get("parent"), kw.get("refs")
    )


def test_the_same_message_id_under_two_gmail_ids_is_one_item() -> None:
    a = item.mail_bytes(_mail("g1", "m1@example.invalid"))
    b = item.mail_bytes(_mail("g2", "m1@example.invalid"))
    other = item.mail_bytes(_mail("g3", "m2@example.invalid"))
    assert a is not None and a == b and a != other
    assert b"Message-ID: <m1@example.invalid>" in a


def test_the_item_carries_the_thread_and_parent_the_adapter_reads() -> None:
    raw = item.mail_bytes(
        _mail(
            "g1",
            "m3@example.invalid",
            parent="m2@example.invalid",
            refs=("m1@example.invalid", "m2@example.invalid"),
        )
    )
    assert raw is not None
    msg = message_from_bytes(raw)
    assert msg["In-Reply-To"] == "<m2@example.invalid>"
    assert msg["References"] == "<m1@example.invalid> <m2@example.invalid>"


def test_without_headers_the_message_id_still_comes_from_the_content() -> None:
    raw = item.mail_bytes(_mail("g1", None))
    assert raw is not None and b"gmail.invalid>" in raw and b"In-Reply-To" not in raw
    assert raw == item.mail_bytes(_mail("g2", None))
