"""Stored model text stays inside its bounds (E1 point 4): `edge.reason`, the free `related_to` label and
`model_output.output` are read by no route, card, `why`, neighbour read or prompt builder. A structural
scan of every read path and a behavioural check: a matter with those fields set shows none of their values."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

import pisa
from pisa.perception.store import graph  # noqa: F401
from pisa.perception.store.blobs import BlobStore
from pisa.perception.tools import read
from pisa.perception.tools import turn as turnmod
from pisa.perception.tools.run import Session
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import TYPES, run, step
from tests.test_perception_expectations import fresh_store, order_mail, order_plan
from tests.test_perception_tools_run import ValidatesAll

ROOT = Path(pisa.__file__).resolve().parent
REASON = "zqxreason the model's own words"
LABEL = "zqxlabel free words"


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    with fresh_store(test_database_url, "_storedtext") as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def source(path: str) -> str:
    return (ROOT / path).read_text()


# the perception read paths: what a route, a card, `why`, a neighbour read and the prompts are built from
READ_PATHS = (
    "perception/tools/read.py",
    "perception/tools/cards.py",
    "perception/tools/prompt.py",
    "perception/tools/mcp.py",
    "perception/store/candidates.py",
    "perception/store/questions.py",
    "perception/store/contradiction.py",
)


def test_no_read_path_selects_an_edge_reason_or_the_cache_output() -> None:
    for path in READ_PATHS:
        text = source(path)
        assert not re.search(r"\b[a-z]\.reason\b", text), path
        assert not re.search(r"SELECT[^;\"]*\breason\b", text, re.IGNORECASE), path
        assert "model_output" not in text, path


def test_the_free_label_is_read_only_where_the_edge_is_a_role() -> None:
    """Every read of an edge's label is of a role (a catalog code): its query says so, or the code that
    shows it checks the type first."""
    allowed = {
        "perception/tools/read.py": 'if type_ == "role" and label is not None',
        "perception/store/candidates.py": "r.type = 'role'",
        "perception/store/questions.py": "CASE WHEN e.type = 'role'",
        "perception/store/contradiction.py": "WHERE e.from_id = %s AND e.type = 'role'",
    }
    for path in READ_PATHS:
        text = source(path)
        reads = re.findall(r"\b[a-z]\.label\b|e\.label|edge\.label", text)
        if not reads or path == "perception/tools/prompt.py":  # the prompt's is the catalog's label kind
            continue
        assert path in allowed and allowed[path] in text, path


def test_nothing_outside_perception_reads_those_columns() -> None:
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith("perception/") or rel in ("services/erase.py", "domain/erase.py"):
            continue
        text = p.read_text()
        assert "model_output" not in text and "perception.edge" not in text, rel


def test_a_card_and_a_why_for_a_matter_with_those_fields_set_show_none_of_them(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    obs = order_mail("<t1@lumen-oak.example>")
    plan: list[dict[str, Any]] = order_plan(obs)
    plan.append(
        step("n6", "graph.create_edge", **{"from": "$n4", "to": "$n1", "type": "related_to", "label": LABEL,
                                           "evidence": [{"segment": "s1"}]})
    )  # fmt: skip
    for p in plan:
        p["arguments"]["reason"] = REASON
    made = run(conn, blobs, obs, plan)
    assert conn.execute("SELECT count(*) FROM perception.edge WHERE reason = %s", (REASON,)).fetchone() != (
        0,
    )
    assert conn.execute("SELECT count(*) FROM perception.edge WHERE label = %s", (LABEL,)).fetchone() != (0,)
    conn.execute(
        "INSERT INTO perception.model_output (input_sha, prompt_version, slot, output) "
        "VALUES (%s, 'v1', 'perception.extract', %s::jsonb)",
        (b"\x01" * 32, json.dumps({"note": REASON})),
    )
    seen: list[Any] = []
    session = Session(conn, turnmod.open_turn(conn, "chat", outside=True), TYPES, keys=ValidatesAll())
    for node in made.values():
        seen.append(read.card(conn, node))
    for kind, table, key in (("edge", "edge", "edge_id"), ("node", "node", "id"), ("facet", "facet", "id")):
        for (target,) in conn.execute(f"SELECT DISTINCT {key} FROM perception.{table}").fetchall():  # type: ignore[arg-type]
            seen.append(read.why(conn, kind, target))
    seen.append(read._neighbors(session, {"node": str(made["n1"]), "depth": 2, "limit": 50}))
    blob = json.dumps(seen, default=str)
    assert "zqx" not in blob and "model's own" not in blob
    assert "related_to" in blob  # the edge is shown, only its free words are not
