"""The wave's one new read tool, `stanotte(query)`, deferred behind
search_tools (never in the first request). It returns Pisa's own night records as data with ids: no page,
delta, quote, window title or contact name (the service leaves every third-party text out), and nothing it
returns is an instruction."""

from collections.abc import Callable

from pydantic_ai import Agent

from pisa.brain.registry import tool
from pisa.brain.untrusted import data_block
from pisa.domain.tool_output import TEXT
from pisa.ports.night import NightRecords

LIMIT = 40  # records a call returns; "Dammi tutto" shows the whole drawer on their phone


def add_night_tools(agent: Agent[None, str], night: NightRecords, lang: Callable[[], str]) -> None:
    @tool(agent, "read", own=True, output=TEXT)
    async def stanotte(query: str = "") -> str:
        """What pisa did last night and what its night holds (stanotte, la notte): its ideas with their
        evidence grade, the dead ones and why, its open questions, the scan, each with its id. Only pisa's own
        records.

        Args:
            query: words to match ("fatture", "idee morte"); empty for everything.
        """
        found = await night.find(query, lang())
        if found is None:
            return "The night's records are off (the morning sheet's gate is shut). Say so in one line."
        records = found["records"][:LIMIT]
        lines = [f"Last night: {found['night']}" if found["night"] else "Last night: no night ran."]
        lines += [f"- [{r['kind']} {r['id']}] {r['text']}" for r in records]
        if len(found["records"]) > LIMIT:
            lines.append(f"(+{len(found['records']) - LIMIT} more: narrow the query)")
        block = data_block("night", "\n".join(lines), what="pisa's own night records, no outside text")
        return block.render()
