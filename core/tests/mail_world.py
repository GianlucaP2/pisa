"""A small synthetic world for the storyline tests: mail rows, a fake events model, and one intake call.

Everything here is invented (example.com and example.com, made-up names and order numbers). The fake model
answers the events call with a scripted `{"events": [...], "effects": [...]}` per message subject, and records
what it was sent, so a test can check what reached the model and how many calls were made."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.catalog.acts import ACT_STATUS
from pisa.domain import retention as rules
from pisa.domain import when as dates
from pisa.domain.playbooks import CATALOG
from pisa.infra import ledger
from pisa.services.intake import IntakeService
from tests.conftest import FAKE_KEY, Clock, dsn
from tests.gateway_env import gateway, run
from tests.owner import owner_at

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
OWNER = "ada.demo@example.com"
Answer = dict[str, Any] | Callable[[], dict[str, Any]]


def ev(
    kind: str,
    quote: str,
    *,
    keys: tuple[tuple[str, str], ...] = (),
    playbook: str = "none",
    actor: str = "other",
    debtor: str = "none",
    at: str | None = None,
    confidence: str = "high",
    status: str | None = None,
) -> dict[str, Any]:
    """One scripted event as the model would answer it (`status`: the one the kind's act asserts unless
    given; `confidence`: the model's own word)."""
    return {
        "confidence": confidence,
        "status": status,
        "kind": kind,
        "playbook": playbook,
        "actor": actor,
        "debtor": debtor,
        "keys": [{"kind": k, "value": v} for k, v in keys],
        "occurred_at": at,
        "quote": quote,
    }


def effect(kind: str, key: str, evidence: str, reaction: tuple[str, str] | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "key": key,
        "evidence": evidence,
        "reaction": {"kind": reaction[0], "key": reaction[1]} if reaction else None,
    }


def _body(prompt: str) -> dict[str, Any]:
    """The JSON object of the extraction call's user message."""
    lines = prompt.splitlines()
    return json.loads("\n".join(lines[2:-1]))


def _plain(text: str) -> str:
    return " ".join(text.replace("ˆ", " ").split())


def _playbook(kind: str, scripted: str, debtor: str) -> str:
    """The playbook a model would name for a scripted event: the one scripted, else the one that declares the
    kind (for a kind two playbooks take, the one whose start row names this debtor), else the first."""
    if scripted in CATALOG.playbooks:
        return scripted
    declaring = [n for n, pb in CATALOG.playbooks.items() if kind in pb.kinds]
    if len(declaring) > 1:
        for n in declaring:
            for st in CATALOG.playbooks[n].start:
                if st.event == kind and st.debtor and (st.debtor == "owner") == (debtor == "owner"):
                    return n
    return (declaring or list(CATALOG.playbooks))[0]


def _date_words(e: dict[str, Any]) -> str:
    """The words of a scripted event's quote that name its date, as the model would copy them: the longest
    stretch the date resolver reads (empty when none)."""
    words = e.get("quote", "").split()
    sent = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    for size in range(len(words), 0, -1):
        for start in range(len(words) - size + 1):
            span = " ".join(words[start : start + size]).strip(".,;")
            got = dates.resolve_detailed(span, lang="en", sent_at=sent, tz="Europe/Rome")
            if not isinstance(got, dates.Unresolved):
                return span
    return ""


def new_answer(body: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    """A scripted `{"events": [...], "effects": [...]}` (the v0.1.6 shape) as the extraction call answers it:
    each quote is found in the chunk that holds it, every chunk gets a label (the act of the kind quoted in
    it, `instruction` where a risk effect quotes it), and a scripted `injection_attempt` is that label."""
    chunks = body["chunks"]

    def where(quote: str) -> str:
        flat = _plain(quote)
        found = next((c["id"] for c in chunks if flat and flat in _plain(c["text"])), None)
        return found or next((c["id"] for c in chunks if c["origin"] != "quoted"), chunks[0]["id"])

    label = {c["id"]: "none" for c in chunks}
    origin = {c["id"]: c["origin"] for c in chunks}
    events = []
    for e in old["events"]:
        cid = where(e.get("quote", ""))
        kind = e["kind"]
        label[cid] = CATALOG.kinds[kind].act if kind in CATALOG.kinds else "none"
        events.append(
            {
                "chunk_ids": [cid],
                "quote": e.get("quote", ""),
                "kind": kind,
                "playbook": _playbook(kind, e.get("playbook", "none"), e.get("debtor", "none")),
                "status": e.get("status")
                or ACT_STATUS.get(CATALOG.kinds[kind].act if kind in CATALOG.kinds else "none")
                or "done",
                "conditional": False,
                "refers_to": "new",
                "when": _date_words(e) if e.get("occurred_at") else "",
                "keys": e.get("keys", []),
                "confidence": e.get("confidence", "high"),
                "alt_kind": "none",
                "basis": "",
            }
        )
    effects = []
    for f in old["effects"]:
        cid = where(f["evidence"])
        if f["kind"] == "risk":
            label[cid] = "instruction"
            continue
        r = f.get("reaction")
        effects.append(
            {
                "kind": f["kind"],
                "key": f["key"],
                "chunk_id": cid,
                "quote": f["evidence"],
                "reaction": r or {"kind": "none", "key": "none"},
            }
        )
    return {
        "lang": "en",
        "labels": [{"id": i, "label": label[i], "origin": origin[i]} for i in label],
        "events": events,
        "effects": effects,
    }


class EventsModel:
    """The fake model of the extraction call: `answers[subject]` is the scripted answer, written in the shape
    of v0.1.6 (events with a quote, a kind and keys; effects with evidence) and turned into the new one."""

    def __init__(self) -> None:
        self.answers: dict[str, Answer] = {}
        self.seen: list[dict[str, Any]] = []
        self.raw: dict[str, Answer] = {}  # a subject -> an answer given as the schema says it, unchanged

    def say(
        self, subject: str, events: list[dict[str, Any]], effects: list[dict[str, Any]] | None = None
    ) -> None:
        self.answers[subject] = {"events": events, "effects": effects or []}

    def __call__(self, spec, model_id, api_key, ollama_base_url) -> FunctionModel:  # type: ignore[no-untyped-def]
        return FunctionModel(self._answer, model_name=f"fake-events-{model_id}")

    def _answer(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            str(p.content)
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, UserPromptPart)
        )
        body = _body(prompt)
        subject = next((c["text"] for c in body["chunks"] if c["id"] == "s"), "").replace("ˆ", " ")
        self.seen.append(
            {
                "subject": subject,
                "prompt": prompt,
                "body": body,
                "instructions": info.instructions or "",
                "function_tools": [t.name for t in info.function_tools],
                "settings": dict(info.model_settings or {}),
                "schema": info.output_tools[0].parameters_json_schema,
            }
        )
        answer = self.answers.get(subject, {"events": [], "effects": []})
        old = answer() if callable(answer) else answer
        args = old if set(old) - {"events", "effects"} else new_answer(body, old)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, json.dumps(args))])


def item(db: psycopg.Connection, mid: str) -> str:
    """The id of the source item of a stored mail (what the graph's nodes and the evidence name)."""
    row = db.execute(
        "SELECT id::text FROM source_item WHERE source = 'mail' AND source_ref = %s", (mid,)
    ).fetchone()
    assert row is not None, mid
    return str(row[0])


def add_item(
    db: psycopg.Connection,
    mid: str,
    thread: str,
    sent: datetime,
    text: str,
    quoted: str,
    owner: bool,
    aligned: str = "",
    forwarded: str = "",
) -> str:
    """The source item the sync makes for a stored mail: one chunk for what the sender wrote, one for the
    history under it (`forwarded`: a message forwarded inline, by an author code can't name). Its id."""
    row = db.execute(
        "INSERT INTO source_item (source, source_ref, thread_ref, occurred_at, purge_at, trust, chunker) "
        "VALUES ('mail', %s, %s, %s, %s, %s, 2) RETURNING id",
        # its text goes 30 days after it was recorded, on the world's clock (never the database's: a test
        # that purges at a moment of that clock would else depend on the day it runs)
        (mid, thread, sent, sent + rules.ITEM_TEXT_KEPT, "owner" if owner else "unknown"),
    ).fetchone()
    assert row is not None
    # a paragraph is a chunk, as the segmenter makes them
    chunks = [
        *((para, "owner" if owner else "counterpart", "new") for para in text.split("\n\n")),
        (aligned, "owner", "quoted"),  # the owner's own earlier words, found back by alignment
        (quoted, "unknown", "quoted"),
        (forwarded, "unknown", "forwarded"),
    ]
    for idx, (body, author, origin) in enumerate(c for c in chunks if c[0].strip()):
        db.execute(
            "INSERT INTO source_chunk (item_id, idx, seg, author, origin, text) VALUES (%s, %s, %s, %s, %s, %s)",  # noqa: E501
            (row[0], idx, idx, author, origin, body),
        )
    return str(row[0])


def add_mail(
    db: psycopg.Connection,
    mid: str,
    *,
    sender: str,
    subject: str,
    text: str,
    quoted: str = "",
    thread: str | None = None,
    minutes: int = 0,
    labels: tuple[str, ...] = ("INBOX",),
    owner: bool = False,
    name: str | None = None,
    aligned: str = "",
    forwarded: str = "",
) -> None:
    """A message as the sync stores it: the new text and the quoted history apart, `body` both together.
    `aligned`: a sentence of the owner's earlier mail that came back unmarked in the new text, which the
    segmenter's alignment tags as his, quoted."""
    sent = NOW + timedelta(minutes=minutes)
    db.execute(
        "INSERT INTO email_messages (id, thread_id, from_name, from_address, subject, sent_at, fetched_at, "
        "labels, snippet, body, owner_authored) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            mid,
            thread or f"t-{mid}",
            name or sender.split("@")[0],
            sender,
            subject,
            sent,
            sent,  # fetched on the world's clock too, as its item is recorded
            list(labels),
            text[:100],
            "\n".join(x for x in (text, aligned) if x)
            + ("\n\n" + quoted if quoted else "")
            + ("\n\n" + forwarded if forwarded else ""),
            owner,
        ),
    )
    add_item(db, mid, thread or f"t-{mid}", sent, text, quoted, owner, aligned, forwarded)
    if owner:
        db.execute("UPDATE email_messages SET labels = %s WHERE id = %s", (list({*labels, "SENT"}), mid))


def run_intake(
    db: psycopg.Connection,
    secrets_key: str,
    model: EventsModel,
    *,
    now: datetime = NOW + timedelta(days=1),
    caps: ledger.Caps | None = None,
    action: Callable[[IntakeService], Any] | None = None,
) -> Any:
    """One intake round (or `action(service)`) with the fake model, at `now`."""

    async def go() -> Any:
        async with gateway(dsn(db), secrets_key, model, Clock(now)) as (gw, pool, keys):
            async with pool.connection() as conn:
                if not await keys.statuses(conn):
                    await keys.set(conn, "openai", FAKE_KEY)
                if caps is not None:
                    await ledger.set_caps(conn, caps)
            service = IntakeService(pool, gw, owner=owner_at(), clock=lambda: now)
            return await (action(service) if action else service.run())

    return run(go)


def rows(db: psycopg.Connection, query: str, *args: Any) -> list[tuple[Any, ...]]:
    return db.execute(query, args).fetchall()  # type: ignore[arg-type]


def task_rows(db: psycopg.Connection) -> list[tuple[Any, ...]]:
    """(title, status, state, intent) of every task, by title."""
    return db.execute("SELECT title, status, state, intent FROM tasks ORDER BY title").fetchall()


def google_account(db: psycopg.Connection, address: str = OWNER) -> None:
    """The owner's Google account, so the owner model knows his address."""
    db.execute(
        "INSERT INTO connector_accounts (connector, account, scopes, status) "
        "VALUES ('google', %s, '{}', 'connected') "
        "ON CONFLICT (connector) DO UPDATE SET account = EXCLUDED.account",
        (address,),
    )


def with_conn(db: psycopg.Connection, fn: Callable[[Any], Any]) -> Any:
    """Run `fn(conn)` (async) on a pooled connection of the test database, inside a transaction."""
    from pisa.db.pool import open_pool

    async def go() -> Any:
        pool = await open_pool(dsn(db), max_size=2)
        await pool.wait()
        try:
            async with pool.connection() as conn, conn.transaction():
                return await fn(conn)
        finally:
            await pool.close()

    return run(go)


# --- helpers older tests share (they once lived in the old intake tests) ----------------------------------

OLD_NOW = datetime(2026, 10, 24, 10, 0, tzinfo=UTC)


def add_email(db: psycopg.Connection, mid: str, subject: str, sender: str, sent: datetime = OLD_NOW) -> None:
    """A plain inbox message an hour before `sent`, as the tests of rules and tasks need one."""
    db.execute(
        "INSERT INTO email_messages (id, thread_id, from_name, from_address, subject, sent_at, labels, "
        "snippet, body) VALUES (%s, %s, %s, %s, %s, %s, '{INBOX}', %s, %s)",
        (mid, f"t-{mid}", sender.split("@")[0], sender, subject, sent - timedelta(hours=1), subject, subject),
    )


def service_call(db: psycopg.Connection, secrets_key: str, model: EventsModel, action: Any) -> Any:
    """`action(intake, tasks)` (async) with the intake service on the fake events model, at OLD_NOW."""
    from pisa.services.tasks import TasksService

    async def go() -> Any:
        async with gateway(dsn(db), secrets_key, model, Clock(OLD_NOW)) as (gw, pool, keys):
            async with pool.connection() as conn:
                if not await keys.statuses(conn):
                    await keys.set(conn, "openai", FAKE_KEY)
            intake = IntakeService(pool, gw, owner=owner_at(), clock=lambda: OLD_NOW)
            tasks = TasksService(pool, owner=owner_at(), clock=lambda: OLD_NOW)
            return await action(intake, tasks)

    return run(go)
