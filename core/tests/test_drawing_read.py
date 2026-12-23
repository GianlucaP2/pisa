"""`GET /v1/drawings/{id}` (contract 2.16): a drawing pisa showed, read again by its id as the MCP Apps view.
Owner-wide: any of his paired devices reads it. A pruned drawing is kept nowhere else: `not_found`, also when
a space's `drawing_id` still points at it. Synthetic data only."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from pisa.api.drawings import DrawingView
from pisa.domain import drawing as rules
from pisa.services import retention
from pisa.services.spaces import SpaceService
from tests.conftest import dsn, pair
from tests.spaces_support import run

PAGE = '<svg></svg><script src="pisa-bundle://lib/d3.min.js"></script><script>window.x=1</script>'


def keep(db: psycopg.Connection, device_id: str, at: datetime) -> str:
    conversation, drawing = uuid.uuid4(), uuid.uuid4()
    db.execute("INSERT INTO conversations (id, device_id) VALUES (%s, %s)", (conversation, device_id))
    db.execute(
        "INSERT INTO drawings (id, conversation_id, created_at, title, summary, kind, html, data, revision) "
        "VALUES (%s, %s, %s, 'Il giro', 'Tre tappe in fila.', 'flow', %s, %s, 2)",
        (drawing, conversation, at, PAGE, Jsonb({"steps": [1, 2, 3]})),  # unsealed, as stored
    )
    return str(drawing)


def get(client: Any, token: str, drawing_id: str) -> Any:
    return client.get(f"/v1/drawings/{drawing_id}", headers={"Authorization": f"Bearer {token}"})


def prune(db: psycopg.Connection) -> None:
    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            await retention.prune_messages(conn, datetime(2027, 6, 1, tzinfo=UTC), "90d", "Europe/Rome")

    asyncio.run(go())


def test_a_second_paired_device_reads_the_first_s_drawing(client: Any, db: psycopg.Connection) -> None:
    first, _ = pair(db)
    _, other = pair(db, "iPad")
    drawing_id = keep(db, first, datetime(2026, 12, 1, tzinfo=UTC))
    got = get(client, other, drawing_id)
    assert got.status_code == 200, got.text
    view = got.json()
    DrawingView.model_validate(view)
    assert view["resourceUri"] == f"ui://pisa/drawing/{drawing_id}"
    assert view["mimeType"] == "text/html;profile=mcp-app"
    assert view["html"] == rules.seal(PAGE) and view["toolInput"] == {"steps": [1, 2, 3]}
    assert view["csp"] == {} and view["permissions"] == {}
    assert view["pisa"] == {
        "title": "Il giro", "summary": "Tre tappe in fila.", "fallbackText": "Tre tappe in fila.",
        "bundle": ["d3@7.9.0"], "kind": "flow", "basis": "data", "focus": "take",
    }  # fmt: skip


def test_an_unpaired_caller_is_refused(client: Any, db: psycopg.Connection) -> None:
    first, _ = pair(db)
    drawing_id = keep(db, first, datetime(2026, 12, 1, tzinfo=UTC))
    assert client.get(f"/v1/drawings/{drawing_id}").status_code == 401
    assert get(client, "not-a-session", drawing_id).status_code == 401


def test_a_pruned_drawing_is_not_found_also_from_the_space_that_points_at_it(
    client: Any, db: psycopg.Connection
) -> None:
    device, token = pair(db)
    drawing_id = keep(db, device, datetime(2026, 1, 1, tzinfo=UTC))

    async def body(s: SpaceService) -> str:
        sid = (await s.create("Il giro", "it-IT"))["space_id"]
        block = {"type": "drawing", "drawing_id": drawing_id}
        await s.change(sid, 0, [{"op": "add", "block": block}], actor="owner")
        return str(sid)

    sid = run(db, body)
    assert get(client, token, drawing_id).status_code == 200
    prune(db)
    got = get(client, token, drawing_id)
    assert got.status_code == 404 and got.json()["error"]["code"] == "not_found", got.text
    space = client.get(f"/v1/spaces/{sid}", headers={"Authorization": f"Bearer {token}"}).json()
    pointed = space["blocks"][0]["drawing_id"]
    assert pointed == drawing_id and get(client, token, pointed).json()["error"]["code"] == "not_found"


def test_an_unknown_or_malformed_id_is_not_found(client: Any, db: psycopg.Connection) -> None:
    _, token = pair(db)
    for drawing_id in (str(uuid.uuid4()), "not-an-id"):
        got = get(client, token, drawing_id)
        assert got.status_code == 404 and got.json()["error"]["code"] == "not_found", got.text
