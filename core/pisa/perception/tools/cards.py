"""The candidates an extraction call is shown (spec 4.4 "Candidates first", 3.7 Q3), for an observation a
model reads (a mail, a chat turn, a voice note): code searches the store before the call, so a later item
finds the matter the user opened in their own words, and the model chooses among what it was shown.

`query_for_text(conn, observation, types)` is the store's candidate search for it (`store.candidates.Query`):

- `keys`: the live `key` and `soft` facets whose stored normalized value stands whole in the text of one of
  the observation's segments (its own text, a field's value, or a reading's text, as the resolver gives it).
  A spoken or photographed number may find a candidate: finding is no confirmation, and a reading never
  becomes a key (V7, V9);
- `thread`, `source`, `subject`: the observation's thread and its own capture (a revision's earlier one);
- `at` and `sense`: its capture time and sense, with the windows of the playbooks that expect the sense (the
  time-and-party route);
- `roles_back`: a key found on an entity leads back to the matter whose live role binds it;
- `names`: the live `name` facets whose stored normalized value stands whole in a segment's text, as keys
  are found (a stored name, never a list of words);
- `actors`: who sent it (the actor's ids), unless the actor is the user.

`find_cards(conn, observation, types)` ranks the candidates (`store.candidates.rank`: the matters by the
evidence that reaches each, then the entities to bind roles to; the user's own nodes never) and turns the
first `LIMIT` into cards (`prompt.Card`: typed fields only), the best `ranking.matters` matters first.
Nothing here reads words: values are compared as `run.normalize` makes them, and a value stands whole when
no letter or digit touches it (`run.contains_whole`). Nothing is written and nothing logged.
"""

import functools
from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any

import psycopg

from pisa.catalog.graph import GraphTypes
from pisa.perception.store import candidates as candmod
from pisa.perception.store import identity
from pisa.perception.store.resolve import BlobLoader, ImageSize, Refusal, resolve
from pisa.perception.tools.prompt import Card
from pisa.perception.tools.run import contains_whole, normalize

LIMIT = 20  # the cards an extraction call is shown (graph.search's own maximum)
_SEPARATOR = "\n"  # between two segments' texts in the one search string: a value never spans it

# the live key and soft facets whose normalized value occurs in the search string (then checked whole)
_STATED = """
SELECT DISTINCT name, value_norm FROM perception.facet
WHERE upper_inf(sys) AND strength IN ('key', 'soft') AND value_norm <> '' AND strpos(%s, value_norm) > 0
ORDER BY name, value_norm
"""
# the same for the live name facets
_NAMED = """
SELECT DISTINCT value_norm FROM perception.facet
WHERE upper_inf(sys) AND strength = 'name' AND value_norm <> '' AND strpos(%s, value_norm) > 0
ORDER BY value_norm
"""


def texts_of(
    observation: Mapping[str, Any],
    *,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
) -> list[str]:
    """The normalized text of every segment of the observation that has one, in segment order."""
    out = []
    for seg in observation["data"]["segments"]:
        found = resolve(observation, {"segment": seg["id"]}, load_blob=load_blob, image_size=image_size)
        if isinstance(found, Refusal):
            continue
        text = found.text if found.text is not None else found.value
        if isinstance(text, str) and text.strip():
            out.append(normalize(text))
    return out


def stated_keys(conn: psycopg.Connection, texts: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """(facet name, normalized value) of the live key and soft facets one of `texts` states whole."""
    if not texts:
        return ()
    rows = conn.execute(_STATED, (_SEPARATOR.join(texts),)).fetchall()
    return tuple((name, value) for name, value in rows if any(contains_whole(t, value) for t in texts))


def stated_names(conn: psycopg.Connection, texts: Sequence[str]) -> tuple[str, ...]:
    """Normalized values of the live name facets one of `texts` states whole."""
    if not texts:
        return ()
    rows = conn.execute(_NAMED, (_SEPARATOR.join(texts),)).fetchall()
    return tuple(value for (value,) in rows if any(contains_whole(t, value) for t in texts))


def actor_ids(conn: psycopg.Connection, observation: Mapping[str, Any]) -> tuple[str, ...]:
    """The "scheme:value" (normalized) of the capture's actor ids, unless the actor is the user (the user's
    own captures, or an id that is one of the user's confirmed addresses): who sent it, as a route to the
    matters whose items the same sender sent."""
    actor = observation["data"]["actor"]
    if actor.get("role") == "owner":
        return ()
    mine = {f"mailto:{a}" for a in identity.user_addresses(conn)}
    ids = {normalize(f"{i['scheme']}:{i['value']}") for i in actor.get("ids", ())}
    return tuple(sorted(ids - mine))


def query_for_text(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    types: GraphTypes,
    *,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
) -> candmod.Query:
    """The store's candidate search for an observation a model reads (see the module docstring)."""
    data = observation["data"]
    sense = data["sense"]
    texts = texts_of(observation, load_blob=load_blob, image_size=image_size)
    return candmod.Query(
        keys=stated_keys(conn, texts),
        names=stated_names(conn, texts),
        actors=actor_ids(conn, observation),
        thread=data["ref"].get("thread"),
        source=observation["source"],
        subject=observation["subject"],
        at=datetime.fromisoformat(data["times"]["captured"]),
        sense=sense,
        windows=MappingProxyType(candmod.windows(types, sense)),
        roles_back=True,
    )


def card_of(found: candmod.Found) -> Card:
    return Card(node=str(found.node), type=found.type, facets=found.facets, roles=found.roles)


def find_cards(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    types: GraphTypes,
    *,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
    ranking: candmod.Ranking | None = None,
    limit: int = LIMIT,
) -> tuple[list[Card], list[candmod.Found]]:
    """The cards the extraction call for `observation` is shown, and what the search found for them, in the
    order shown: the best matters first (`store.candidates.rank`, with `ranking`, by default the catalog's),
    then the entities to bind roles to, `limit` in all. The user's own nodes are never shown."""
    ranked = rank_for_text(
        conn, observation, types, load_blob=load_blob, image_size=image_size, ranking=ranking
    )
    found = ranked.shown(ranking or _default_ranking(), limit)
    return [card_of(f) for f in found], found


def rank_for_text(
    conn: psycopg.Connection,
    observation: Mapping[str, Any],
    types: GraphTypes,
    *,
    load_blob: BlobLoader | None = None,
    image_size: ImageSize | None = None,
    ranking: candmod.Ranking | None = None,
) -> candmod.Ranked:
    """The whole ranking for `observation` (every candidate matter, then the entities), before the cut."""
    query = query_for_text(conn, observation, types, load_blob=load_blob, image_size=image_size)
    return candmod.rank(conn, query, ranking or _default_ranking(), exclude=identity.user_nodes(conn))


@functools.cache
def _default_ranking() -> candmod.Ranking:
    return candmod.load_ranking()


__all__ = [
    "LIMIT",
    "actor_ids",
    "card_of",
    "find_cards",
    "query_for_text",
    "rank_for_text",
    "stated_keys",
    "stated_names",
    "texts_of",
]
