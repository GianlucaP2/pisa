"""The `@tool(...)` decorator is the one declaration of a tool; `pisa.domain.tool_table` is generated from it
(`python -m pisa_tools.gen_tool_table`) and nothing is hand-copied (task 1.15)."""

from collections import Counter

from pisa.domain import claims, offers, tool_output, tool_table, tools
from pisa_tools import gen_tool_table


def test_the_committed_table_is_what_the_decorators_generate() -> None:
    """The drift check: a decorator changed without running the generator fails here (and in CI)."""
    declared = gen_tool_table.declared()
    assert tuple(declared) == tool_table.ROWS
    assert gen_tool_table.TABLE.read_text() == gen_tool_table.render(declared)
    assert gen_tool_table.main(["--check"]) == 0


def test_the_registry_is_the_table() -> None:
    """The counts are the table's own: a new tool moves none of them by hand."""
    rows = tool_table.ROWS
    assert len(tools.TOOLS) == len(tools.REGISTRY) == len({t.name for t in rows}) == len(rows)
    # `run_plan` is the one tool that spends (it starts the reader's model calls)
    assert {t.effect for t in rows} == {"read", "own_write", "proposal", "outward", "spend"}
    assert tools.named(lambda t: t.effect == "spend") == {"run_plan"}
    assert Counter(t.tier for t in rows) == Counter(t.tier for t in tools.TOOLS)
    assert {t.tier for t in rows} == {"deferred", "voice", "always"}
    assert tools.named(lambda t: t.system) == {"search_tools"}


def test_the_claim_lists_come_from_the_decorators() -> None:
    sizes = [len(x) for x in (claims._MOVES, claims._ADDS, claims._REMOVES, claims._NOTED)]  # pyright: ignore[reportPrivateUsage]
    rows = tool_table.ROWS
    assert sizes == [sum(c in t.changes for t in rows) for c in ("move", "add", "remove", "note")]
    assert len(claims.STATE_READS) == sum("read" in t.lists for t in rows)
    assert len(claims.LIST_WRITES) == sum("write" in t.lists for t in rows)
    assert claims._CLOSE_TOOLS == {"complete_task", "mark_done", "tasks_bulk"}  # pyright: ignore[reportPrivateUsage]
    assert tools.named(lambda t: "send" in t.changes) == {"send_draft", "compose_message"}
    assert {"storyline_progress"} <= claims._MOVES & claims._NOTED  # pyright: ignore[reportPrivateUsage]


def test_the_phone_acts_come_from_the_decorators() -> None:
    assert tools.PHONE_ACT_EXTENSION == {
        "compose_message": "pisa.compose", "prepare_message": "pisa.compose",
        "call_place": "pisa.call", "prepare_call": "pisa.call",
        "start_navigation": "pisa.directions", "prepare_ride": "pisa.directions",
        "prepare_table": "pisa.surface", "prepare_cart": "pisa.surface", "prepare_shopping": "pisa.surface",
    }  # fmt: skip


def test_every_tool_says_who_may_call_it_and_what_it_returns() -> None:
    for row in tools.TOOLS:
        assert row.origins and set(row.origins) <= {"chat", "code"}, row.name
        assert row.output in (tool_output.TEXT, tool_output.RESULT), row.name
        assert row.when is None or offers.parse(row.when), row.name  # a declared offer condition, or none
        assert not row.examples, row.name  # nothing shows them yet
    # a presentation tool, the send's own rail and the outward acts are the chat's alone; a plain read is not
    assert tools.entry("send_draft").origins == ("chat",)  # pyright: ignore[reportOptionalMemberAccess]
    assert tools.entry("ask_choice").origins == ("chat",)  # pyright: ignore[reportOptionalMemberAccess]
    assert tools.entry("get_tasks").origins == ("chat", "code")  # pyright: ignore[reportOptionalMemberAccess]
    # writes carry Pisa's result line, reads are words
    assert all(
        (t.output is tool_output.RESULT) == (t.effect != "read")
        for t in tools.TOOLS
        if t.effect != "proposal"
    )
