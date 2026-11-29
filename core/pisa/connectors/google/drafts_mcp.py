"""Gmail drafts and sending over Google's Gmail MCP server (scope gmail.compose): Pisa's replies and new
emails saved as drafts, sent only after the user's yes in Pisa **and** their answer to Google's own approval
prompt. Never Gmail SMTP or IMAP.

Tools (the server's own names; every argument and field name here is UNVERIFIED against the server, read from
Google's reference of 29 Nov 2026, no test account yet):
- create_draft(to[], cc[], subject, body, threadId?, replyToMessageId?, attachments[]?) → id, message.id,
  viewUrl? (attachments: filename, mimeType, data in base64)
- update_draft(draftId, to[], cc[], subject, body, attachments[]?) → id
- get_draft(draftId, messageFormat) → id, message (raw in the RAW format; else to, cc, subject, body fields)
- send_message(draftId) → id, threadId, labelIds; or Google's approval prompt (`mcp.ApprovalRequired`), which
  only the person answers (`answer` relays their answer, `mcp.McpClient.relay`)
- get_message(messageId, messageFormat) → labelIds, fields (FULL_CONTENT: sender, toRecipients...); never
  RAW for a message someone sent (its bytes carry every attachment)
- get_thread(threadId, messageFormat FULL_CONTENT) → messages[] with sender, toRecipients, ccRecipients
- trash_message(messageId) (a draft Pisa replaced: there is no delete-draft tool)

`reply` and `forward` are Google's send tools for a message Pisa never drafted: they send without a draft the
user reviews, so Pisa does not use them. A reply is a draft made with `replyToMessageId`.
"""

import base64
import email
import email.policy
from email.message import EmailMessage, Message
from email.utils import formataddr, getaddresses
from typing import Any

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.mcp import McpClient, PersonAnswer
from pisa.logging import get_logger
from pisa.ports.actions import MessageHeaders

DRAFTS_URL = "https://mail.google.com/mail/u/0/#drafts"  # Gmail's drafts, when no draft link is known
_log = get_logger("pisa.gmail_mcp.drafts")
DRAFT_MAX_BYTES = 32 * 1024 * 1024  # a draft Pisa made (an accountant package's files included), as RAW JSON


def _decode(raw: str) -> Message:
    padded = raw + "=" * (-len(raw) % 4)
    return email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)


def _addresses(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    found: list[str] = []
    for item in items:
        if isinstance(item, dict):
            address = str(item.get("email") or item.get("address") or "")
            name = str(item.get("name") or item.get("displayName") or "")
            if address:
                found.append(f"{name} <{address}>" if name else address)
        elif isinstance(item, str) and item:
            found.append(item)
    return found


def fields_of(raw: str) -> dict[str, Any]:
    """The draft Pisa built (base64url RFC 5322) as `create_draft`'s structured fields: To, Cc, Subject, the
    plain text and each attachment (name, type, bytes in base64)."""
    message = _decode(raw)
    to = [formataddr(p) for p in getaddresses([str(v) for v in message.get_all("To") or []]) if p[1]]
    cc = [formataddr(p) for p in getaddresses([str(v) for v in message.get_all("Cc") or []]) if p[1]]
    body = ""
    attachments: list[dict[str, str]] = []
    for part in message.walk() if message.is_multipart() else [message]:
        if part.is_multipart():
            continue
        if part.get_filename():
            data = part.get_payload(decode=True)
            attachments.append({
                "filename": str(part.get_filename()), "mimeType": part.get_content_type(),
                "data": base64.b64encode(data if isinstance(data, bytes) else b"").decode(),
            })  # fmt: skip
        elif part.get_content_type() == "text/plain" and not body:
            text = part.get_payload(decode=True)
            body = (
                text.decode(part.get_content_charset() or "utf-8", "replace")
                if isinstance(text, bytes)
                else ""
            )
    found: dict[str, Any] = {
        "to": to,
        "cc": cc,
        "subject": str(message.get("Subject") or ""),
        "body": body.rstrip("\n"),
    }
    if attachments:
        found["attachments"] = attachments
    return found


def raw_of(fields: dict[str, Any]) -> str:
    """A draft's structured fields (as `get_draft` gives them) as base64url RFC 5322, for the read-back that
    compares what Gmail holds with what the user approved."""
    message = EmailMessage()
    to = _addresses(fields.get("to") or fields.get("toRecipients"))
    cc = _addresses(fields.get("cc") or fields.get("ccRecipients"))
    if to:
        message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = str(fields.get("subject") or "")
    message.set_content(str(fields.get("body") or fields.get("plaintextBody") or ""))
    for attachment in fields.get("attachments") or []:
        data = attachment.get("data") if isinstance(attachment, dict) else None
        if not isinstance(data, str):
            # its bytes are not in the answer: the read-back can't see them, so the fingerprint won't match
            continue
        maintype, _, subtype = str(attachment.get("mimeType") or "application/octet-stream").partition("/")
        message.add_attachment(
            base64.b64decode(data + "=" * (-len(data) % 4)), maintype=maintype,
            subtype=subtype or "octet-stream",
            filename=str(attachment.get("filename") or "file"),
        )  # fmt: skip
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


class McpDrafts:
    """`DraftMail` over Google's Gmail MCP server."""

    def __init__(self, client: McpClient) -> None:
        self._client = client
        self._links: dict[str, str] = {}  # draft id → where the user opens it in Gmail

    async def can_send(self) -> bool:
        """Google's server offers `send_message` (it is rolling out: until then the user sends from Gmail)."""
        return "send_message" in await self._client.tools()

    def link(self, draft_id: str) -> str:
        """Where the user opens the draft in Gmail: Google's own link when its answer gave one (UNVERIFIED),
        else the draft by its message id, else Gmail's drafts."""
        return self._links.get(draft_id, DRAFTS_URL)

    async def headers(self, message_id: str) -> MessageHeaders:
        """The answered message's headers from its fields (FULL_CONTENT: never its RAW bytes, which carry
        its attachments): its Gmail id stands for the Message-ID (Google threads the reply by
        `replyToMessageId` itself), and there are no References."""
        found = await self._client.call(
            "get_message", {"messageId": message_id, "messageFormat": "FULL_CONTENT"}
        )
        inner = found.get("message")
        body: dict[str, Any] = inner if isinstance(inner, dict) else found
        return MessageHeaders(
            message_id=f"<{message_id}>", references="", subject=str(body.get("subject") or ""),
            from_=next(iter(_addresses(body.get("sender"))), ""),
            to=", ".join(_addresses(body.get("toRecipients"))),
            cc=", ".join(_addresses(body.get("ccRecipients"))), reply_to="",
        )  # fmt: skip

    async def participants(self, thread_id: str) -> set[str]:
        body = await self._client.call("get_thread", {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
        found: set[str] = set()
        for message in body.get("messages") or []:
            if not isinstance(message, dict) or "DRAFT" in (message.get("labelIds") or []):
                continue  # drafts aren't participants
            values = [*_addresses(message.get("sender")), *_addresses(message.get("toRecipients")),
                      *_addresses(message.get("ccRecipients"))]  # fmt: skip
            found |= {address.lower() for _, address in getaddresses(values) if "@" in address}
        return found

    def _remember(self, body: dict[str, Any]) -> str:
        draft_id = str(body.get("id") or body.get("draftId") or "")
        if not draft_id:
            raise ConnectorError("Gmail saved the draft but gave no id.")
        url = body.get("viewUrl") or body.get("url")
        found = body.get("message")
        message_id = found.get("id") if isinstance(found, dict) else None
        if isinstance(url, str) and url.startswith("https://mail.google.com/"):
            self._links[draft_id] = url
        elif message_id:
            self._links[draft_id] = f"{DRAFTS_URL}?compose={message_id}"
        return draft_id

    async def create(self, thread_id: str | None, raw: str, reply_to: str | None = None) -> str:
        arguments = fields_of(raw)
        if thread_id:
            arguments["threadId"] = thread_id
        if reply_to:
            arguments["replyToMessageId"] = reply_to
        return self._remember(await self._client.call("create_draft", arguments, write=True))

    async def update(self, draft_id: str, thread_id: str | None, raw: str) -> None:
        await self._client.call("update_draft", {"draftId": draft_id, **fields_of(raw)}, write=True)

    async def get(self, draft_id: str) -> str:
        # Pisa's own draft (what it wrote, its attachments the user's task chose), at most DRAFT_MAX_BYTES
        body = await self._client.call(
            "get_draft", {"draftId": draft_id, "messageFormat": "RAW"}, limit=DRAFT_MAX_BYTES
        )
        found = body.get("message")
        message: dict[str, Any] = found if isinstance(found, dict) else {}
        raw = message.get("raw") or body.get("raw")
        if isinstance(raw, str) and raw:
            return raw
        fields = message if (message.get("subject") or message.get("body")) else body
        if not (fields.get("subject") or fields.get("body") or fields.get("plaintextBody")):
            raise ConnectorError("Gmail returned the draft without its message.")
        return raw_of(fields)

    async def send(self, draft_id: str) -> str:
        """Asks Google to send the draft. Google answers with its approval prompt (`ApprovalRequired`, raised
        to the caller, which asks the person); a message id only when Google sends it without one."""
        body = await self._client.call("send_message", {"draftId": draft_id}, write=True)
        return str(body.get("id") or (body.get("message") or {}).get("id") or "")

    async def answer(self, answer: PersonAnswer) -> str:
        """The person's answer to Google's prompt for the send, relayed: the sent message's id ("" when they
        declined). Another prompt after it raises `ApprovalRequired` again."""
        body = await self._client.relay(answer)
        return str(body.get("id") or (body.get("message") or {}).get("id") or "") if answer.choice else ""

    async def sent(self, message_id: str) -> bool:
        body = await self._client.call("get_message", {"messageId": message_id, "messageFormat": "MINIMAL"})
        return "SENT" in (body.get("labelIds") or [])

    async def delete(self, draft_id: str) -> None:
        """There is no delete-draft tool: the replaced draft's message goes to Gmail's trash when the server
        allows it (UNVERIFIED); a refusal leaves it in the drafts."""
        try:
            if "trash_message" not in await self._client.tools():
                return
            body = await self._client.call("get_draft", {"draftId": draft_id, "messageFormat": "MINIMAL"})
            message_id = (
                (body.get("message") or {}).get("id") if isinstance(body.get("message"), dict) else None
            )
            if message_id:
                await self._client.call("trash_message", {"messageId": message_id}, write=True)
        except ConnectorError as exc:
            _log.info("gmail_mcp_draft_kept", status=exc.status)
