"""The async façade of the live loop (design 1.2, 1.4): `runtime.perception`.

Perception's store is sync psycopg, so each public method is a series of short `asyncio.to_thread` phases,
each on a connection of a small sync pool; no transaction is open across a model call, so a cancel from the
step's time limit lands between phases. Every write transaction takes `pg_advisory_xact_lock(PERCEPTION)`
first. The extraction is injected (`reader`, B2's `extract.read` bound to the model); so are the readiness
checks (`ready`: the first code that says why a model call may not be made, or None).

Logs carry step names, counts, codes and ids; never a subject, an address, a quote or a model's words.
"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime
from email.errors import MessageError
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from psycopg_pool import ConnectionPool
from pydantic import SecretStr

from pisa.brain.models.gateway import ModelGateway
from pisa.domain import locale
from pisa.domain.disclosure import PERCEPTION_SLOT
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.infra import locks
from pisa.logging import get_logger
from pisa.perception import live
from pisa.perception.live import cards, extract, item, passes, queue
from pisa.perception.live import reply as replies
from pisa.perception.live import state as optin
from pisa.perception.live.deps import Deps
from pisa.perception.store import expire, questions
from pisa.perception.store.blobs import BlobError
from pisa.services import disclosure
from pisa.settings import Settings, get_perception_settings

_log = get_logger("pisa.perception")
STATEMENT_TIMEOUT_MS = 30_000
RETENTION_WAIT_S = 120.0  # how long the retention waits for the PERCEPTION lock before it gives up this run
GOOGLE_CHANNEL = "google_api"  # the channel of the mail the loop reads, and the one a disconnect purges

_EMPTY_LISTING: dict[str, Any] = {"questions": [], "budget": {"per_day": 0, "released_today": 0}}


def _kit(d: Deps | None) -> replies.Kit:
    assert d is not None
    return replies.Kit(d.catalog, d.gate, d.blobs, d.types, d.rule, d.questions, d.labels)


# Ready: why a model call may not be made now (a pause code), or None.
Ready = Callable[[], Awaitable[str | None]]


class NotReady(Exception):
    """`turn_on` cannot start reading: `code` is `model_not_configured`, `ai_consent_required`,
    `perception_blob_root_missing` or `perception_store_unavailable` (the route words it)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def error(self, lang: str = "en") -> PisaError:
        """The refusal as the app and the CLI word it: the catalog's `message · action` of the code (409). A
        store that cannot be written (`perception_store_unavailable`) has no words: an internal error."""
        key = _NOT_READY_WORDS.get(self.code)
        if key is None:
            return PisaError("internal", self.code, "")
        message, _, action = questions.load_labels().text(key, locale.short(lang)).partition(" · ")
        return PisaError(self.code, message, action)  # type: ignore[arg-type]


_NOT_READY_WORDS = {
    "model_not_configured": "paused.model_not_configured",
    "ai_consent_required": "paused.ai_consent_required",
    "perception_blob_root_missing": "perception_blob_root_missing",
}


# The refusals of a call that pause the loop instead of counting against the item (as `services/intake.py`).
_PAUSING = frozenset(
    {"budget_exceeded", "model_not_configured", "provider_key_missing", "provider_error", "rate_limited"}
)


def extract_reader(gateway: ModelGateway, deps: Callable[[], Deps | None]) -> item.Reader:
    """B2's `extract.call` as the loop's reader: the model of the slot `perception.extract` (no default: with
    none the loop pauses `model_not_configured`), the deps' rendered prompt, the item's data block. A cap
    or a provider's refusal pauses the loop (`Paused`), an answer that is not the schema is `PlanInvalid`,
    an item the call declines is `Declined`. Returns the plan's steps' document, `{"plan": [...]}`."""

    async def read(prepared: item.Prepared) -> Any:
        d = deps()
        if d is None:
            raise item.Paused("perception_blob_root_missing")
        try:
            done = await extract.call(gateway, d.rendered, prepared.message, prepared.context)
        except PisaError as refused:
            if refused.code in _PAUSING:
                raise item.Paused(refused.code) from None
            raise
        except extract.Unreadable:
            raise item.PlanInvalid from None
        if isinstance(done, extract.Skipped):
            raise item.Declined(done.code)
        return done.output

    return read


class PerceptionLive:
    def __init__(
        self,
        database_url: str,
        *,
        owner: Owner,
        clock: Callable[[], datetime],
        deps: Callable[[], Deps | None],
        reader: item.Reader,
        ready: Ready | None = None,
    ) -> None:
        self._url = database_url
        self._owner = owner
        self._clock = clock
        self._deps = deps
        self._reader = reader
        self._ready = ready
        self._pool: ConnectionPool | None = None

    # --- the pool ---

    def _pool_(self) -> ConnectionPool:
        if self._pool is None:
            self._pool = ConnectionPool(
                self._url,
                min_size=1,
                max_size=2,
                open=False,
                kwargs={"autocommit": True, "options": f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"},
            )
            self._pool.open()
        return self._pool

    def busy_connections(self) -> int:
        """Pool connections in a transaction right now (a test's check that none is held over a call)."""
        pool = self._pool
        if pool is None:
            return 0
        return int(pool.get_stats().get("pool_size", 0)) - int(pool.get_stats().get("pool_available", 0))

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            await asyncio.to_thread(pool.close)

    # --- the steps ---

    async def tick(self) -> dict[str, int]:
        """The per-item step (every 2 minutes): enqueue the mail synced since the mark, then up to `BATCH`
        pending items in `sent_at` order, one at a time (design 1.4)."""
        d = self._deps()
        if d is None:
            return {"unwired": 1}
        now = self._clock()
        found = await asyncio.to_thread(self._enqueue, now)
        if found is None:
            return {"off": 1}
        enqueued, rows, ctx = found
        counts: Counter[str] = Counter(enqueued=enqueued)
        if rows:
            code = await self._not_ready()
            if code is not None:
                await asyncio.to_thread(self._pause, code, now)
                return {**counts, "paused": 1}
            await asyncio.to_thread(self._resume)
        for row in rows:
            outcome = await self._one(row, ctx, d)
            counts[outcome] += 1
            if outcome == "paused":
                break
        _log.info("perception_tick", **counts)
        return dict(counts)

    async def hour(self) -> dict[str, int]:
        """Every minute; does nothing unless a full hour passed since the last check (design 1.3)."""
        d = self._deps()
        if d is None:
            return {"unwired": 1}
        return await asyncio.to_thread(self._hour, self._clock(), self._owner.tz, d)

    async def night(self) -> dict[str, int]:
        """At 00:10 user time for the day that just ended (design 1.5): no model call."""
        d = self._deps()
        if d is None:
            return {"unwired": 1}
        done = await asyncio.to_thread(self._night, self._clock(), self._owner.tz, d)
        _log.info("perception_night", **done)
        return done

    async def retention(self) -> dict[str, int]:
        """Expiry and the disconnect purge (design 4.2). Runs whether or not perception is on, and without the
        feature: it reads only the store. Takes the PERCEPTION lock for the run."""
        d = self._deps()
        if d is None:
            return await asyncio.to_thread(self._unwired_retention)
        done = await asyncio.to_thread(self._retention, self._clock(), d)
        _log.info("perception_retention", **done)
        return done

    # --- state ---

    async def state(self) -> optin.State:
        return await asyncio.to_thread(self._read_state)

    async def turn_on(self) -> optin.State:
        """Start reading now (D6: no backfill). `NotReady` says what is missing; nothing is half on."""
        if self._deps() is None:
            raise NotReady("perception_blob_root_missing")
        if self._ready is not None and (code := await self._ready()) is not None:
            raise NotReady(code)
        return await asyncio.to_thread(self._set, True, self._clock())

    async def turn_off(self) -> optin.State:
        """Stop reading (D7): the data stays under retention; the second button erases."""
        return await asyncio.to_thread(self._set, False, self._clock())

    async def maybe_late(self, lang: str) -> list[dict[str, Any]]:
        """`GET /v1/perception/maybe_late`: empty while the opt-in is off (design 5.5)."""
        d = self._deps()
        if d is None:
            return []
        return await asyncio.to_thread(self._maybe_late, d, lang)

    async def questions(self, lang: str) -> dict[str, Any]:
        """`GET /v1/questions`: the released cards; empty while the opt-in is off. Writes nothing."""
        d = self._deps()
        if d is None:
            return _EMPTY_LISTING | {
                "day": self._clock().astimezone(ZoneInfo(self._owner.tz)).date().isoformat()
            }
        return await asyncio.to_thread(self._questions, d, lang)

    async def answer(
        self,
        question: str,
        reply: str,
        choice: str | None,
        answer_id: str,
        device: str,
        op_id: str,
        lang: str,
    ) -> dict[str, Any]:
        """The user's signed answer (class account); `reply.Busy` propagates (the route: 503 `try_again`)."""
        d = self._need_on(lang)
        return await asyncio.to_thread(self._answer, d, question, reply, choice, answer_id, device, op_id)

    async def undo(self, question: str, device: str, op_id: str, lang: str) -> dict[str, Any]:
        d = self._need_on(lang)
        return await asyncio.to_thread(self._undo, d, question, op_id)

    # --- one item ---

    async def _not_ready(self) -> str | None:
        return await self._ready() if self._ready is not None else None

    async def _one(self, row: queue.Row, ctx: dict[str, Any], d: Deps) -> str:
        """P1 prepare (thread), P2 call (async, no transaction open), P3 store (thread, one transaction)."""
        got = await asyncio.to_thread(self._prepare, row, ctx, d)
        if isinstance(got, str):
            return got  # skipped
        prepared, plan = got
        if plan is None:
            try:
                plan = await self._reader(prepared)
            except item.Paused as paused:
                await asyncio.to_thread(self._pause, paused.code, self._clock())
                return "paused"
            except item.Declined as declined:
                return await asyncio.to_thread(self._skip, row, declined.code)
            except item.PlanInvalid:
                if row.attempts + 1 >= queue.TRIES:
                    return await self._unread(row, prepared, d, "plan_invalid")  # the last try
                return await asyncio.to_thread(self._tried, row, "plan_invalid")
            except Exception as exc:
                _log.warning("perception_call_failed", cause=exc.__class__.__name__)
                if row.attempts + 1 >= queue.TRIES:
                    return await self._unread(row, prepared, d, "call_failed")  # never read: same hold
                return await asyncio.to_thread(self._tried, row, "call_failed")
            await asyncio.to_thread(self._keep, prepared, plan)
        try:
            return await asyncio.to_thread(self._store, prepared, plan, d)
        except Exception as exc:
            _log.warning("perception_store_failed", cause=exc.__class__.__name__)
            return await asyncio.to_thread(self._tried, row, "store_failed")

    # --- the sync phases (each on a connection of the pool) ---

    def _lock(self, conn: psycopg.Connection) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (locks.PERCEPTION,))

    def _context(self, conn: psycopg.Connection, d: Deps) -> dict[str, Any]:
        account = conn.execute(
            "SELECT lower(account) FROM connector_accounts WHERE connector = 'google' ORDER BY account "
            "LIMIT 1"
        ).fetchone()
        mine = str(account[0]) if account else ""
        aliases = [
            str(r[0])
            for r in conn.execute(
                "SELECT alias FROM owner_identity WHERE account = %s AND confirmed_at IS NOT NULL", (mine,)
            ).fetchall()
        ]
        return {
            "account": mine,
            "owner_addresses": [a for a in [mine, *aliases] if a],
            "lang": str(self._owner.language),
            "channel": GOOGLE_CHANNEL,
            "carrier_domains": sorted(d.types.carrier_domains),
            "zone": self._owner.tz,
        }

    def _enqueue(self, now: datetime) -> tuple[int, list[queue.Row], dict[str, Any]] | None:
        d = self._deps()
        assert d is not None
        with self._pool_().connection() as conn:
            if not optin.enabled(conn):
                return None
            with conn.transaction():
                self._lock(conn)
                inserted = queue.admit(conn, now)
            return inserted, queue.pending(conn, now, live.BATCH), self._context(conn, d)

    def _prepare(
        self, row: queue.Row, ctx: dict[str, Any], d: Deps
    ) -> str | tuple[item.Prepared, Any | None]:
        now = self._clock()
        with self._pool_().connection() as conn:
            mail = queue.mail_of(conn, row.source_ref)
            raw: bytes | None = None
            code: str | None = "gone" if mail is None else None
            if mail is not None:
                try:
                    raw = item.mail_bytes(mail)
                except (ValueError, MessageError):
                    code = "raw_item_invalid"  # a row that cannot be rendered never blocks the queue
                else:
                    code = "no_body" if raw is None else None
            prepared: item.Prepared | item.Skip | None = None
            if mail is not None and raw is not None:
                one = {
                    **ctx,
                    "folder": "sent" if "SENT" in mail.labels else "inbox",
                    "source_ref": row.source_ref,
                    "sent_at": mail.sent_at,
                }
                thread = queue.gmail_thread(mail)
                if thread is not None:
                    one["thread_ref"] = thread
                prepared = item.prepare(conn, raw, one, d)
                if isinstance(prepared, item.Skip):
                    code = prepared.code
            if code is not None:
                with conn.transaction():
                    self._lock(conn)
                    queue.skip(conn, row.sense, row.source_ref, code, now)
                return "skipped"
            assert isinstance(prepared, item.Prepared)
            if queue.earlier_waiting(conn, row, now):
                return "waiting"  # an earlier item of its thread is still in its tries: no attempt counted
            return prepared, item.cached_plan(conn, prepared)

    def _keep(self, prepared: item.Prepared, plan: Any) -> None:
        with self._pool_().connection() as conn, conn.transaction():
            item.keep_plan(conn, prepared, plan)

    def _store(self, prepared: item.Prepared, plan: Any, d: Deps) -> str:
        with self._pool_().connection() as conn:
            stored = item.store(conn, prepared, plan, self._clock(), self._owner.tz, d)
        return "stored" if stored.observation_id is not None else "skipped"

    async def _unread(self, row: queue.Row, prepared: item.Prepared, d: Deps, code: str) -> str:
        """The item's last try failed: it is stored with an empty plan and the unread mark (F4), its queue row
        `failed`. A store that cannot run leaves the row as `_tried` would (`failed`, no observation)."""
        try:
            stored = await asyncio.to_thread(self._store_unread, row, prepared, d, code)
        except Exception as exc:
            _log.warning("perception_store_failed", cause=exc.__class__.__name__)
            return await asyncio.to_thread(self._tried, row, code)
        return "failed" if stored.observation_id is not None else "skipped"

    def _store_unread(self, row: queue.Row, prepared: item.Prepared, d: Deps, code: str) -> item.Stored:
        with self._pool_().connection() as conn:
            return item.store(
                conn,
                prepared,
                None,
                self._clock(),
                self._owner.tz,
                d,
                unread=True,
                attempts=row.attempts + 1,
                code=code,
            )

    def _tried(self, row: queue.Row, code: str) -> str:
        with self._pool_().connection() as conn, conn.transaction():
            self._lock(conn)
            return queue.tried(conn, row.sense, row.source_ref, code, self._clock(), row.attempts)

    def _skip(self, row: queue.Row, code: str) -> str:
        with self._pool_().connection() as conn, conn.transaction():
            self._lock(conn)
            queue.skip(conn, row.sense, row.source_ref, code, self._clock())
        return "skipped"

    def _pause(self, code: str, now: datetime) -> None:
        with self._pool_().connection() as conn, conn.transaction():
            self._lock(conn)
            optin.pause(conn, code, now)

    def _resume(self) -> None:
        with self._pool_().connection() as conn, conn.transaction():
            optin.resume(conn)

    def _read_state(self) -> optin.State:
        with self._pool_().connection() as conn:
            return optin.read_state(conn)

    def _set(self, on: bool, now: datetime) -> optin.State:
        try:
            with self._pool_().connection() as conn:
                with conn.transaction():
                    self._lock(conn)
                    (optin.set_on if on else optin.set_off)(conn, now)
                return optin.read_state(conn)
        except psycopg.errors.InsufficientPrivilege:
            raise NotReady("perception_store_unavailable") from None

    def _need_on(self, lang: str) -> Deps:
        """The deps, or a refusal: no deps in this process (the blob folder is not wired or not readable here,
        as on `api-lan` under another uid) is 409 `perception_blob_root_missing`, so an answer or an undo is
        never half applied; `perception_off` while the user's opt-in is off."""
        d = self._deps()
        if d is None:
            raise NotReady("perception_blob_root_missing").error(lang)
        with self._pool_().connection() as conn:
            on = optin.enabled(conn)
        if not on:
            raise _kit(d).error("perception_off")
        return d

    def _questions(self, d: Deps, lang: str) -> dict[str, Any]:
        now, zone = self._clock(), self._owner.tz
        with self._pool_().connection() as conn:
            if not optin.enabled(conn):
                return _EMPTY_LISTING | {"day": now.astimezone(ZoneInfo(zone)).date().isoformat()}
            return cards.listing(
                conn, now, lang, config=d.questions, labels=d.labels, types=d.types, zone=zone
            )

    def _maybe_late(self, d: Deps, lang: str) -> list[dict[str, Any]]:
        with self._pool_().connection() as conn:
            if not optin.enabled(conn):
                return []
            done = cards.maybe_late(
                conn, self._clock(), lang, labels=d.labels, types=d.types, zone=self._owner.tz
            )
        return list(done["items"])

    def _after_answer(self, d: Deps) -> Callable[[psycopg.Connection], None]:
        return lambda conn: passes.after_answer(conn, self._clock(), self._owner.tz, d)

    def _answer(
        self, d: Deps, question: str, reply: str, choice: str | None, answer_id: str, device: str, op_id: str
    ) -> dict[str, Any]:
        with self._pool_().connection() as conn:
            return replies.answer(
                conn, _kit(d), question=UUID(question), reply=reply, choice=choice, answer_id=answer_id,
                device=device, op_id=op_id, now=self._clock(), lock=locks.PERCEPTION,
                after=self._after_answer(d),
            )  # fmt: skip

    def _undo(self, d: Deps, question: str, op_id: str) -> dict[str, Any]:
        with self._pool_().connection() as conn:
            return replies.undo(
                conn, _kit(d), question=UUID(question), now=self._clock(), lock=locks.PERCEPTION,
                after=self._after_answer(d), op_id=op_id,
            )  # fmt: skip

    def _hour(self, now: datetime, zone: str, d: Deps) -> dict[str, int]:
        floor = now.replace(minute=0, second=0, microsecond=0)
        with self._pool_().connection() as conn, conn.transaction():
            self._lock(conn)
            row = conn.execute("SELECT enabled, hour_checked FROM perception.live WHERE one").fetchone()
            if row is None or not row[0] or (row[1] is not None and row[1] >= floor):
                return {}
            checked = passes.hour(conn, now, zone, d)
            conn.execute("UPDATE perception.live SET hour_checked = %s WHERE one", (floor,))
        return {"raised": len(checked.raised), "held": len(checked.held)}

    def _night(self, now: datetime, zone: str, d: Deps) -> dict[str, int]:
        with self._pool_().connection() as conn:
            if not optin.enabled(conn):
                return {}
            with conn.transaction():
                self._lock(conn)
                done = passes.night(conn, now, zone, d)
            drained = d.blobs.drain_pending(conn)
        return {
            "corroborated": done.corroborated,
            "contradictions": done.contradictions,
            "released": done.released,
            "expired_turns": done.expired_turns,
            "blobs_left": drained,
        }

    def _disconnected(self, conn: psycopg.Connection) -> frozenset[str]:
        row = conn.execute("SELECT 1 FROM connector_accounts WHERE connector = 'google' LIMIT 1").fetchone()
        return frozenset() if row is not None else frozenset({GOOGLE_CHANNEL})

    def _unwired_retention(self) -> dict[str, int]:
        """No blob root, so no way to destroy a blob: the store must hold nothing (a store with rows and no
        root is a deployment that needs its setting; the step says so and does nothing)."""
        with psycopg.connect(self._url, autocommit=True) as conn:
            row = conn.execute("SELECT count(*) FROM perception.observation").fetchone()
        held = int(row[0]) if row else 0
        if held:
            _log.warning("perception_retention_unwired", observations=held)
        return {"unwired": 1, "observations": held}

    def _retention(self, now: datetime, d: Deps) -> dict[str, int]:
        with psycopg.connect(self._url, autocommit=True) as conn:
            try:
                done = expire.run(
                    conn, now, profile=d.profile, retention=d.catalog.retention, types=d.types, rule=d.rule,
                    blobs=d.blobs, disconnected=self._disconnected(conn), lock=locks.PERCEPTION,
                    lock_wait_s=RETENTION_WAIT_S,
                )  # fmt: skip
            except psycopg.errors.LockNotAvailable:
                return {"busy": 1}  # a batch could not get the lock in time; the next run does the rest
        return {
            "expired": done.expired,
            "purged": done.purged,
            "blobs": done.blobs,
            "retracted": done.retracted,
        }


@lru_cache(maxsize=2)
def _built(blobs: str, key: str | None, rule: str, profile: str) -> Deps | None:
    try:
        return live.build(
            blob_root=Path(blobs),
            secrets_key=SecretStr(key) if key else None,
            rule=rule,  # type: ignore[arg-type]
            profile=profile,
        )
    except (BlobError, live.NotStrict, OSError) as exc:
        _log.warning("perception_not_wired", cause=exc.__class__.__name__, code=str(exc)[:40])
        return None


def deps_for(settings: Settings) -> Deps | None:
    """The loop's dependencies, once per process; None while `PISA_PERCEPTION_BLOBS` is unset, the blob key is
    missing, or the corroboration rule is not `strict` (the steps then do nothing)."""
    own = get_perception_settings()
    if not own.perception_blobs:
        return None
    key = settings.secrets_key.get_secret_value() if settings.secrets_key else None
    return _built(own.perception_blobs, key, own.perception_corroboration, own.perception_profile)


async def has_model(ai: Any) -> bool:
    """The slot `perception.extract` has a model."""
    return any(s["id"] == PERCEPTION_SLOT and s["model"] for s in await ai.slots())


async def has_consent(pool: Any, ollama_base_url: str | None) -> bool:
    """A paired device's consent covers the disclosure as it now is."""
    async with pool.connection() as conn:
        devices = await (await conn.execute("SELECT id FROM devices WHERE revoked_at IS NULL")).fetchall()
        for (device,) in devices:
            if await disclosure.check(conn, device, None, None, ollama_base_url) is None:
                return True
    return False


def readiness(pool: Any, ai: Any, ollama_base_url: str | None) -> Ready:
    """The checks before a model call (design 2, gates 3 and 4): the slot has a model, and a device's
    consent covers the current disclosure. The first code that fails, or None."""

    async def ready() -> str | None:
        if not await has_model(ai):
            return "model_not_configured"
        return None if await has_consent(pool, ollama_base_url) else "ai_consent_required"

    return ready
