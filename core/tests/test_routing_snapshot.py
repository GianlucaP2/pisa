"""Which tools the model is offered, for a fixed set of turn situations (`tests/routing_situations.py`).

`test_tool_definitions_snapshot` freezes what each tool IS; it cannot see which tools a turn is offered,
because its words are fixed. This one freezes the offering: the first situation (`plain`) is listed whole,
every other one as its difference from it (`loaded`: in front of the model; `search`: found through
`search_tools`; absent: not offered). Regenerate it only for an intended change to what is offered:
`PISA_REGEN_ROUTING_SNAPSHOT=1 uv run pytest tests/test_routing_snapshot.py`.
"""

import json
import os
from pathlib import Path

import pytest

from tests.routing_situations import SITUATIONS, record

SNAPSHOT = Path(__file__).parent / "snapshots" / "routing_offers.json"


def test_each_situation_is_offered_the_tools_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    now = record(monkeypatch)
    if os.environ.get("PISA_REGEN_ROUTING_SNAPSHOT") == "1":
        SNAPSHOT.write_text(json.dumps(now, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    frozen = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert set(now) == set(frozen) == set(SITUATIONS)
    for name in SITUATIONS:
        assert now[name] == frozen[name], name
