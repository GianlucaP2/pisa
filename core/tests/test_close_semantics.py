"""Audit §45, false closes: the user's own "I already answered" is `owner_replied` (an answer, never a close),
and a counterparty's receipt is `acknowledged`, which closes no refund.

The kind is the model's choice, steered by the chat tool's description; code holds the rest: the user's
`owner_replied` moves a request to `answered`, and `acknowledged` on a refund never reaches a terminal state.
Scripted data only, no model call.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.storyline_tools import add_storyline_tools
from pisa.domain import chat_turn, gate
from pisa.domain.playbooks import CATALOG, Ev, replay

NOW = datetime(2026, 11, 14, 18, 0, tzinfo=UTC)
SEEN = gate.Seen(True, NOW, "Europe/Rome")
ANSWERED_BY_PHONE = [
    ("en", "I already answered by phone"),
    ("it", "ho già risposto al telefono"),
    ("de", "Hab ich schon telefonisch beantwortet"),
]


def _kind_description() -> str:
    seen: list[AgentInfo] = []

    def capture(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(info)
        return ModelResponse(parts=[TextPart(content="ok")])

    agent: Agent[None, str] = Agent(FunctionModel(capture))
    add_storyline_tools(agent, MagicMock(), ProfileTurn(words="x", lang="en"))
    asyncio.run(agent.run("x"))
    (tool,) = [t for t in seen[0].function_tools if t.name == "storyline_progress"]
    return str(tool.parameters_json_schema["properties"]["kind"]["description"])


def test_the_chat_tool_says_an_answer_given_elsewhere_is_owner_replied() -> None:
    text = " ".join(_kind_description().split())
    assert "already answered" in text and "owner_replied" in text
    assert "acknowledged is done or settled" not in text  # it steered "I already answered" to a close


def _chat(words: str, kind: str, status: str) -> gate.Understood:
    event = chat_turn.ChatEvent("o1", kind, words, status)
    chunk = chat_turn.Words(words)
    got = chat_turn.extraction(event, chunk, playbook="matter", slot="o1", lang="en")
    return gate.check(SEEN, [chunk], {"o1": gate.Slot("story-1", "matter")}, got)


def _request() -> Ev:
    return Ev("req", "request_to_owner", NOW, actor="other", debtor="owner", hard=True)


@pytest.mark.parametrize(("lang", "words"), ANSWERED_BY_PHONE)
def test_i_already_answered_moves_a_request_to_answered_never_to_resolved(lang: str, words: str) -> None:
    found = _chat(words, "owner_replied", "done")
    assert found.dropped == [] and [e.kind for e in found.events] == ["owner_replied"], lang
    chat = Ev(
        "chat", "owner_replied", NOW + timedelta(hours=2), actor="owner", debtor="none", hard=True,
        source_trust="owner",
    )  # fmt: skip
    got = replay("matter", [_request(), chat])
    assert got.state == "answered" and CATALOG.playbooks["matter"].terminal.get(got.state or "") is None


def test_a_shop_s_receipt_never_closes_a_refund() -> None:
    """The receipt ("Grazie, abbiamo ricevuto la foto") is `acknowledged`, in any language (code reads no
    words). Its rule moves a refund to `acknowledged`, a state that is not terminal."""
    kinds = ("refund_requested", "request_to_owner", "owner_replied", "acknowledged")
    actors: dict[str, Any] = {"refund_requested": "owner", "owner_replied": "owner"}
    events = [
        Ev(f"e{i}", k, NOW + timedelta(hours=i), actor=actors.get(k, "other"), debtor="none", hard=True)
        for i, k in enumerate(kinds)
    ]
    got = replay("refund_support", events)
    terminal = CATALOG.playbooks["refund_support"].terminal
    assert got.state in {"acknowledged", "info_requested"} and got.state not in terminal
