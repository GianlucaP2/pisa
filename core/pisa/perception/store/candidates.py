"""The candidate search for a new observation (spec 3.7 Q3, T4.2): the routes in one statement, the ranks
merged by code, and each candidate's card data with the (source, subject) pairs it was seen in.

`routes(conn, query)` is Q3 itself, without the vector route (A-8: the embedding table comes with an
encoder). Its seeds, each with a fixed route score:

- `key` (1.0): a live facet whose (name, normalized value) is one of the query's keys (`facet_lookup`);
- `thread` (0.8): a node supported by an observation of the query's thread (`thread_ref`), or by an earlier
  revision of the same capture (the same `source` and `subject`: a record's revision chain is its thread;
  `obs_thread`, `support_obs`);
- `expectation` (0.6): the matter of an open expectation whose window holds the query's time and whose senses
  hold its sense (`expect_open`; the table is filled by the replay, M5);
- `party` (0.4): an entity of one of the query's party types supported by an observation of the query's
  source (the courier a tracking feed is: the source itself names the party);
- `time_party` (0.4, or 0.5 when the matter binds a `party` seed by a role): a matter, not closed, of a type
  whose playbook expects this sense (`windows`), with an event seen within that type's window of the query's
  time. The window is the widest upper bound of the playbook's expectations that list the sense, counted
  either way from the query's time; a window `stated` or counted from a facet has no bound here and is not
  used.

and one hop from every seed (`graph`, half the seed's score) along a live `part_of`, `role` or `contains`
edge, from its source to its target, as Q3 states it; with `roles_back` (a record's search) also along a
live `role` edge walked back from the entity to its matter (a role points from the matter to the entity,
and the entity is what a record names). Code merges the ranks: a node's score is its best route's, its
routes all those that found it.

`find(conn, query)` adds what code needs of each candidate (`Found`): its card fields (key and soft facets as
shown, a matter's roles), the normalized names its role entities hold, the (source, subject) pairs of the
observations that support it or its facets (`seen`) and, for a matter, those of the observations supporting
the events joined to it by a live `part_of` (`chain`), the time of the nearest of those to the query's
time, and the event kinds its awaited expectations of the query's sense, whose window holds the query's
time, name (`expected`: what a field map's expectation join reads, `tools/fieldmap.py`), and those whose
window had ended by then (`late`: awaited, not seen in time; the binder's tie, `store/binder.py`). Nothing
here reads words: facets are matched by stored normalized value, times by range.

`rank(conn, query, ranking)` is what an extraction call is shown: the candidates the call needs are
matters, and the entities to bind roles to. It ranks matters directly by the evidence that reaches each
(a stated key or name its cluster, its role entities or its events hold; its thread; a sender of one of its
items; the playbook's window; an open expectation; how near its nearest item is), summed with weights that
are catalog data (`catalog/ranking.toml`, fitted on a train set of synthetic lives), never by the hop from
one entity; the thread and sender routes reach only the matters the thread's or the sender's items made or
joined, not every node they support; the user's own nodes are never a candidate; and every tie is broken
by structure. Its cost is bounded by the query's time, not by the size of the store (spec 3.7, Q3 under
100 ms): the matters no route reaches are swept only within the widest window of the playbooks that expect
the sense, or while they await an event (an expectation open now, or overdue); a sender's domain counts only
within that window; and card data is read only for the candidates an extraction call is shown. The routes'
statement is planned for each call's own values, never prepared (a generic plan cannot see how narrow the
window is). `routes` and `find` stay Q3 as
written (ties now broken by the earliest support, by capture time then observation id, then the node's
identity digest, and only then the id: an answer's observation id names its question's random id, so it
never decides alone, W9), for a record's field map and `graph.search`.
"""

import hashlib
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pisa.catalog.graph import GraphTypes
from pisa.catalog.loader import BUILTIN_ROOT
from pisa.perception.tools.run import contains_whole, normalize

ROUTES = ("key", "thread", "expectation", "party", "time_party", "graph")
_ONE_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


@dataclass(frozen=True)
class Query:
    """What a new observation offers the search. Every field is optional; an empty query finds nothing."""

    keys: tuple[tuple[str, str], ...] = ()  # (facet name, normalized value)
    thread: str | None = None
    source: str | None = None
    subject: str | None = None  # with `source`: the same capture's earlier revisions
    at: datetime | None = None
    sense: str | None = None
    party_types: tuple[str, ...] = ()  # entity types the source itself identifies
    # matter type -> how far either way from `at` the time-and-party route looks
    windows: Mapping[str, timedelta] = field(default_factory=lambda: MappingProxyType({}))
    roles_back: bool = False  # also hop from an entity back to the matters whose live roles bind it
    names: tuple[str, ...] = ()  # `rank`: normalized values of live name facets the item states whole
    actors: tuple[str, ...] = ()  # `rank`: "scheme:value" (normalized) of the actor's ids, not the user's
    limit: int = 20


@dataclass(frozen=True)
class Found:
    """One candidate as code found it."""

    node: UUID
    type: str
    node_class: str
    routes: tuple[str, ...]
    score: float
    facets: tuple[tuple[str, str], ...] = ()  # key and soft facets: (name, value as shown)
    roles: tuple[tuple[str, str], ...] = ()  # a matter's live roles: (label, entity node id)
    role_names: tuple[tuple[str, str], ...] = ()  # (label, normalized name) its role entities hold
    seen: frozenset[tuple[str, str]] = frozenset()  # (source, subject) of the observations it rests on
    chain: frozenset[tuple[str, str]] = frozenset()  # a matter: (source, subject) of its live events' ones
    nearest: datetime | None = None  # a matter: its observation nearest the query's time
    status: str | None = None  # a matter's replayed status, None before any replay
    # a matter (`find` with a time and a sense): the event kinds its awaited expectations of the sense, whose
    # window holds the time, name (open, or missed: awaited and not seen in time)
    expected: tuple[str, ...] = ()
    # a matter: the event kinds its awaited expectations of the sense name whose window ended by the time
    # (still open, or missed: the step is late), read by the binder as a tie (`binder.decide`), never a join
    late: tuple[str, ...] = ()


def _duration(text: str) -> timedelta | None:
    m = _ONE_DURATION.match(text)
    if m is None:
        return None
    d, h, mins = (int(x) if x else 0 for x in m.groups())
    return timedelta(days=d, hours=h, minutes=mins)


def windows(types: GraphTypes, sense: str) -> dict[str, timedelta]:
    """Matter node type -> the widest upper bound of its playbook's expectations that list `sense` (an
    expectation counted from a state's entry: `P1D/P5D` gives five days). Types with none are absent. A
    step awaited only as an alternative outcome, never alarmed (`on_miss = "ignore"`, W7-1: a cancellation,
    a reschedule), widens no window: the step awaited next and the expected checks do."""
    out: dict[str, timedelta] = {}
    for matter in types.matters.values():
        for exp in matter.expect:
            if sense not in exp.senses or (exp.moves_state and exp.on_miss == "ignore"):
                continue
            for alternative in exp.window.split("|"):
                start, _, end = alternative.partition("/")
                if not end or _duration(start) is None:  # `stated`, or counted from a facet
                    continue
                span = _duration(end)
                if span is not None:
                    node = matter.matter.node
                    out[node] = max(out.get(node, span), span)
    return out


_Q3 = """
WITH seed(node_id, route, s) AS (
    SELECT f.node_id, 'key', 1.0::float8 FROM perception.facet f
    WHERE upper_inf(f.sys)
      AND (f.name, f.value_norm) IN (SELECT * FROM unnest(%(kn)s::text[], %(kv)s::text[]))
    UNION ALL
    SELECT s.target_id, 'thread', 0.8 FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id
    WHERE s.target_kind = 'node'
      AND (o.thread_ref = %(thread)s OR (o.source = %(source)s AND o.subject = %(subject)s))
    UNION ALL
    SELECT x.matter_id, 'expectation', 0.6 FROM perception.expectation x
    WHERE x.state = 'open' AND x.time_window @> %(at)s::timestamptz AND %(sense)s = ANY (x.senses)
    UNION ALL
    SELECT s.target_id, 'party', 0.4 FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id JOIN perception.node n ON n.id = s.target_id
    WHERE s.target_kind = 'node' AND o.source = %(source)s AND n.type = ANY (%(party)s::text[])
), timed AS (
    SELECT m.id AS node_id, 'time_party' AS route,
           CASE WHEN EXISTS (
               SELECT 1 FROM perception.edge r JOIN seed p ON p.node_id = r.to_id AND p.route = 'party'
               WHERE r.from_id = m.id AND r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys))
           THEN 0.5 ELSE 0.4 END::float8 AS s
    FROM perception.node m JOIN unnest(%(mt)s::text[], %(mw)s::interval[]) w(type, span) ON w.type = m.type
    LEFT JOIN perception.matter_head h ON h.matter_id = m.id
    WHERE m.class = 'matter' AND coalesce(h.status, 'open') = 'open' AND EXISTS (
        SELECT 1 FROM perception.edge e
        JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = e.from_id
        JOIN perception.observation o ON o.id = s.observation_id
        WHERE e.to_id = m.id AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
          AND o.t_captured BETWEEN %(at)s::timestamptz - w.span AND %(at)s::timestamptz + w.span)
), seeds AS (SELECT * FROM seed UNION ALL SELECT * FROM timed), hop AS (
    SELECT e.to_id AS node_id, 'graph' AS route, 0.5 * x.s AS s
    FROM seeds x JOIN perception.edge e ON e.from_id = x.node_id
    WHERE upper_inf(e.sys) AND e.status = 'live' AND e.type IN ('part_of', 'role', 'contains')
    UNION ALL
    SELECT e.from_id, 'graph', 0.5 * x.s FROM seeds x JOIN perception.edge e ON e.to_id = x.node_id
    WHERE %(back)s AND upper_inf(e.sys) AND e.status = 'live' AND e.type = 'role'
)
SELECT node_id, array_agg(DISTINCT route ORDER BY route), max(s) FROM
(SELECT * FROM seeds UNION ALL SELECT * FROM hop) u
GROUP BY node_id ORDER BY max(s) DESC,
  (SELECT min(o.t_captured) FROM perception.support s JOIN perception.observation o ON o.id = s.observation_id
   WHERE s.target_kind = 'node' AND s.target_id = u.node_id) NULLS LAST,
  (SELECT s.observation_id FROM perception.support s JOIN perception.observation o ON o.id = s.observation_id
   WHERE s.target_kind = 'node' AND s.target_id = u.node_id
   ORDER BY o.t_captured, s.observation_id LIMIT 1) NULLS LAST,
  (SELECT n.idem FROM perception.node n WHERE n.id = u.node_id) NULLS LAST, node_id
LIMIT %(limit)s
"""


def routes(conn: psycopg.Connection, query: Query) -> list[tuple[UUID, list[str], float]]:
    """Q3 without the vector route: (node id, its routes, its best route's score), best first."""
    types = sorted(query.windows) if query.at is not None and query.sense is not None else []
    rows = conn.execute(
        _Q3,
        {
            "kn": [k for k, _ in query.keys],
            "kv": [v for _, v in query.keys],
            "thread": query.thread,
            "source": query.source,
            "subject": query.subject if query.source is not None else None,
            "at": query.at,
            "sense": query.sense,
            "party": list(query.party_types) if query.source is not None else [],
            "mt": types,
            "mw": [query.windows[t] for t in types],
            "back": query.roles_back,
            "limit": query.limit,
        },
    ).fetchall()
    return [(r[0], list(r[1]), float(r[2])) for r in rows]


_CARDS = """
SELECT n.id, n.type, n.class, h.status,
  ARRAY(SELECT ARRAY[f.name, f.value_shown] FROM perception.facet f
        WHERE f.node_id = n.id AND upper_inf(f.sys) AND f.strength IN ('key', 'soft')
          AND f.value_shown IS NOT NULL ORDER BY f.name, f.id),
  ARRAY(SELECT ARRAY[r.label, r.to_id::text] FROM perception.edge r
        WHERE r.from_id = n.id AND r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys)
        ORDER BY r.label, r.to_id),
  ARRAY(SELECT DISTINCT ARRAY[r.label, f.value_norm] FROM perception.edge r JOIN perception.facet f
        ON f.node_id = r.to_id AND upper_inf(f.sys) AND f.strength = 'name'
        WHERE r.from_id = n.id AND r.type = 'role' AND r.status = 'live' AND upper_inf(r.sys)),
  ARRAY(SELECT DISTINCT ARRAY[o.source, o.subject]
        FROM (SELECT s.observation_id FROM perception.support s
              WHERE s.target_kind = 'node' AND s.target_id = n.id
              UNION ALL
              SELECT s.observation_id FROM perception.facet f JOIN perception.support s
                ON s.target_kind = 'facet' AND s.target_id = f.id WHERE f.node_id = n.id) s
        JOIN perception.observation o ON o.id = s.observation_id),
  ARRAY(SELECT DISTINCT ARRAY[o.source, o.subject] FROM perception.edge e
        JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = e.from_id
        JOIN perception.observation o ON o.id = s.observation_id
        WHERE e.to_id = n.id AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)),
  (SELECT o.t_captured FROM perception.edge e
        JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = e.from_id
        JOIN perception.observation o ON o.id = s.observation_id
        WHERE n.class = 'matter' AND e.to_id = n.id AND e.type = 'part_of' AND e.status = 'live'
          AND upper_inf(e.sys)
        ORDER BY abs(extract(epoch FROM o.t_captured - %(at)s::timestamptz)), o.t_captured LIMIT 1)
FROM perception.node n LEFT JOIN perception.matter_head h ON h.matter_id = n.id WHERE n.id = ANY (%(ids)s)
"""


def _cards(
    conn: psycopg.Connection, ranked: Sequence[tuple[UUID, Sequence[str], float]], at: datetime | None
) -> list[Found]:
    """Each ranked node's card data (see the module docstring), in the order given."""
    if not ranked:
        return []
    rows = {
        r[0]: r for r in conn.execute(_CARDS, {"ids": [node for node, _, _ in ranked], "at": at}).fetchall()
    }
    out = []
    for node, found_by, score in ranked:
        row = rows.get(node)
        if row is None:
            continue
        _, type_, cls, status, facets, roles, names, seen, chain, nearest = row
        out.append(
            Found(
                node=node,
                type=type_,
                node_class=cls,
                routes=tuple(found_by),
                score=score,
                facets=tuple((a, b) for a, b in facets),
                roles=tuple((a, b) for a, b in roles),
                role_names=tuple(sorted((a, b) for a, b in names)),
                seen=frozenset((a, b) for a, b in seen),
                chain=frozenset((a, b) for a, b in chain),
                nearest=nearest if at is not None else None,
                status=status,
            )
        )
    return out


_EXPECTED = """
SELECT x.matter_id,
       coalesce(array_agg(DISTINCT k ORDER BY k) FILTER (WHERE x.time_window @> %(at)s::timestamptz), '{}'),
       coalesce(
           array_agg(DISTINCT k ORDER BY k) FILTER (WHERE upper(x.time_window) <= %(at)s::timestamptz), '{}'
       )
FROM perception.expectation x CROSS JOIN LATERAL unnest(string_to_array(x.event_type, '|')) k
WHERE x.matter_id = ANY (%(ids)s) AND x.state IN ('open', 'missed') AND %(sense)s = ANY (x.senses)
  AND (x.time_window @> %(at)s::timestamptz OR upper(x.time_window) <= %(at)s::timestamptz)
GROUP BY x.matter_id
"""


def find(conn: psycopg.Connection, query: Query) -> list[Found]:
    """`routes`, with each candidate's card data (see the module docstring), best first; with a time and a
    sense, each matter's `expected` event kinds."""
    found = _cards(conn, routes(conn, query), query.at)
    matters = [f.node for f in found if f.node_class == "matter"]
    if query.at is None or query.sense is None or not matters:
        return found
    awaited = {
        m: (tuple(now), tuple(late))
        for m, now, late in conn.execute(
            _EXPECTED, {"ids": matters, "at": query.at, "sense": query.sense}
        ).fetchall()
    }
    return [
        replace(f, expected=awaited[f.node][0], late=awaited[f.node][1]) if f.node in awaited else f
        for f in found
    ]


# the stored quotes of the evidence a matter's own mails give it: the matter node's, its live `part_of` edges'
# and their events' supports from a mail (never a look-alike's), on a segment that is the mail's own text (not
# an instruction, not quoted, forwarded, a signature or boilerplate); with the mail's trust
_MAIL_QUOTES = """
SELECT t.matter_id, s.quote, o.id, o.t_captured, o.trust FROM (
    SELECT m AS matter_id, 'node' AS kind, m AS target_id FROM unnest(%(ids)s::uuid[]) m
    UNION ALL
    SELECT e.to_id, 'edge', e.edge_id FROM perception.edge e
    WHERE e.to_id = ANY (%(ids)s) AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
    UNION ALL
    SELECT e.to_id, 'node', e.from_id FROM perception.edge e
    WHERE e.to_id = ANY (%(ids)s) AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
) t
JOIN perception.support s ON s.target_kind = t.kind AND s.target_id = t.target_id
JOIN perception.observation o ON o.id = s.observation_id
JOIN perception.segment g ON g.id = s.segment_id
WHERE s.kind = 'evidence' AND s.state = 'resolved' AND s.quote IS NOT NULL AND NOT s.as_read
  AND o.sense = 'mail' AND o.trust <> 'lookalike'
  AND NOT g.instruction AND g.origin NOT IN ('quoted', 'forwarded', 'signature', 'boilerplate')
"""


def _stating_quotes(
    conn: psycopg.Connection, matters: Sequence[UUID], types: GraphTypes | None
) -> list[tuple[UUID, str, bytes, datetime]]:
    """`_MAIL_QUOTES` of the matters, kept only from a mail whose author may say a record is the matter's:
    the user's own mail (`owner_proven`), or a mail from an anchored party of that matter
    (`party.anchored_observations`, with `types` the catalog's carriers; a look-alike never). A key that
    only an unanchored sender states ties nothing (A1's W8-3 ruling 1): anyone can write a real tracking
    number into a mail."""
    from pisa.perception.store import party  # party is heavier than the search needs at import

    rows = conn.execute(_MAIL_QUOTES, {"ids": list(matters)}).fetchall()
    outside: dict[UUID, set[bytes]] = {}
    for matter, _, obs, _, trust in rows:
        if trust != "owner_proven":
            outside.setdefault(matter, set()).add(bytes(obs))
    anchored = {m: party.anchored_observations(conn, m, obs, types) for m, obs in outside.items()}
    return [
        (matter, quote, bytes(obs), captured)
        for matter, quote, obs, captured, trust in rows
        if trust == "owner_proven" or bytes(obs) in anchored.get(matter, frozenset())
    ]


def keys_stated(
    conn: psycopg.Connection,
    matters: Sequence[UUID],
    values: Sequence[str],
    types: GraphTypes | None = None,
) -> dict[UUID, frozenset[str]]:
    """Of the normalized key `values` (a record's, such as its tracking number), those that stand whole in
    the stored quote of the evidence a matter's own mails give it (`_MAIL_QUOTES`), from the user's own mail
    or an anchored party's (`_stating_quotes`): the matter's own mail names the record's key (a marketplace's
    label mail names the parcel the courier then tracks). A purged quote states nothing. Structure only:
    values compared as `run.normalize` makes them, whole."""
    if not matters or not values:
        return {}
    out: dict[UUID, set[str]] = {}
    for matter, quote, _, _ in _stating_quotes(conn, matters, types):
        text = normalize(quote)
        hit = {v for v in values if contains_whole(text, v)}
        if hit:
            out.setdefault(matter, set()).update(hit)
    return {m: frozenset(v) for m, v in out.items()}


def runs_of(text: str) -> list[str]:
    """The runs of consecutive words of a normalized `text` that hold more than half of its words and at
    least two, longest first: what of a record's title a mail must state, as one run, to name the same
    thing (a title is the thing's name with a word or two of the calendar's own)."""
    words = text.split()
    least = max(2, len(words) // 2 + 1)
    return [
        " ".join(words[i : i + n])
        for n in range(len(words), least - 1, -1)
        for i in range(len(words) - n + 1)
    ]


def titles_stated(
    conn: psycopg.Connection,
    matters: Sequence[UUID],
    texts: Sequence[str],
    types: GraphTypes | None = None,
) -> dict[UUID, frozenset[str]]:
    """Of the normalized string fields `texts` of a record (a calendar row's title), those most of whose
    words stand whole, as one run (`runs_of`), in the stored quote of the evidence a matter's own mails give
    it, from the user's own mail or an anchored party's (`_stating_quotes`, as for `keys_stated`): the
    matter's own mail names what the row is about (the item a delivery slot is for). A purged quote states
    nothing. Structure only: runs of the field's own words, compared whole; no word is read for what it
    means."""
    runs = {t: r for t in texts if (r := runs_of(t))}
    if not matters or not runs:
        return {}
    out: dict[UUID, set[str]] = {}
    for matter, quote, _, _ in _stating_quotes(conn, matters, types):
        text = normalize(quote)
        hit = {t for t, rs in runs.items() if any(contains_whole(text, r) for r in rs)}
        if hit:
            out.setdefault(matter, set()).update(hit)
    return {m: frozenset(v) for m, v in out.items()}


def mails_stating(conn: psycopg.Connection, matter: UUID, values: Sequence[str]) -> list[bytes]:
    """The matter's own mails (`_MAIL_QUOTES`, whoever wrote them) whose stored quote states one of the
    normalized key `values` whole, in capture order (then id): the mails that tie a record of that key to the
    matter, as `keys_stated` reads them (W8-3: who said a key-joined record is the matter's). Unlike
    `keys_stated`, every author counts: a record once joined stays a key join, whatever anchors since."""
    if not values:
        return []
    found: dict[bytes, datetime] = {}
    for _, quote, obs, captured, _ in conn.execute(_MAIL_QUOTES, {"ids": [matter]}).fetchall():
        text = normalize(quote)
        if any(contains_whole(text, v) for v in values):
            found[bytes(obs)] = captured
    return sorted(found, key=lambda o: (found[o], o))


# -- the ranking an extraction call is shown (T4.2 to stage 0's bar) --------------------------------------

RANKING_FILE = BUILTIN_ROOT / "ranking.toml"
RANKING_FORMAT = "ranking-1"
# a candidate matter's features and their levels (see `rank`)
FEATURES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "key": ("sole", "several", "shared", "no"),
        "name": ("sole", "several", "shared", "no"),
        "thread": ("sole", "shared", "none"),
        "sender": ("address", "domain", "none"),
        "window": ("yes", "no"),
        "expectation": ("yes", "no"),
        "dt": ("le_1h", "le_1d", "le_3d", "le_7d", "le_30d", "more"),
        "status": ("open", "closed"),
    }
)
_DT = (
    (timedelta(hours=1), "le_1h"),
    (timedelta(days=1), "le_1d"),
    (timedelta(days=3), "le_3d"),
    (timedelta(days=7), "le_7d"),
    (timedelta(days=30), "le_30d"),
)
# the route each feature level stands for in a candidate's `routes` (a level absent here is no route)
_ROUTE_OF = MappingProxyType(
    {
        "key:sole": "key",
        "key:several": "key",
        "key:shared": "key",
        "name:sole": "name",
        "name:several": "name",
        "name:shared": "name",
        "thread:sole": "thread",
        "thread:shared": "thread",
        "sender:address": "sender",
        "sender:domain": "sender",
        "window:yes": "time_party",
        "expectation:yes": "expectation",
    }
)


class RankingFileError(ValueError):
    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__(f"{len(problems)} ranking file problem(s)")
        self.problems = tuple(problems)


class _RankingFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["ranking-1"]
    matters: int = Field(ge=1, le=20)
    weights: dict[str, dict[str, float]]


@dataclass(frozen=True)
class Ranking:
    """The ranking's weights (catalog data): per feature level, what it adds to a matter's score; and how
    many matter cards an extraction call is shown (`matters`, of the query's `limit`)."""

    weights: Mapping[str, Mapping[str, float]]
    matters: int
    digest: str

    def of(self, name: str, level: str) -> float:
        return self.weights.get(name, {}).get(level, 0.0)


def ranking_from(doc: Mapping[str, object]) -> Ranking:
    """The ranking from a parsed file; `RankingFileError` names every problem (path and code only)."""
    try:
        parsed = _RankingFile.model_validate(doc)
    except ValidationError as error:
        raise RankingFileError(
            [".".join(str(x) for x in e["loc"]) + ": " + e["type"] for e in error.errors()]
        ) from None
    problems = []
    for name, levels in parsed.weights.items():
        if name not in FEATURES:
            problems.append(f"weights.{name}: unknown_feature")
            continue
        problems += [f"weights.{name}.{lv}: unknown_level" for lv in levels if lv not in FEATURES[name]]
    if problems:
        raise RankingFileError(problems)
    body = json.dumps(parsed.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    frozen = MappingProxyType({k: MappingProxyType(dict(v)) for k, v in sorted(parsed.weights.items())})
    return Ranking(frozen, parsed.matters, hashlib.sha256(body.encode("utf-8")).hexdigest())


def load_ranking(path: Path = RANKING_FILE) -> Ranking:
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        raise RankingFileError(["toml_syntax"]) from None
    return ranking_from(doc)


@dataclass(frozen=True)
class Ranked:
    """What `rank` found: every candidate matter, best first, with its feature levels ("name:level", in
    `FEATURES` order) and score; and the entity candidates, in the order they are shown. Only the candidates
    an extraction call is shown (`shown`, up to the query's `limit`) carry their card data; the others hold
    their node, type, class, routes, score and (a matter) status only."""

    matters: tuple[Found, ...]
    features: Mapping[UUID, tuple[str, ...]]
    entities: tuple[Found, ...]
    limit: int = 20  # the query's: `shown` never shows more

    def shown(self, ranking: Ranking, limit: int) -> list[Found]:
        """The cards an extraction call is shown: the best `ranking.matters` matters, then entities up to
        `limit` (at most the query's) in all."""
        limit = min(limit, self.limit)
        matters = list(self.matters[: min(ranking.matters, limit)])
        return matters + list(self.entities[: max(0, limit - len(matters))])


# the routes that reach a matter: each seed is a node, and a seed reaches the matter it is, the matter its
# event is part of, and (for `key` and `name`, which find entities) the matters whose live role binds a node
# of its cluster or that a document documents. `thread` and `sender` reach only through the matter itself
# or its events: an entity seen in a conversation or sent by a correspondent is not its matter. A sender's
# address reaches every item it sent (index `obs_actor`); its domain alone (another sender of the same
# domain, perhaps a mail provider's) only the items within `widest` of the query's time. `near` is what the
# observations within `widest` support (index `obs_captured`; each one's supports by `support_obs`), and
# `near_matter` the matters it is or is part of: the window route and the open sweep (`swept`) read them.
# The sweep: every matter `near_matter` holds; every matter with an expectation of the query's sense that is
# open with a window holding the query's time; and every matter with a missed expectation (begun before that
# time, not met) that lists the sense, or whose kind's playbook expects the sense (`mt`): an overdue matter's
# late news may come by any sense its playbook expects (a photo of the parcel whose shipment never showed).
_REACH = """
WITH near AS MATERIALIZED (
    SELECT s.node_id, s.class, s.type, o.t_captured FROM perception.observation o
    CROSS JOIN LATERAL (SELECT n.id AS node_id, n.class, n.type FROM perception.support s
                        JOIN perception.node n ON n.id = s.target_id
                        WHERE s.observation_id = o.id AND s.target_kind = 'node' OFFSET 0) s
    WHERE o.t_captured BETWEEN %(at)s::timestamptz - %(widest)s::interval
                           AND %(at)s::timestamptz + %(widest)s::interval
), near_matter AS MATERIALIZED (
    SELECT i.node_id AS id, i.type, i.t_captured, false AS by_event FROM near i WHERE i.class = 'matter'
    UNION ALL
    SELECT m.id, m.type, i.t_captured, true FROM near i
    JOIN perception.edge e ON e.from_id = i.node_id AND e.type = 'part_of' AND e.status = 'live'
         AND upper_inf(e.sys)
    JOIN perception.node m ON m.id = e.to_id AND m.class = 'matter'
), seed(node_id, route, token) AS (
    SELECT f.node_id, 'key', f.name || ':' || f.value_norm FROM perception.facet f
    WHERE upper_inf(f.sys)
      AND (f.name, f.value_norm) IN (SELECT * FROM unnest(%(kn)s::text[], %(kv)s::text[]))
    UNION ALL
    SELECT f.node_id, 'name', f.value_norm FROM perception.facet f
    WHERE upper_inf(f.sys) AND f.strength = 'name' AND f.value_norm = ANY (%(names)s::text[])
    UNION ALL
    SELECT s.target_id, 'thread', '' FROM perception.support s
    JOIN perception.observation o ON o.id = s.observation_id
    WHERE s.target_kind = 'node'
      AND (o.thread_ref = %(thread)s OR (o.source = %(source)s AND o.subject = %(subject)s))
    UNION ALL
    SELECT DISTINCT s.target_id, 'sender_address', '' FROM perception.observation o
    JOIN perception.support s ON s.observation_id = o.id AND s.target_kind = 'node'
    WHERE perception.actor_keys(o.actor_ids) && %(addr)s::text[] AND o.actor_role <> 'owner'
    UNION ALL
    SELECT DISTINCT s.target_id, 'sender_domain', '' FROM perception.observation o
    JOIN perception.support s ON s.observation_id = o.id AND s.target_kind = 'node'
    WHERE perception.actor_keys(o.actor_ids) && %(domains)s::text[] AND o.actor_role <> 'owner'
      AND o.t_captured BETWEEN %(at)s::timestamptz - %(widest)s::interval
                           AND %(at)s::timestamptz + %(widest)s::interval
), mine AS (
    SELECT x.node_id, x.route, x.token FROM seed x WHERE x.node_id <> ALL (%(me)s::uuid[])
), reach(matter_id, route, token) AS (
    SELECT n.id, x.route, x.token FROM mine x JOIN perception.node n ON n.id = x.node_id
    WHERE n.class = 'matter'
    UNION ALL
    SELECT e.to_id, x.route, x.token FROM mine x JOIN perception.edge e ON e.from_id = x.node_id
    JOIN perception.node m ON m.id = e.to_id
    WHERE m.class = 'matter' AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)
    UNION ALL
    SELECT e.to_id, x.route, x.token FROM mine x JOIN perception.edge e ON e.from_id = x.node_id
    JOIN perception.node m ON m.id = e.to_id
    WHERE x.route IN ('key', 'name') AND m.class = 'matter' AND e.type = 'documents' AND e.status = 'live'
      AND upper_inf(e.sys)
    UNION ALL
    SELECT e.from_id, x.route, x.token FROM mine x JOIN perception.node b ON b.id = x.node_id
    JOIN perception.node c ON c.canonical_id = b.canonical_id
    JOIN perception.edge e ON e.to_id = c.id AND e.type = 'role' AND e.status = 'live' AND upper_inf(e.sys)
    WHERE x.route IN ('key', 'name')
    UNION ALL
    SELECT x.matter_id, 'expectation', '' FROM perception.expectation x
    WHERE x.state = 'open' AND x.time_window @> %(at)s::timestamptz AND %(sense)s = ANY (x.senses)
    UNION ALL
    SELECT m.id, 'window', ''
    FROM near_matter m JOIN unnest(%(mt)s::text[], %(mw)s::interval[]) w(type, span) ON w.type = m.type
    WHERE m.by_event AND m.t_captured BETWEEN %(at)s::timestamptz - w.span AND %(at)s::timestamptz + w.span
)
SELECT DISTINCT 'matter', matter_id, route, token FROM reach
UNION
SELECT DISTINCT 'entity', x.node_id, x.route, '' FROM mine x
JOIN perception.node n ON n.id = x.node_id WHERE n.class = 'entity'
UNION
SELECT DISTINCT 'swept', m.id, '', '' FROM near_matter m
UNION
SELECT DISTINCT 'swept', x.matter_id, '', '' FROM perception.expectation x
WHERE x.state = 'open' AND x.time_window @> %(at)s::timestamptz AND %(sense)s = ANY (x.senses)
UNION
SELECT DISTINCT 'swept', x.matter_id, '', '' FROM perception.expectation x
JOIN perception.node n ON n.id = x.matter_id
WHERE x.state = 'missed' AND lower(x.time_window) <= %(at)s::timestamptz
  AND (%(sense)s = ANY (x.senses) OR n.type = ANY (%(mt)s::text[]))
"""
# the matters the routes reached, and those the open sweep found (`_REACH`'s `swept`) that are not closed:
# status (as replayed, and open when not replayed yet), the gap from the query's time to the nearest
# observation supporting the matter or its live events (seconds), the earliest such observation's time and
# id, and the matter's type
_MATTERS = """
WITH m AS (
    SELECT n.id, n.type, coalesce(h.status, 'open') AS status, h.status AS replayed, n.idem
    FROM perception.node n
    LEFT JOIN perception.matter_head h ON h.matter_id = n.id
    WHERE n.class = 'matter' AND n.id = ANY (%(reached)s::uuid[])
    UNION
    SELECT n.id, n.type, coalesce(h.status, 'open'), h.status, n.idem FROM perception.node n
    LEFT JOIN perception.matter_head h ON h.matter_id = n.id
    WHERE n.class = 'matter' AND n.id = ANY (%(swept)s::uuid[]) AND coalesce(h.status, 'open') = 'open'
)
SELECT m.id, m.status, g.gap, g.first, g.first_obs, m.type, m.replayed, m.idem FROM m
CROSS JOIN LATERAL (
    SELECT min(abs(extract(epoch FROM seen.t_captured - %(at)s::timestamptz))) AS gap,
           min(seen.t_captured) AS first,
           (array_agg(seen.obs ORDER BY seen.t_captured, seen.obs))[1] AS first_obs
    FROM (SELECT o.t_captured, o.id AS obs FROM perception.support s
          JOIN perception.observation o ON o.id = s.observation_id
          WHERE s.target_kind = 'node' AND s.target_id = m.id
          UNION ALL
          SELECT o.t_captured, o.id FROM perception.edge e
          JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = e.from_id
          JOIN perception.observation o ON o.id = s.observation_id
          WHERE e.to_id = m.id AND e.type = 'part_of' AND e.status = 'live' AND upper_inf(e.sys)) seen
) g
"""
# each entity's class and type, and the earliest observation supporting it and its id (the order among
# equals; NULL when nothing supports it)
_FIRST = """
SELECT n.id, n.class, n.type, min(o.t_captured), (array_agg(o.id ORDER BY o.t_captured, o.id))[1], n.idem
FROM perception.node n
LEFT JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = n.id
LEFT JOIN perception.observation o ON o.id = s.observation_id
WHERE n.id = ANY (%(ids)s::uuid[]) GROUP BY n.id
"""
_FAR = datetime.max.replace(tzinfo=UTC)
_ENTITY_ORDER = ("key", "role", "name", "thread", "sender_address", "sender_domain")


def _levels(
    reach: Mapping[str, tuple[int, bool]], thread_matters: int, gap: float | None, status: str
) -> dict[str, str]:
    """A candidate matter's feature levels. `reach`: route -> (how many distinct stated keys or names reach
    it, whether one of them reaches no other matter); `thread_matters`: how many matters the thread
    reaches; `gap`: seconds to its nearest item."""

    def stated(route: str) -> str:
        if route not in reach:
            return "no"
        count, sole = reach[route]
        return "sole" if sole else ("several" if count > 1 else "shared")

    out = {
        "key": stated("key"),
        "name": stated("name"),
        "thread": ("sole" if thread_matters == 1 else "shared") if "thread" in reach else "none",
        "sender": "address"
        if "sender_address" in reach
        else ("domain" if "sender_domain" in reach else "none"),
        "window": "yes" if "window" in reach else "no",
        "expectation": "yes" if "expectation" in reach else "no",
        "status": "open" if status == "open" else "closed",
    }
    out["dt"] = next(
        (level for span, level in _DT if gap is not None and gap <= span.total_seconds()), "more"
    )
    return out


def rank(conn: psycopg.Connection, query: Query, ranking: Ranking, *, exclude: Sequence[UUID] = ()) -> Ranked:
    """The candidates of an observation a model reads, as matters ranked directly by the evidence that
    reaches each (see `_REACH`), and the entities to bind roles to.

    A candidate matter is every matter a route reaches, and (the open sweep) every matter not closed that
    has an item within the widest window of the playbooks that expect the query's sense (`windows`), or that
    awaits an event of the sense, or is overdue and of a kind whose playbook expects the sense (see `_REACH`):
    an old open matter is not a candidate of every later item,
    so the cost follows the store's activity around the query's time, not its size. Its score is the sum of
    `ranking`'s weights over its feature levels (`FEATURES`): whether a stated key or name reaches it, whether
    the query's thread reaches it alone (`sole`) or with others (`shared`), whether the sender's address or
    only its domain is the sender of one of its items, whether its playbook expects the sense within the
    window (`window`), an open expectation, how near its nearest item is in time, and its status. Equal scores
    are ordered by the nearer item, then the earlier first item (its time, then its observation id, a digest
    of the capture), then the type, then the node's identity digest (`node.idem`, V11: its type, keys and
    evidence), and only then the node id: the same captures give the same order (W9, A1's ruling (a)).
    `exclude` (the user's own nodes) never seeds a route and is never a candidate: the user is known to the
    reader as the user.

    Entities: those a route found (a stated key, a stated name, an item of the thread, a sender's item),
    and the role entities of the matters shown, ordered by route (key, role of a shown matter in its
    matter's order, name, thread, sender), then by their first item.

    Only the candidates an extraction call is shown (`Ranked.shown` up to the query's `limit`: the best
    `ranking.matters` matters, then entities) carry card data; every candidate is ranked and keeps its
    features, so the whole ranking stays readable."""
    me = [str(x) for x in exclude]
    timed = sorted(query.windows) if query.at is not None and query.sense is not None else []
    widest = max((query.windows[t] for t in timed), default=None)
    rows = conn.execute(
        _REACH,
        {
            "kn": [k for k, _ in query.keys],
            "kv": [v for _, v in query.keys],
            "names": list(query.names),
            "thread": query.thread,
            "source": query.source,
            "subject": query.subject if query.source is not None else None,
            "addr": list(query.actors),
            "domains": [
                "@" + a.partition("@")[2] for a in query.actors if a.startswith("mailto:") and "@" in a
            ],
            "me": me,
            "at": query.at,
            "sense": query.sense,
            "mt": timed,
            "mw": [query.windows[t] for t in timed],
            "widest": widest,
        },
        # never a prepared statement: after five runs the server may keep a generic plan, which cannot see
        # how narrow the query's time window is and reads the store far beyond it (W8-2 bench: p95 ~500 ms
        # at 10^6 edges, against ~60 ms with a plan made for each call's own values)
        prepare=False,
    ).fetchall()
    reached: dict[UUID, set[str]] = {}
    tokens: dict[UUID, dict[str, set[str]]] = {}  # matter -> route -> the stated keys or names reaching it
    holders: dict[tuple[str, str], set[UUID]] = {}  # (route, token) -> the matters it reaches
    entity_routes: dict[UUID, list[str]] = {}
    swept: set[UUID] = set()
    for kind, node, route, token in rows:
        if kind == "swept":
            swept.add(node)
            continue
        if kind == "entity":
            entity_routes.setdefault(node, []).append(route)
            continue
        reached.setdefault(node, set()).add(route)
        tokens.setdefault(node, {}).setdefault(route, set()).add(token)
        holders.setdefault((route, token), set()).add(node)
    reach = {
        node: {
            route: (len(found), any(len(holders[(route, t)]) == 1 for t in found))
            for route, found in tokens[node].items()
        }
        for node in reached
    }
    infos = conn.execute(
        _MATTERS, {"reached": [str(m) for m in reached], "swept": [str(m) for m in swept], "at": query.at}
    ).fetchall()
    scored = []
    features: dict[UUID, tuple[str, ...]] = {}
    for node, status, seconds, first, first_obs, type_, replayed, idem in infos:
        gap = float(seconds) if seconds is not None else None
        if str(node) in me:
            continue
        levels = _levels(reach.get(node, {}), len(holders.get(("thread", ""), ())), gap, status)
        codes = tuple(f"{n}:{levels[n]}" for n in FEATURES)
        score = round(sum(ranking.of(n, levels[n]) for n in FEATURES), 6)
        features[node] = codes
        shown_routes = tuple(sorted({_ROUTE_OF[c] for c in codes if c in _ROUTE_OF}))
        key = (
            -score,
            gap if gap is not None else float("inf"),
            first or _FAR,
            bytes(first_obs or b"\xff"),
            type_,
            bytes(idem or b"\xff"),  # the node's identity digest (V11: type, keys, evidence), never its id
            str(node),
        )
        scored.append((key, node, shown_routes, score, type_, replayed))
    scored.sort(key=lambda x: x[0])
    # cards only for what an extraction call is shown: the best matters, then entities up to the limit
    cut = min(ranking.matters, query.limit)
    shown = _cards(conn, [(n, r, s) for _, n, r, s, _, _ in scored[:cut]], query.at)
    matters = shown + [
        Found(node=n, type=t, node_class="matter", routes=r, score=s, status=st)
        for _, n, r, s, t, st in scored[cut:]
    ]
    roles: dict[UUID, int] = {}
    for i, m in enumerate(shown):
        for _, entity in m.roles:
            roles.setdefault(UUID(entity), i)
    for node in roles:
        entity_routes.setdefault(node, [])
    for node in [n for n in entity_routes if str(n) in me]:
        del entity_routes[node]
    info = {
        r[0]: (
            r[1],
            r[2],
            (r[3], bytes(r[4]), r[2], bytes(r[5] or b"\xff"))
            if r[3] is not None
            else (_FAR, b"\xff", "", bytes(r[5] or b"\xff")),
        )
        for r in conn.execute(_FIRST, {"ids": [str(n) for n in entity_routes]}).fetchall()
    }

    def order(node: UUID) -> tuple[int, int, tuple[datetime, bytes, str, bytes], str]:
        routes = entity_routes[node] + (["role"] if node in roles else [])
        best = min(_ENTITY_ORDER.index(r) for r in routes if r in _ENTITY_ORDER)
        return best, roles.get(node, 0) if best == 1 else 0, info[node][2], str(node)

    ents: list[tuple[UUID, tuple[str, ...]]] = [
        (n, tuple(sorted({*entity_routes[n], *(["role"] if n in roles else [])})))
        for n in sorted((n for n in entity_routes if n in info and info[n][0] == "entity"), key=order)
    ]
    room = max(0, query.limit - len(shown))
    entities = _cards(conn, [(n, r, 0.0) for n, r in ents[:room]], query.at) + [
        Found(node=n, type=info[n][1], node_class="entity", routes=r, score=0.0) for n, r in ents[room:]
    ]
    return Ranked(tuple(matters), MappingProxyType(features), tuple(entities), query.limit)


__all__ = [
    "FEATURES",
    "RANKING_FILE",
    "ROUTES",
    "Found",
    "Query",
    "Ranked",
    "Ranking",
    "RankingFileError",
    "find",
    "keys_stated",
    "load_ranking",
    "mails_stating",
    "rank",
    "ranking_from",
    "routes",
    "runs_of",
    "titles_stated",
    "windows",
]
