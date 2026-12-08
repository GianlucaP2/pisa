"""Google's Workspace MCP servers on protocol 2026-07-28 (stateless Streamable HTTP) and Google's approval
prompt as the owner's server sends it (`resultType: "input_required"`, `inputRequests.approval_choice`, an
enum of ALLOW_ONCE / ALLOW_TOOL_ALWAYS / DENY_ONCE ...). All against `tests/mcp_fake.py`, which refuses any
request whose headers don't match its body (-32020), as Google's server does: no network."""

import base64
import contextlib
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest

from pisa import __version__
from pisa.connectors.google.errors import ConnectorError
from pisa.connectors.google.mcp import (
    APPROVAL_NEEDED,
    ApprovalRequired,
    GooglePrompt,
    PersonAnswer,
)
from pisa.services.google_sync import sync_calendar, sync_gmail
from tests.gateway_env import run
from tests.google_fake import ACCESS_TOKEN
from tests.mcp_fake import CALENDAR_HOST, GMAIL_HOST, READ_TITLE, FakeMcp
from tests.test_google_mcp import T0, client_for, mcp_env

THREAD = {"threadId": "t-1", "messageFormat": "MINIMAL"}


def recording(fake: FakeMcp, seen: list[httpx.Request]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return fake(request)

    return handler


def answers(fake: FakeMcp) -> list[dict[str, Any]]:
    return [a["approval_choice"] for a in fake.answers]


# --- the transport ----------------------------------------------------------------------------------------


def test_no_handshake_no_session_the_tools_listed_once_and_no_header_refused() -> None:
    fake = FakeMcp()

    async def go() -> None:
        client, http = client_for(fake)
        async with http:
            first = await client.call("get_thread", THREAD)
            await client.call("get_thread", {"threadId": "t-3", "messageFormat": "MINIMAL"})
            assert first["messages"][0]["id"] == "m-parcel"

    run(go)
    assert [m for _, m in fake.rpc] == ["tools/list", "tools/call", "tools/call"]  # no initialize
    assert fake.mismatches == []


def test_every_request_carries_the_2026_07_28_headers_and_meta() -> None:
    fake = FakeMcp()
    seen: list[httpx.Request] = []

    async def go() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(recording(fake, seen)))
        from pisa.connectors.google.mcp import GMAIL_ENDPOINT, McpClient

        async def token(force: bool) -> str:
            return ACCESS_TOKEN

        async with http:
            await McpClient(http, token, endpoint=GMAIL_ENDPOINT, service="Gmail").call("get_thread", THREAD)

    run(go)
    assert len(seen) == 2
    for request in seen:
        body = json.loads(request.content)
        assert request.headers["mcp-protocol-version"] == "2026-07-28"
        assert request.headers["mcp-method"] == body["method"]
        assert "mcp-session-id" not in request.headers
        assert request.headers["accept"] == "application/json, text/event-stream"
        assert body["params"]["_meta"] == {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "pisa", "version": __version__},
            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
        }
    assert seen[1].headers["mcp-name"] == "get_thread"


def test_a_header_unsafe_value_goes_base64_in_the_sentinel() -> None:
    from pisa.connectors.google.mcp import header_value

    assert header_value("get_thread") == "get_thread"
    assert header_value("owner@example.org") == "owner@example.org"
    for raw in ("Festività", " padded", "two\nlines", "=?base64?trick?="):
        sent = header_value(raw)
        assert sent == "=?base64?" + base64.b64encode(raw.encode()).decode() + "?="


def test_an_argument_with_x_mcp_header_goes_as_its_mcp_param_on_a_calendar_read(
    db, secrets_key, clock
) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.header_args = {"list_events": {"calendarId": "Calendar-Id", "pageSize": "Page-Size"}}
    fake.calendars.append({"id": "agenda-città@example.org", "summary": "Città", "selected": True,
                           "accessRole": "reader"})  # fmt: skip
    fake.events["agenda-città@example.org"] = []
    seen: list[httpx.Request] = []

    async def go() -> Any:
        async with mcp_env(db, secrets_key, FakeMcpRecorder(fake, seen), clock) as (google, pool):  # type: ignore[arg-type]
            return await sync_calendar(pool, google, timezone="Europe/Rome", now=T0)

    assert run(go).error is None
    assert fake.mismatches == []
    from pisa.connectors.google.mcp import header_value

    listed = [r for r in seen if r.headers.get("mcp-name") == "list_events"]
    assert {r.headers["mcp-param-calendar-id"] for r in listed} >= {
        "owner@example.org",
        header_value("agenda-città@example.org"),
    }
    assert all(r.headers["mcp-param-page-size"] == "250" for r in listed)
    others = [r for r in seen if r.headers.get("mcp-name") == "list_calendars"]
    assert others and all("mcp-param-calendar-id" not in r.headers for r in others)


class FakeMcpRecorder:
    """The fake, with every request it answered kept."""

    def __init__(self, fake: FakeMcp, seen: list[httpx.Request]) -> None:
        self.fake, self.seen = fake, seen

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in (GMAIL_HOST, CALENDAR_HOST):
            self.seen.append(request)
        return self.fake(request)


def test_a_header_the_server_refuses_is_a_failed_call_never_a_reconnect() -> None:
    fake = FakeMcp()

    def stripped(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("method") == "tools/call":
            request.headers.pop("mcp-name")
        return fake(request)

    async def go() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(stripped))
        from pisa.connectors.google.mcp import GMAIL_ENDPOINT, McpClient

        async def token(force: bool) -> str:
            return ACCESS_TOKEN

        async with http:
            await McpClient(http, token, endpoint=GMAIL_ENDPOINT, service="Gmail").call("get_thread", THREAD)

    with pytest.raises(ConnectorError) as raised:
        run(go)
    assert fake.mismatches == ["Mcp-Name"]
    assert not raised.value.auth and raised.value.status == 400
    assert raised.value.message == "The Gmail call failed (code -32020)."


def test_the_fake_refuses_a_call_needing_approval_without_the_elicitation_capability() -> None:
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_thread", "arguments": THREAD, "_meta": meta}}  # fmt: skip
    request = httpx.Request(
        "POST", f"https://{GMAIL_HOST}/mcp/v1", json=body,
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}", "MCP-Protocol-Version": "2026-07-28",
                 "Mcp-Method": "tools/call", "Mcp-Name": "get_thread",
                 "Accept": "application/json, text/event-stream"},
    )  # fmt: skip
    assert fake(request).json()["error"]["code"] == -32021


# --- Google's approval prompt ------------------------------------------------------------------------------


def _held(fake: FakeMcp, tool: str = "get_thread", arguments: dict[str, Any] | None = None) -> GooglePrompt:
    async def go() -> GooglePrompt:
        client, http = client_for(fake)
        async with http:
            with pytest.raises(ApprovalRequired) as raised:
                await client.call(tool, arguments or THREAD)
            assert raised.value.prompt is not None
            return raised.value.prompt

    return run(go)


def test_input_required_is_held_with_google_s_own_title_message_and_enum() -> None:
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    prompt = _held(fake)
    assert prompt.title == READ_TITLE and prompt.message == "Pisa wants to **search** your Gmail."
    assert [v for v, _ in prompt.choices] == ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]
    assert prompt.key == "approval_choice" and prompt.request_state == "state-1"
    assert not fake.answers  # pisa never answered it


@pytest.mark.parametrize(
    ("tool", "enum", "offered"),
    [
        ("search_threads", ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"], ["once", "saved", "no"]),
        ("get_thread", ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"], ["once", "saved", "no"]),
        ("get_thread", ["ALLOW_TOOL_ALWAYS", "DENY_ONCE"], ["saved", "no"]),  # no ALLOW_ONCE: no once
        ("get_thread", ["ALLOW_ONCE", "ALLOW_RESOURCE_ALWAYS", "DENY_ONCE"], ["once", "no"]),
        ("get_thread", ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS"], ["once", "saved"]),
        ("list_events", ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"], ["once", "no"]),  # not saved
        ("send_message", ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"], ["once", "no"]),  # never saved
        ("create_draft", ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "ALLOW_OWNER_ALWAYS"], ["once"]),
    ],
)
def test_the_app_is_offered_only_the_choices_google_sent(
    tool: str, enum: list[str], offered: list[str]
) -> None:
    choices = tuple((v, v) for v in enum)
    prompt = GooglePrompt(tool, {}, "approval_choice", "s", "Allow?", "", choices)
    assert [c for c in ("once", "saved", "no") if prompt.choice(c) is not None] == offered  # type: ignore[arg-type]


def test_a_choice_maps_to_google_s_exact_enum_value() -> None:
    choices = tuple((v, v) for v in ("ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"))
    prompt = GooglePrompt("search_threads", {}, "approval_choice", "s", "Allow?", "", choices)
    assert (prompt.choice("once"), prompt.choice("saved"), prompt.choice("no")) == (
        "ALLOW_ONCE",
        "ALLOW_TOOL_ALWAYS",
        "DENY_ONCE",
    )


@pytest.mark.parametrize(
    ("choice", "sent"),
    [("ALLOW_ONCE", "ALLOW_ONCE"), ("ALLOW_TOOL_ALWAYS", "ALLOW_TOOL_ALWAYS")],
)
def test_the_person_s_answer_is_the_same_call_with_request_state_and_input_responses(
    choice: str, sent: str
) -> None:
    fake = FakeMcp()
    fake.reads_ask = {"get_thread"}
    prompt = _held(fake)

    async def go() -> dict[str, Any]:
        client, http = client_for(fake)
        async with http:
            return await client.relay(PersonAnswer(prompt, choice))

    assert run(go)["messages"][0]["id"] == "m-parcel"
    assert answers(fake) == [{"action": "accept", "content": {"approval_choice": sent}}]
    assert fake.mismatches == []


class _SpyBudget:
    def __init__(self) -> None:
        self.charged: list[tuple[str, bool]] = []

    async def charge(self, tool: str, *, write: bool = False) -> None:
        self.charged.append((tool, write))


def test_a_relayed_answer_is_charged_by_its_own_prompt_s_tool() -> None:
    fake = FakeMcp()
    send = GooglePrompt("send_message", {"draftId": "d"}, "approval_choice", "s", "?", "",
                        (("ALLOW_ONCE", ""), ("DENY_ONCE", "")))  # fmt: skip
    read = GooglePrompt("get_thread", THREAD, "approval_choice", "s", "?", "",
                        (("ALLOW_ONCE", ""), ("DENY_ONCE", "")))  # fmt: skip
    budget = _SpyBudget()

    async def go(prompt: GooglePrompt) -> None:
        client, http = client_for(fake, budget=budget)
        async with http:
            with contextlib.suppress(Exception):  # the fake need not answer: only the charge matters
                await client.relay(PersonAnswer(prompt, "ALLOW_ONCE"))

    run(lambda: go(send))
    run(lambda: go(read))
    assert budget.charged == [("send_message", True), ("get_thread", False)]


def test_a_saved_approval_is_never_relayed_for_a_send_nor_a_value_google_did_not_offer() -> None:
    fake = FakeMcp()
    send = GooglePrompt("send_message", {"draftId": "d"}, "approval_choice", "s", "?", "",
                        (("ALLOW_ONCE", ""), ("ALLOW_TOOL_ALWAYS", ""), ("DENY_ONCE", "")))  # fmt: skip
    resource = GooglePrompt("get_thread", THREAD, "approval_choice", "s", "?", "",
                            (("ALLOW_ONCE", ""), ("ALLOW_RESOURCE_ALWAYS", "")))  # fmt: skip

    async def go(answer: PersonAnswer) -> None:
        client, http = client_for(fake)
        async with http:
            await client.relay(answer)

    for answer in (PersonAnswer(send, "ALLOW_TOOL_ALWAYS"), PersonAnswer(resource, "ALLOW_RESOURCE_ALWAYS"),
                   PersonAnswer(resource, "allow_once")):  # fmt: skip
        with pytest.raises(ConnectorError):
            run(lambda answer=answer: go(answer))
    assert not fake.answers


def test_the_users_answers_in_the_app_reach_google_as_its_enum(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    fake = FakeMcp()
    fake.reads_ask = {"search_threads"}

    async def go() -> list[dict[str, Any]]:
        out = []
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            for step, choice in enumerate(("no", "once")):
                result = await sync_gmail(pool, google, now=T0 + timedelta(minutes=10 * step))
                assert result.error == APPROVAL_NEEDED
                (waiting,) = await google.prompts.pending()
                assert waiting["title"] == READ_TITLE and waiting["choices"] == ["once", "saved", "no"]
                out.append(await google.prompts.answer(waiting["id"], choice))  # type: ignore[arg-type]
        return out

    said = run(go)
    assert [s["status"] for s in said] == ["declined", "allowed"]
    assert answers(fake) == [
        {"action": "accept", "content": {"approval_choice": "DENY_ONCE"}},
        {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}},
    ]


def test_no_is_always_offered_and_a_form_without_deny_once_gets_a_decline(db, secrets_key, clock) -> None:  # type: ignore[no-untyped-def]
    """Saying no is always the person's: when Google's form lists no DENY_ONCE, their "no" is a decline."""
    fake = FakeMcp()
    fake.reads_ask = {"search_threads"}
    fake.approval_enum = ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS"]

    async def go() -> dict[str, Any]:
        async with mcp_env(db, secrets_key, fake, clock) as (google, pool):
            result = await sync_gmail(pool, google, now=T0)
            assert result.error == APPROVAL_NEEDED
            (waiting,) = await google.prompts.pending()
            assert waiting["choices"] == ["once", "saved", "no"]
            return await google.prompts.answer(waiting["id"], "no")

    assert run(go)["status"] == "declined"
    assert answers(fake) == [{"action": "decline"}]


# --- a reply is the answer only when it carries the request's id ----------------------------------------
def _sse(*events: dict[str, Any]) -> httpx.Response:
    text = "".join(f"event: message\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)


def test_a_reply_with_another_id_is_not_taken_as_the_answer() -> None:
    from pisa.connectors.google.mcp import _reply

    mine = {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}
    other = {"jsonrpc": "2.0", "id": 8, "result": {"ok": False}}
    assert _reply(_sse(other), 7) is None  # an event stream of another id only
    assert _reply(_sse(other, mine), 7) == mine  # the matching id, wherever it is
    assert _reply(_sse(mine, other), 7) == mine
    assert _reply(httpx.Response(200, json=other), 7) is None  # a JSON body of another id
    assert _reply(httpx.Response(200, json=mine), 7) == mine
    assert _reply(httpx.Response(200, json=[other, mine]), 7) == mine
    asked = {"jsonrpc": "2.0", "id": 99, "method": "elicitation/create", "params": {}}
    assert _reply(_sse(asked), 7) == asked  # a request asked inside the stream is still told
    assert _reply(_sse(asked, other), 7) == asked
    assert _reply(_sse(asked, mine), 7) == mine
