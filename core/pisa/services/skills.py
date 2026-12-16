"""The turn's skills (pisa.brain.skills), retrieved by embeddings in pgvector when the user picked an
embedding model for `memory.embed`, else by the free trigram index. Each skill's vector is made once (again
when its key text or the model changes); a turn embeds the user's words once (a paid call, in the ledger,
slot `memory.embed`). Any failure of the embedding path falls back to the trigram index: the turn never waits
on it. The previous turn's skills are kept per device, for a short follow-up."""

import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from psycopg_pool import AsyncConnectionPool

from pisa import catalog
from pisa.brain import skills as brain_skills
from pisa.brain.models.catalog import get_model
from pisa.brain.models.compat import build_compat_embedder, get_caps, resolve_provider
from pisa.brain.models.slots import get_slot
from pisa.brain.skills import Library, Skill, contexts, load
from pisa.db.settings import get_setting
from pisa.domain import google_tier
from pisa.domain.errors import PisaError
from pisa.domain.owner import Owner
from pisa.failures import external_failure
from pisa.infra import ledger
from pisa.infra.fx import usd_to_eur
from pisa.infra.hard_limit import HardLimits
from pisa.infra.keys import KeyStore
from pisa.logging import get_logger
from pisa.services import recipes

SLOT = "memory.embed"
InputType = Literal["query", "document"]
# (texts, what they are) → (the model's ref, one vector each), or None when no embedding model is picked
Embed = Callable[[Sequence[str], InputType], Awaitable[tuple[str, list[list[float]]] | None]]
_log = get_logger("pisa.skills")


def key_hash(skill: Skill) -> str:
    return hashlib.sha256(skill.key_text.encode()).hexdigest()


def _vector(values: Sequence[float]) -> str:
    return "[" + ",".join(f"{v:.7f}" for v in values) + "]"


_LIBRARY: list[tuple[tuple[tuple[str, int, int], ...], Library]] = []


def _library() -> Library:
    """The reviewed skills' index, built once per set of skill files (their names, sizes and
    times, in every catalog root): a runtime is built per test and, on the server, by every minute's job; the
    index is read-only. A changed skill file reloads the catalog and the index."""
    files = sorted(f for root in catalog.roots() for f in (root / "skills").glob("*/SKILL.md"))
    stamp = tuple((str(f), (st := f.stat()).st_size, st.st_mtime_ns) for f in files)
    if not _LIBRARY or _LIBRARY[0][0] != stamp:
        catalog.reload()
        brain_skills.load.cache_clear()
        _LIBRARY[:] = [(stamp, Library(load()))]
    return _LIBRARY[0][1]


def _with(base: Library, rows: Sequence[Any]) -> Library:
    """The catalog's skills plus the kept recipes (a recipe never takes a catalog skill's name)."""
    names = {s.name for s in base.skills}
    added = [
        Skill(
            name=r.name, title=r.title, description=r.description, status=r.status, body=r.body, tools=r.tools
        )
        for r in rows
        if r.name not in names
    ]
    return Library([*base.skills, *added]) if added else base


class SkillsService:
    def __init__(self, pool: AsyncConnectionPool, embed: Embed | None = None) -> None:
        self._pool = pool
        self._embed = embed
        self.library = _library()
        self._previous: dict[uuid.UUID, list[str]] = {}
        # the catalog's skills and this database's kept recipes: (the files' index, the recipes' revision)
        # and the index built from them, this instance's own (another pool's recipes are never its)
        self._with_recipes: tuple[tuple[int, Any], Library] | None = None

    async def current(self) -> Library:
        """The index a turn reads now: the catalog's skills and the kept recipes, which live only in the
        database (`pisa.services.recipes`); built again when a skill file or the recipes table changed (a row
        kept, removed or erased)."""
        base = _library()
        async with self._pool.connection() as conn:
            stamp = (id(base), await recipes.revision(conn))
            if self._with_recipes is None or self._with_recipes[0] != stamp:
                self._with_recipes = (stamp, _with(base, await recipes.loadable(conn)))
        self.library = self._with_recipes[1]
        return self.library

    async def find(
        self,
        words: str,
        device: uuid.UUID | None,
        hour: int,
        *,
        researched: bool = False,
        drawing: bool = False,
        blocks: bool = False,
    ) -> list[tuple[float, Skill]]:
        """The skills for this turn: by embeddings when there is a model, else by trigrams; plus the pins
        (the night, research) and, for a short follow-up, the previous turn's."""
        await self.current()
        ranked = await self._ranked(words)
        found = self.library.search(
            words,
            context=contexts(hour, researched, drawing, blocks),
            previous=self._previous.get(device, []) if device is not None else [],
            ranked=ranked,
        )
        if device is not None:
            self._previous[device] = [s.name for _, s in found]
        return found

    async def _ranked(self, words: str) -> list[tuple[float, Skill]] | None:
        if self._embed is None or not words.strip():
            return None
        try:
            asked = await self._embed([words], "query")
            if asked is None:
                return None
            model_ref, (query,) = asked
            await self._ensure(model_ref)
            async with self._pool.connection() as conn:
                rows = await (
                    await conn.execute(
                        "SELECT name, 1 - (embedding <=> %s::vector) FROM skill_vectors WHERE model_ref = %s "
                        "ORDER BY embedding <=> %s::vector",
                        (_vector(query), model_ref, _vector(query)),
                    )
                ).fetchall()
        except Exception as err:  # the trigram index answers: a turn never waits on embeddings
            _log.warning("skills_embed_failed", error=type(err).__name__)
            return None
        by_name = {s.name: s for s in self.library.skills if not s.pin}
        return [(float(score), by_name[name]) for name, score in rows if name in by_name]

    async def _ensure(self, model_ref: str) -> None:
        """The skills' vectors for this model: made for the ones missing or changed, in one call."""
        assert self._embed is not None
        async with self._pool.connection() as conn:
            have = dict(
                await (
                    await conn.execute(
                        "SELECT name, key_hash FROM skill_vectors WHERE model_ref = %s", (model_ref,)
                    )
                ).fetchall()
            )
        stale = [s for s in self.library.skills if not s.pin and have.get(s.name) != key_hash(s)]
        if not stale:
            return
        made = await self._embed([s.key_text for s in stale], "document")
        if made is None:
            return
        _, vectors = made
        async with self._pool.connection() as conn:
            for skill, vec in zip(stale, vectors, strict=True):
                await conn.execute(
                    "INSERT INTO skill_vectors (name, key_hash, model_ref, embedding, updated_at) "
                    "VALUES (%s, %s, %s, %s::vector, now()) ON CONFLICT (name) DO UPDATE SET "
                    "key_hash = EXCLUDED.key_hash, model_ref = EXCLUDED.model_ref, "
                    "embedding = EXCLUDED.embedding, updated_at = now()",
                    (skill.name, key_hash(skill), model_ref, _vector(vec)),
                )


def gateway_embed(
    pool: AsyncConnectionPool,
    keys: KeyStore,
    clock: Callable[[], datetime],
    owner: Owner,
    hard_limits: HardLimits,
    *,
    ollama_base_url: str | None = None,
    http_client: Any = None,
) -> Embed:
    """The production embedder: the `memory.embed` slot's model, its key from Pisa's store, each call reserved
    and settled in the ledger. The model is OpenAI's (its embeddings API), or one on the operator's own server
    whose probe found embeddings (its `/v1/embeddings`, at no price). None when no model is picked, or it is
    neither. The vectors are kept with the model's ref, so a new model's search never reads the old one's.
    `http_client`: tests (an own server's fake)."""

    async def embed(texts: Sequence[str], kind: InputType) -> tuple[str, list[list[float]]] | None:
        from pydantic_ai.embeddings import Embedder
        from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
        from pydantic_ai.providers.openai import OpenAIProvider

        async with pool.connection() as conn:
            slot = await get_slot(conn, SLOT)
            if not slot.model:
                return None
            provider, _, model_id = slot.model.partition(":")
            if provider == "openai":
                key = await keys.get(conn, "openai")
                if not key:
                    return None
                embedder: Any = OpenAIEmbeddingModel(model_id, provider=OpenAIProvider(api_key=key))
            else:
                spec = await resolve_provider(conn, provider, ollama_base_url)
                if spec is None or not spec.compatible:
                    return None
                if google_tier.governs(spec.id, spec.base_url) and not google_tier.models_allowed(
                    await get_setting(conn, "settings")
                ):
                    # RAIL: the same as the gateway's: no text of theirs to Google's unpaid services, and
                    # before the server is probed or called
                    _log.info("google_ai_tier_refused", code=google_tier.CODE, slot=SLOT)
                    raise PisaError(google_tier.CODE, *google_tier.refusal(owner.tag, talker=False))
                if not (await get_caps(conn, spec.id, model_id)).has("embeddings"):
                    return None  # its probe found no embeddings (or it was never probed)
                key = await keys.get(conn, spec.id)
                embedder = build_compat_embedder(spec, model_id, key, http_client)
            model = await get_model(conn, slot.model)
            rate = await usd_to_eur(conn)
            per_mtok = Decimal(str(model.input_usd_per_mtok or 0)) if model is not None else Decimal(0)
            estimate = (per_mtok * Decimal(sum(len(t) for t in texts)) / 4 / 1_000_000 * rate).quantize(
                Decimal("0.000001")
            )
            call_id = await ledger.reserve(
                conn, slot=SLOT, model_ref=slot.model, estimate_eur=estimate, price_known=model is not None,
                trace_id=uuid.uuid4().hex, now=clock(), tz=owner.tz, hard=hard_limits,
            )  # fmt: skip
        started = time.monotonic()
        try:
            result = await Embedder(embedder).embed(list(texts), input_type=kind)
        except Exception as err:
            external_failure(provider, f"embeddings {SLOT}", type(err).__name__, err, key)
            async with pool.connection() as conn:
                spent = int((time.monotonic() - started) * 1000)
                await ledger.fail(conn, call_id, error_code="provider_error", latency_ms=spent, now=clock())
            raise
        tokens = result.usage.input_tokens or 0
        async with pool.connection() as conn:
            cost = (per_mtok * Decimal(tokens) / 1_000_000 * rate).quantize(Decimal("0.000001"))
            spent = int((time.monotonic() - started) * 1000)
            await ledger.settle(
                conn, call_id, input_tokens=tokens, output_tokens=0, cost_eur=cost,
                price_known=model is not None, latency_ms=spent, now=clock(),
            )  # fmt: skip
        return slot.model, [list(v) for v in result.embeddings]

    return embed
