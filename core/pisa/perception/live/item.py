"""One item (design 1.4): prepare, the plan cache, and the one transaction that stores it.

`prepare` builds what the model call needs and the key its plan is cached under; `store` ingests the item,
runs the plan and the passes after it, marks the queue row done and drops the cached plan, all in one
transaction (a crash anywhere in it leaves nothing of the item). Nothing here calls a model or logs text.
"""

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from pisa.infra import locks
from pisa.perception.adapters import observe
from pisa.perception.live import passes, queue
from pisa.perception.live.deps import Deps
from pisa.perception.tools import cards as cardsmod
from pisa.perception.tools import executor, prompt

SENSE_MAIL = "mail"
SLOT = "perception.extract"  # the plan cache's slot key
PROMPT_VERSION = "live1"  # the cache key's version; a changed prompt changes `input_sha` anyway
_BREAKS = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")
MAX_BYTES = 10 * 2**20  # a message larger than this never reaches a model


@dataclass(frozen=True)
class Prepared:
    """One item, ready for the model call (or for its cached plan)."""

    sense: str
    source_ref: str
    sent_at: datetime
    observation: Mapping[str, Any]  # the adapter's observation (never logged)
    cards: tuple[prompt.Card, ...]
    message: str  # the data block: the user message of the call
    input_sha: str  # sha256(observation id || sha256(canonical cards) || sha256(Rendered.prefix))
    context: Any = None  # the data block's `Context`, what the plan is validated against
    lang: str = ""  # the user's language, for the plan's dates
    backfill: bool = False  # an item of the past-days read: its call is booked on that read's own cap


@dataclass(frozen=True)
class Skip:
    """An item that must not reach a model: its queue state becomes `skipped` with `code`."""

    code: str  # gone, too_large, duplicate, a gate code, an adapter's code


@dataclass(frozen=True)
class Stored:
    observation_id: bytes | None
    status: str  # the ingest's status: inserted, duplicate, revised, refused; or why nothing was ingested:
    # unqueued (an erase took its queue row), gone (its mail), erasing (an erase queued or running reaches it)
    released: int  # questions released by the item's after_item
    created: bool  # the plan wrote rows


class Paused(Exception):
    """The tick stops without touching attempts: budget reached, provider down, no model, no key, consent
    missing. `code` is one of `state.PAUSE_CODES`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Declined(Exception):
    """The reader made no call for this item and never will (a message past the limit, a call whose reserve
    passes the item's cap): the queue row is `skipped` with `code`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PlanInvalid(Exception):
    """The model's plan is not valid JSON or not the schema: after the read's own one retry; attempts + 1."""


# The injected extraction (B2's `extract.read` bound to the model and the rendered prompt): one paid call per
# prepared item; raises `Paused` or `PlanInvalid`.
Reader = Callable[[Prepared], Awaitable[Any]]


def _flat(text: str) -> str:
    """A header value on one line: control characters and runs of whitespace become one space."""
    return _BREAKS.sub(" ", text).strip()


def mail_bytes(m: queue.Mail) -> bytes | None:
    """The message as the mail adapter reads it, made from the fields Gmail's full-content read gave (headers,
    plain body): no raw fetch (A1: bulk RAW is refused), so no authentication results and no attachments.
    The threading headers are the ones Gmail's REST read stored (`rfc_message_id`, `in_reply_to`,
    `references`), so the same Message-ID under two Gmail ids is the same item (`duplicate`); where there are
    none (the MCP read) the Message-ID is made from the content, with no thread or parent link. None when
    there is no body."""
    if m.body is None or not m.from_address:
        return None
    sender = _flat(m.from_address)
    msg = EmailMessage()
    msg["From"] = formataddr((_flat(m.from_name or ""), sender))
    if m.to_addresses:
        msg["To"] = ", ".join(_flat(a) for a in m.to_addresses)
    msg["Subject"] = m.subject
    msg["Date"] = format_datetime(m.sent_at)
    if m.rfc_message_id:  # the sender's own: the same mail under two Gmail ids is one observation
        msg["Message-ID"] = f"<{_flat(m.rfc_message_id)}>"
        if m.in_reply_to:
            msg["In-Reply-To"] = f"<{_flat(m.in_reply_to)}>"
        if m.references:
            msg["References"] = " ".join(f"<{_flat(r)}>" for r in m.references)
    else:
        same = "\x1f".join((sender, m.subject, format_datetime(m.sent_at), m.body))
        msg["Message-ID"] = f"<{hashlib.sha256(same.encode()).hexdigest()[:32]}@gmail.invalid>"
    msg.set_content(m.body)
    return msg.as_bytes()


def _sha(*parts: bytes) -> str:
    return hashlib.sha256(b"".join(parts)).hexdigest()


def input_sha(observation_id: str, cards: tuple[prompt.Card, ...], prefix: str) -> str:
    """The key of an item's cached plan: the observation, the cards shown with it, the stable prompt."""
    cards_sha = hashlib.sha256(
        json.dumps([asdict(c) for c in cards], sort_keys=True, ensure_ascii=False).encode()
    ).digest()
    return _sha(
        bytes.fromhex(observation_id.removeprefix("sha256:")),
        cards_sha,
        hashlib.sha256(prefix.encode()).digest(),
    )


def prepare(conn: psycopg.Connection, raw: bytes, ctx: Mapping[str, Any], d: Deps) -> Prepared | Skip:
    """Adapter, gate pre-check, duplicate check, cards, data block, input_sha. `ctx` is the adapter's context
    (account, owner_addresses, folder, lang, channel, carrier_domains) plus `zone`, `source_ref` and
    `sent_at`. No model call and no write."""
    if len(raw) > MAX_BYTES:
        return Skip("too_large")
    try:
        observation = observe(SENSE_MAIL, raw, ctx, d.catalog)
    except ValueError as err:
        return Skip(str(err) or "raw_item_invalid")
    verdict = d.gate(observation)
    if not verdict.ok:
        return Skip(verdict.codes[0] if verdict.codes else "gate_refused")
    obs_id = bytes.fromhex(observation["id"].removeprefix("sha256:"))
    if conn.execute("SELECT 1 FROM perception.observation WHERE id = %s", (obs_id,)).fetchone() is not None:
        return Skip("duplicate")
    cards, _ = cardsmod.find_cards(conn, observation, d.types, ranking=d.ranking)
    block = prompt.data_block(
        observation, d.types, cards=cards, owner_zone=str(ctx["zone"]), nonce=prompt.new_nonce()
    )
    return Prepared(
        sense=SENSE_MAIL,
        source_ref=str(ctx["source_ref"]),
        sent_at=ctx["sent_at"],
        observation=observation,
        cards=tuple(cards),
        message=block.message,
        input_sha=input_sha(observation["id"], tuple(cards), d.rendered.prefix),
        context=block.context,
        lang=str(ctx.get("lang", "")),
    )


def cached_plan(conn: psycopg.Connection, p: Prepared) -> Any | None:
    """The plan kept for `p.input_sha`; a JSON null (what expiry writes) is no plan."""
    row = conn.execute(
        "SELECT output FROM perception.model_output "
        "WHERE input_sha = %s AND prompt_version = %s AND slot = %s",
        (bytes.fromhex(p.input_sha), PROMPT_VERSION, SLOT),
    ).fetchone()
    return None if row is None else row[0]


def keep_plan(conn: psycopg.Connection, p: Prepared, plan: Any) -> None:
    """Store the plan BEFORE it is executed, so a crash after the paid call costs no second call."""
    conn.execute(
        "INSERT INTO perception.model_output (input_sha, prompt_version, slot, output) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (input_sha, prompt_version, slot) "
        "DO UPDATE SET output = EXCLUDED.output, kept_at = now()",
        (bytes.fromhex(p.input_sha), PROMPT_VERSION, SLOT, Jsonb(plan)),
    )


def _drop_plan(conn: psycopg.Connection, p: Prepared) -> None:
    conn.execute(
        "DELETE FROM perception.model_output WHERE input_sha = %s AND prompt_version = %s AND slot = %s",
        (bytes.fromhex(p.input_sha), PROMPT_VERSION, SLOT),
    )


def _captured(p: Prepared) -> datetime:
    """The earlier of the item's `sent_at` (the queue's) and its observation's capture (the eraser's)."""
    captured = p.observation.get("data", {}).get("times", {}).get("captured")
    return min(p.sent_at, datetime.fromisoformat(captured)) if captured else p.sent_at


def _being_erased(conn: psycopg.Connection, p: Prepared) -> str | None:
    """Why the item must not be ingested now (an erase took it, or is taking it), or None. Run under the
    PERCEPTION lock: an erase's perception step holds it, and its job row was committed before, so a store
    after that step sees the job (queued or running) until the family's own rows are gone too."""
    if not queue.queued(conn, p.sense, p.source_ref):
        return "unqueued"
    if not queue.mail_there(conn, p.source_ref):
        return "gone"
    if queue.reached(queue.erasing(conn), p.sense, _captured(p)):
        return "erasing"
    return None


def store(
    conn: psycopg.Connection,
    p: Prepared,
    plan: Any,
    now: datetime,
    zone: str,
    d: Deps,
    *,
    unread: bool = False,
    attempts: int = 0,
    code: str = "plan_invalid",
) -> Stored:
    """`executor.execute` + `after_item` + the queue row done + the cached plan deleted: ONE transaction,
    under the PERCEPTION lock. With `unread` (the item failed its last try: the model's answer was never a
    plan; `plan` is ignored) the item is stored the same way with an EMPTY plan and the unread mark
    (`replay.mark_unread`), so the replay holds a later opening step of its thread; its queue row stays
    `failed` (`code`, `attempts`) and names the observation. Its copy (blob, text) follows the
    retention every observation follows; nothing else is kept. A refused or duplicate ingest is skipped
    with its code, no more is written. An item an erase took or is taking (`_being_erased`) writes nothing:
    its cached plan goes, its queue row (if
    any is left) is skipped with the code."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (locks.PERCEPTION,))
        why = _being_erased(conn, p)
        if why is not None:
            _drop_plan(conn, p)
            queue.skip(conn, p.sense, p.source_ref, why, now)
            return Stored(None, why, 0, False)
        done = executor.execute(
            conn, p.observation, [] if unread else plan, types=d.types, gate=d.gate, blobs=d.blobs,
            owner_zone=zone, owner_lang=p.lang, cards=p.cards, actor="model", field_maps=d.field_maps,
            known=now, unread=unread,
        )  # fmt: skip
        _drop_plan(conn, p)
        status = done.ingest.status
        if status in ("refused", "duplicate"):
            code = (
                (done.ingest.codes[0] if done.ingest.codes else "gate_refused")
                if status == "refused"
                else status
            )
            queue.skip(conn, p.sense, p.source_ref, code, now)
            return Stored(None, status, 0, False)
        released = passes.after_item(conn, now, zone, d)
        obs_id = bytes.fromhex(p.observation["id"].removeprefix("sha256:"))
        if unread:
            queue.unread(conn, p.sense, p.source_ref, obs_id, now, attempts, code)
        else:
            queue.done(conn, p.sense, p.source_ref, obs_id, now)
        return Stored(obs_id, status, len(released.released), bool(done.made))
