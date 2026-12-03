"""The executor of an extraction plan (`pisa.perception.tools.executor`): one ingest, the plan, the regrade,
in one transaction; a refused step drops only itself and what names it."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql

from pisa.catalog import load
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import Verdict
from pisa.perception.store.migrate import migrate
from pisa.perception.tools.executor import execute
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET, fresh

TYPES = load().graph


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_exec"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


def step(ref: str, tool: str, **arguments: Any) -> dict[str, Any]:
    return {"ref": ref, "tool": tool, "arguments": {**arguments, "reason": "test"}}


def count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM perception.{}").format(sql.Identifier(table))).fetchone()
    return int(row[0]) if row else 0


def test_a_refused_step_drops_itself_and_what_names_it_and_the_rest_runs(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    plan = [
        step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s3"}]),
        step(
            "n2",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s4"}],
            attrs={"relation": "opens"},
        ),  # a quote for a new event: refused (V4)
        step(
            "n3",
            "graph.create_edge",
            **{"from": "$n2", "to": "$n1", "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),  # names the refused step
        step(
            "n4",
            "graph.create_node",
            type="event.order_placed",
            evidence=[{"segment": "s3"}],
            attrs={"relation": "opens"},
        ),
        step(
            "n5",
            "graph.create_edge",
            **{"from": "$n4", "to": "$n1", "type": "part_of", "evidence": [{"segment": "s3"}]},
        ),
    ]
    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    ex = execute(
        conn,
        fresh("a_order_mail"),
        plan,
        types=TYPES,
        gate=lambda _o: Verdict(True, (), {}, ()),
        blobs=blobs,
        owner_zone="Europe/Rome",
    )
    assert [(s.ref, s.result.code) for s in ex.steps] == [
        ("n1", None),
        ("n2", "evidence_not_allowed"),
        ("n3", "invalid_params"),
        ("n4", None),
        ("n5", None),
    ]
    assert ex.steps[2].result.structured["detail"] == "refused_ref"
    assert ex.refusals == [
        ("n2", "evidence_not_allowed"),
        ("n2", "evidence_not_allowed"),
        ("n3", "invalid_params"),
    ]
    assert sorted(ex.made or {}) == ["n1", "n4", "n5"]
    assert count(conn, "turn") == 0 and count(conn, "turn_segment") == 0 and count(conn, "turn_ref") == 0
    assert count(conn, "node") == 2 and count(conn, "edge") == 1


def test_a_refused_observation_runs_no_plan_and_an_exception_rolls_everything_back(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    blobs = BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)
    plan = [step("n1", "graph.create_node", type="matter.purchase", evidence=[{"segment": "s3"}])]
    refused = execute(
        conn,
        fresh("a_order_mail"),
        plan,
        types=TYPES,
        gate=lambda _o: Verdict(False, ("x",), {}),
        blobs=blobs,
        owner_zone="Europe/Rome",
    )
    assert refused.ingest.status == "refused" and refused.steps == ()
    assert count(conn, "observation") == 0 and count(conn, "node") == 0

    def broken(_obs: Any) -> Verdict:
        return Verdict(True, (), {}, ())

    with pytest.raises(KeyError):
        execute(
            conn,
            fresh("a_order_mail"),
            plan,
            types=TYPES,
            gate=broken,
            blobs=blobs,
            owner_zone="Nowhere/Zone",
        )
    assert count(conn, "observation") == 0 and count(conn, "node") == 0 and count(conn, "turn") == 0
