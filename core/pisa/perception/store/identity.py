"""The user's own identity in the graph: which node is the user, and which addresses are confirmed theirs.

The user is the `person` node (with its merged cluster) that carries a node-level `owner` support from an
observation of the record type `SELF_TYPE`: the card the user marked as their own in the signed app
(`tools.importer`). Only the owner writes an `owner` support, and only from an `owner_proven` observation
(`graph._check_supports`), so no outside text can make a node the user's.

`user_addresses(conn)` are the live `key` email facets of that cluster that the user's own word supports (an
`owner` support): the confirmed addresses of spec 2.2 rule 3. Ingest reads them for the proof `account_sent`
(`store.ingest`), and the product's mail collector passes them to the mail adapter as `owner_addresses`, so
the author of a mail's spans (`owner` against counterpart) follows the imported identity. Values are the
facets' normalized form (NFKC, case folded, white space collapsed: `tools.run.normalize`, which this module
cannot import, since the tools import the store).

Everything here is read from provenance: erasing the user's card removes its supports, and with them the
identity (spec 3.3). Pure reads; nothing here writes or logs.
"""

import unicodedata
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import psycopg

SELF_TYPE = "pisa.obs.contacts.self"


def user_nodes(conn: psycopg.Connection) -> list[UUID]:
    """Every node of the user's cluster (or clusters, when two own cards are not merged), sorted."""
    rows = conn.execute(
        """
        SELECT n.id FROM perception.node n WHERE n.canonical_id IN (
            SELECT u.canonical_id FROM perception.node u
            JOIN perception.support s ON s.target_kind = 'node' AND s.target_id = u.id AND s.kind = 'owner'
            JOIN perception.observation o ON o.id = s.observation_id
            WHERE u.type = 'person' AND o.type = %s AND o.trust = 'owner_proven')
        ORDER BY n.id
        """,
        (SELF_TYPE,),
    ).fetchall()
    return [r[0] for r in rows]


def user_addresses(conn: psycopg.Connection) -> tuple[str, ...]:
    """The user's confirmed email addresses, normalized, sorted (see the module docstring)."""
    rows = conn.execute(
        """
        SELECT DISTINCT f.value_norm FROM perception.facet f
        WHERE f.node_id = ANY(%s) AND f.name = 'email' AND f.strength = 'key' AND upper_inf(f.sys)
          AND EXISTS (SELECT 1 FROM perception.support s WHERE s.target_kind = 'facet' AND s.target_id = f.id
                      AND s.kind = 'owner')
        ORDER BY 1
        """,
        (user_nodes(conn),),
    ).fetchall()
    return tuple(r[0] for r in rows)


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def sent_by_user(conn: psycopg.Connection, actor: Mapping[str, Any]) -> bool:
    """Whether one of the actor's `mailto` ids is a confirmed address of the user."""
    mine = set(user_addresses(conn))
    return any(
        i.get("scheme") == "mailto" and _normalize(str(i.get("value", ""))) in mine
        for i in actor.get("ids", ())
    )


__all__ = ["SELF_TYPE", "sent_by_user", "user_addresses", "user_nodes"]
