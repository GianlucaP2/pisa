"""Gmail drafts and sending over Google's Gmail MCP server (scope gmail.compose): Pisa's replies and new
emails saved as drafts, sent only after the user's yes in Pisa **and** their answer to Google's own approval
prompt. Never Gmail SMTP or IMAP.

Tools (the server's own names; every argument and field name here is UNVERIFIED against the server, read from
Google's reference of 29 Nov 2026, no test account yet):
- create_draft(to[], cc[], bcc[], subject, body, htmlBody?, replyToMessageId?, attachments[]?,
  includeSignature?) → id, threadId, viewUrl. Each address MUST be a plain email address (no display name);
  an attachment is filename, mimeType, content (its bytes in base64), inline?. No threadId: a reply is
  threaded by `replyToMessageId`. Verified against
  https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/create_draft (24 Nov 2026)
- update_draft(draftId, to[], cc[], bcc[], subject, body, htmlBody?, attachments[]?) → id, threadId, viewUrl
  (merge: an empty field keeps the draft's value; attachments are replaced, so they are always re-sent)
- get_draft(draftId, messageFormat) → a flat Draft: id, messageId, toRecipients, ccRecipients, bccRecipients,
  subject, plaintextBody (PLAIN_TEXT), viewUrl, raw (RAW: the MIME message); no attachments ("attachmentIds,
  and attachments on messages" only). Verified against
  https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/get_draft (updated 24 Nov 2026)
- send_message(draftId) → id, threadId, labelIds; or Google's approval prompt (`mcp.ApprovalRequired`), which
  only the person answers (`answer` relays their answer, `mcp.McpClient.relay`)
- get_message(messageId, messageFormat) → labelIds, fields (FULL_CONTENT: sender, toRecipients...); never
  RAW for a message someone sent (its bytes carry every attachment). "This tool does not support retrieving
  draft messages": never asked for a draft's (https://developers.google.com/workspace/gmail/api/reference/mcp/
  tools_list/get_message, updated 26 Nov 2026)
- get_thread(threadId, messageFormat FULL_CONTENT) → messages[] with sender, toRecipients, ccRecipients
- trash_message(messageId) (a draft Pisa replaced: there is no delete-draft tool)

`reply` and `forward` are Google's send tools for a message Pisa never drafted: they send without a draft the
user reviews, so Pisa does not use them. A reply is a draft made with `replyToMessageId`.
"""

import base64
import email
import email.policy
from email.message import Message
from email.utils import getaddresses
from typing import Any

from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.gmail_mcp import display_names, people
from pisa.connectors.google.mcp import McpClient, PersonAnswer, TooLarge
from pisa.domain.actions import attachment_sign
from pisa.logging import get_logger
from pisa.ports.actions import HeldDraft, MessageHeaders

DRAFTS_URL = "https://mail.google.com/mail/u/0/#drafts"  # Gmail's drafts, when no draft link is known
DRAFT_MAX_BYTES = 25 * 1024 * 1024  # a draft read back whole: Gmail's own limit for a message's attachments
_log = get_logger("pisa.gmail_mcp.drafts")


def _decode(raw: str) -> Message:
    padded = raw + "=" * (-len(raw) % 4)
    return email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)


def _plain(value: Any) -> frozenset[str]:
    """The addresses in a recipients field, lower case, whatever display names it carries."""
    return frozenset(a.strip().lower() for _, a in getaddresses(people(value)) if "@" in a)


def fields_of(raw: str) -> dict[str, Any]:
    """The draft Pisa built (base64url RFC 5322) as `create_draft`'s structured fields: To and Cc as plain
    addresses (Google's schema: no display name), Subject, the plain text and each attachment (name, type,
    `content`: its bytes in base64)."""
    message = _decode(raw)
    to = [p[1] for p in getaddresses([str(v) for v in message.get_all("To") or []]) if p[1]]
    cc = [p[1] for p in getaddresses([str(v) for v in message.get_all("Cc") or []]) if p[1]]
    body = ""
    attachments: list[dict[str, str]] = []
    for part in message.walk() if message.is_multipart() else [message]:
        if part.is_multipart():
            continue
        if part.get_filename():
            data = part.get_payload(decode=True)
            attachments.append({
                "filename": str(part.get_filename()), "mimeType": part.get_content_type(),
                "content": base64.b64encode(data if isinstance(data, bytes) else b"").decode(),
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
        names = display_names(body)  # Google gives the addresses alone, their names apart
        return MessageHeaders(
            message_id=f"<{message_id}>", references="", subject=str(body.get("subject") or ""),
            from_=next(iter(people(body.get("sender"), names)), ""),
            to=", ".join(people(body.get("toRecipients"), names)),
            cc=", ".join(people(body.get("ccRecipients"), names)), reply_to="",
        )  # fmt: skip

    async def participants(self, thread_id: str) -> set[str]:
        body = await self._client.call("get_thread", {"threadId": thread_id, "messageFormat": "FULL_CONTENT"})
        found: set[str] = set()
        for message in body.get("messages") or []:
            if not isinstance(message, dict) or "DRAFT" in (message.get("labelIds") or []):
                continue  # drafts aren't participants
            values = [*people(message.get("sender")), *people(message.get("toRecipients")),
                      *people(message.get("ccRecipients"))]  # fmt: skip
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
        """`thread_id` is not sent (create_draft takes none): Google threads a reply by `reply_to`."""
        arguments = fields_of(raw)
        if reply_to:
            arguments["replyToMessageId"] = reply_to
        return self._remember(await self._client.call("create_draft", arguments, write=True))

    async def update(self, draft_id: str, thread_id: str | None, raw: str) -> None:
        await self._client.call("update_draft", {"draftId": draft_id, **fields_of(raw)}, write=True)

    async def get(self, draft_id: str) -> HeldDraft | None:
        """The draft read back as Google gives its fields (`get_draft` PLAIN_TEXT: the recipients' addresses,
        the subject, the plain text; never Pisa's own MIME), and its files from the draft itself (`get_draft`
        RAW, each file's `attachment_sign`: Google's Draft lists no attachments, and `get_message` does not
        serve a draft's message). None when the answer doesn't carry the draft."""
        body = await self._client.call("get_draft", {"draftId": draft_id, "messageFormat": "PLAIN_TEXT"})
        if not any(body.get(k) for k in ("toRecipients", "ccRecipients", "bccRecipients", "subject",
                                         "plaintextBody")):  # fmt: skip
            return None
        to, cc, bcc = (_plain(body.get(k)) for k in ("toRecipients", "ccRecipients", "bccRecipients"))
        return HeldDraft(
            to, cc, str(body.get("subject") or ""), str(body.get("plaintextBody") or ""),
            await self._files(draft_id), signed=True, whole=not bcc, quoted=True,
        )  # fmt: skip

    async def _files(self, draft_id: str) -> tuple[str, ...] | None:
        """The draft's files, each its `attachment_sign` (name and SHA-256 of its bytes), from the MIME
        message Google holds (`get_draft` RAW: the one draft, at most `DRAFT_MAX_BYTES`). None when they
        can't be read: a draft with files then never matches."""
        try:
            found = await self._client.call(
                "get_draft", {"draftId": draft_id, "messageFormat": "RAW"},
                limit=DRAFT_MAX_BYTES * 4 // 3 + 64 * 1024,
            )  # fmt: skip
        except TooLarge:
            return None
        raw = found.get("raw")
        if not isinstance(raw, str) or not raw:
            return None
        try:
            message = _decode(raw)
        except (ValueError, TypeError):
            return None
        files: list[str] = []
        for part in message.walk():
            if part.is_multipart() or not part.get_filename():
                continue
            data = part.get_payload(decode=True)
            files.append(attachment_sign(str(part.get_filename()), data if isinstance(data, bytes) else b""))
        return tuple(files)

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
            message_id = body.get("messageId")  # Google's Draft is flat
            if message_id:
                await self._client.call("trash_message", {"messageId": message_id}, write=True)
        except ConnectorError as exc:
            _log.info("gmail_mcp_draft_kept", status=exc.status)
