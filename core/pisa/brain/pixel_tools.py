"""Model tool for a native, read-only pixel surface."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic_ai import Agent

from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.receipts import foreign_link
from pisa.brain.registry import tool
from pisa.brain.spoken import Round, presented
from pisa.brain.untrusted import current
from pisa.domain import actions as action_rules
from pisa.domain.tool_output import TEXT
from pisa.domain.tools import SHOW_PIXELS

COLUMNS = 76
ROWS = 140

Summary = Annotated[str, StringConstraints(min_length=1, max_length=240, pattern=r"\S")]
SendPixels = Callable[[str, list[dict[str, int]]], Awaitable[bool]]


class PixelRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: Annotated[int, Field(strict=True, ge=0, lt=COLUMNS)]
    y: Annotated[int, Field(strict=True, ge=0, lt=ROWS)]
    length: Annotated[int, Field(strict=True, ge=1, le=COLUMNS)]
    brightness: Annotated[int, Field(strict=True, ge=1, le=3)]


Runs = Annotated[list[PixelRun], Field(max_length=256)]


LINK_IN_SUMMARY = (
    "Not shown: the summary has a link that is not in the user's own words. Describe the drawing without it."
)
QUOTES_OUTSIDE = (
    "Not shown: the summary repeats words from an email or a page. Describe the drawing in your own words."
)


def add_pixel_tool(agent: Agent[Any, Any], send: SendPixels, loop: Round | None, held: ProfileTurn) -> None:
    @tool(agent, "read", own=True, tier="voice", shows=True, reads_nothing=True, tap_ok=True, output=TEXT)
    async def show_pixels(summary: Summary, runs: Runs) -> str:
        """Draw pixel art on the phone's 76-column by 140-row matrix.

        Start at (0, 0) in the top left. Each run lights length consecutive cells to the right from (x, y)
        on one row. Keep x + length at most 76, and use brightness 1 (dim), 2 (medium), or 3 (bright).
        Overlaps use the highest brightness. Use at most 256 runs, or an empty list to clear the matrix.
        Give a nonblank description of the drawing in up to 240 characters as its accessible summary.

        Use the canvas for sketches, symbols, faces, short words, and schematic maps when they help the turn.
        Send a complete frame each time. To turn a symbol into a map, send the symbol first and the map in a
        later call. Each frame replaces the last. Prefer compact drawings with tens of runs and leave room
        at the edges for the phone controls. Describe a schematic as such in its summary.
        """
        if any(run.x + run.length > COLUMNS for run in runs):
            return "A run extends past column 75. Keep x + length at most 76 and try again."
        summary = summary.strip()
        if not summary:
            return "Give a nonblank description of the pixel matrix and try again."
        taint = current()
        if foreign_link(summary, taint.values(), taint.own_links(), [held.words], None) is not None:
            return LINK_IN_SUMMARY
        if action_rules.quotes_outside(summary, taint.texts()):
            return QUOTES_OUTSIDE
        if await send(summary, [run.model_dump() for run in runs]):
            presented(loop, SHOW_PIXELS, "queued")
            return "Pixel matrix sent to the phone."
        return "The pixel matrix could not be shown on this phone."
