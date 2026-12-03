"""Model tool for the phone's native, read-only glyph surface (core:4's GlyphMatrix).

What the rails keep, here and around it: nothing is drawn in a turn that read outside text
(`receipts.TaintedTurn`); the summary and every word on the canvas are checked like any model-written words a
stranger could be shown (a link that is not the user's own, words quoted from outside text); the program is
cut from the saved turn (`history.kept`) and never logged; the frame stays on the phone."""

import json
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic_ai import Agent, ModelRetry

from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.receipts import foreign_link
from pisa.brain.registry import tool
from pisa.brain.spoken import Round, presented
from pisa.brain.untrusted import current
from pisa.domain import actions as action_rules
from pisa.domain.drawing import graphemes
from pisa.domain.tool_output import TEXT
from pisa.domain.tools import SHOW_GLYPH_MATRIX

COLUMNS = 120
ROWS = 216
SLOTS = COLUMNS * ROWS
MAX_PROGRAM_BYTES = 256 * 1024
MAX_PLAYBACK_MS = 30_000


def _single_line(text: str) -> str:
    if any(
        ord(char) < 32 or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF or char in "\u2028\u2029"
        for char in text
    ):
        raise ValueError("use printable characters on one line")
    return text


def _single_glyph(text: str) -> str:
    if _single_line(text).isspace() or len(graphemes(text)) != 1:
        raise ValueError("a symbol is one visible Unicode grapheme")
    return text


Summary = Annotated[
    str, StringConstraints(min_length=1, max_length=240, pattern=r"\S"), AfterValidator(_single_line)
]
Symbol = Annotated[str, StringConstraints(min_length=1, max_length=32), AfterValidator(_single_glyph)]
BitmapRow = Annotated[str, StringConstraints(pattern=r"^[01]{1,12}$")]
TrackID = Annotated[
    str, StringConstraints(min_length=1, max_length=64, pattern=r"\S"), AfterValidator(_single_line)
]
Column = Annotated[int, Field(strict=True, ge=0, lt=COLUMNS)]
Row = Annotated[int, Field(strict=True, ge=0, lt=ROWS)]
Brightness = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Scale = Annotated[float, Field(strict=True, ge=0.25, le=4, allow_inf_nan=False)]
Milliseconds = Annotated[int, Field(strict=True, ge=0, le=5000)]


class Mark(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: Column
    y: Row
    brightness: Brightness
    scale: Scale = 1


class GlyphRun(Mark):
    text: Annotated[str, StringConstraints(min_length=1, max_length=256), AfterValidator(_single_line)]

    @model_validator(mode="after")
    def check_run_width(self) -> Self:
        if self.x + len(graphemes(self.text)) > COLUMNS:
            raise ValueError("a run must end at or before column 119")
        return self


class GlyphCell(Mark):
    id: TrackID
    symbol: Symbol


class GlyphBitmap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: Symbol
    bitmap: Annotated[list[BitmapRow], Field(min_length=1, max_length=12)]

    @model_validator(mode="after")
    def check_row_widths(self) -> Self:
        if len({len(row) for row in self.bitmap}) != 1:
            raise ValueError("all rows in a custom glyph must have the same width")
        return self


Runs = Annotated[list[GlyphRun], Field(max_length=SLOTS)]
Cells = Annotated[list[GlyphCell], Field(max_length=SLOTS)]
Glyphs = Annotated[list[GlyphBitmap], Field(max_length=SLOTS)]


class GlyphFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: Literal["thinking", "forming", "ready"]
    motion: Literal["step", "glide", "curve"]
    durationMs: Milliseconds
    holdMs: Milliseconds = 0
    runs: Runs = Field(default_factory=list)
    cells: Cells = Field(default_factory=list)

    @model_validator(mode="after")
    def check_tracking_ids(self) -> Self:
        if len({unicodedata.normalize("NFC", cell.id) for cell in self.cells}) != len(self.cells):
            raise ValueError("cell ids must be unique within a frame")
        return self


Frames = Annotated[list[GlyphFrame], Field(min_length=1, max_length=16)]


class GlyphProgram(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: Summary
    glyphs: Glyphs = Field(default_factory=list)
    background: Runs = Field(default_factory=list)
    frames: Frames

    @model_validator(mode="after")
    def check_program(self) -> Self:
        if len({unicodedata.normalize("NFC", glyph.symbol) for glyph in self.glyphs}) != len(self.glyphs):
            raise ValueError("custom glyph symbols must be unique")
        if sum(frame.durationMs + frame.holdMs for frame in self.frames) > MAX_PLAYBACK_MS:
            raise ValueError("the combined duration and holds must be at most 30 seconds")
        encoded = json.dumps(self.wire_component(), ensure_ascii=False, separators=(",", ":")).encode()
        if len(encoded) > MAX_PROGRAM_BYTES:
            raise ValueError("the matrix program must fit within 256 KiB; combine adjacent cells into runs")
        return self

    def wire_component(self) -> dict[str, Any]:
        return {
            "id": "root",
            "component": "GlyphMatrix",
            "columns": COLUMNS,
            "rows": ROWS,
            **self.model_dump(exclude_defaults=True),
        }


SendGlyphMatrix = Callable[[GlyphProgram], Awaitable[bool]]


class TooLarge(Exception):
    """A sender's path cannot carry this program in one message (the talk's data channel): it is never cut,
    the model is asked to simplify."""


LINK_IN_SUMMARY = (
    "Not shown: the summary has a link that is not in the user's own words. Describe the drawing without it."
)
QUOTES_OUTSIDE = (
    "Not shown: the summary repeats words from an email or a page. Describe the drawing in your own words."
)
LINK_IN_DRAWING = (
    "Not shown: the drawing has a link that is not in the user's own words. Draw it without the link."
)
QUOTES_IN_DRAWING = (
    "Not shown: the drawing repeats words from an email or a page. Draw it with your own words."
)
TOO_LARGE_ON_TALK = (
    "Not shown: this drawing is too large to send while talking. Simplify it: use fewer frames, runs or "
    "cells, then try again."
)


def _layers(program: GlyphProgram) -> list[list[tuple[int, int, str]]]:
    """The text each layer draws (the background, then each frame's runs and cells), as (row, column, text)
    in reading order, custom glyph symbols last."""
    layers = [[(r.y, r.x, r.text) for r in program.background]]
    for frame in program.frames:
        layers.append(
            [*((r.y, r.x, r.text) for r in frame.runs), *((c.y, c.x, c.symbol) for c in frame.cells)]
        )
    layers.append([(0, 0, glyph.symbol) for glyph in program.glyphs])
    return [sorted(layer) for layer in layers if layer]


def _drawn_texts(program: GlyphProgram) -> tuple[list[str], list[str]]:
    """Every text the canvas would draw, for the two checks. For a link: each run, cell and custom glyph by
    itself, and each row of a layer read as one line (a link split over two runs of a row is the same link).
    For quoted words: those, and each layer read as one text, row after row (a quotation split over two rows
    is the same quotation). A link check reads a text's whole length, so no text longer than a row is joined
    for it."""
    links: dict[str, None] = {}
    quotes: dict[str, None] = {}
    for layer in _layers(program):
        for row in dict.fromkeys(y for y, _, _ in layer):
            parts = [text for y, _, text in layer if y == row]
            for joint in (" ", ""):
                links[joint.join(parts)] = None
        for _, _, text in layer:
            links[text] = None
            quotes[text] = None
        quotes[" ".join(text for _, _, text in layer)] = None
    return list(links), list(quotes)


def _refused(program: GlyphProgram, held: ProfileTurn) -> str | None:
    """The refusal the summary or the canvas's words earn (a link that is not the user's, words quoted from
    outside text the turn read), else None."""
    taint = current()
    known, own, words = taint.values(), taint.own_links(), [held.words]
    if foreign_link(program.summary, known, own, words, None) is not None:
        return LINK_IN_SUMMARY
    if action_rules.quotes_outside(program.summary, taint.texts()):
        return QUOTES_OUTSIDE
    links, quotes = _drawn_texts(program)
    if any(foreign_link(text, known, own, words, None) is not None for text in links):
        return LINK_IN_DRAWING
    if (outside := taint.texts()) and any(action_rules.quotes_outside(text, outside) for text in quotes):
        return QUOTES_IN_DRAWING
    return None


def add_glyph_tool(
    agent: Agent[Any, Any], send: SendGlyphMatrix, loop: Round | None, held: ProfileTurn
) -> None:
    @tool(
        agent,
        "read",
        own=True,
        tier="voice",
        shows=True,
        reads_nothing=True,
        tap_ok=True,
        output=TEXT,
        sequential=True,
    )
    async def show_glyph_matrix(
        summary: Summary, frames: Frames, glyphs: Glyphs | None = None, background: Runs | None = None
    ) -> str:
        """Compose and animate a drawing on the 120-column by 216-row iPhone Home canvas.

        Send an early thinking frame or short thinking sequence when a visual status helps the current
        turn. Later calls can replace the sequence with a symbol, a face, a few words, a schematic map,
        or a result. Show public status and results only. Keep the summary short, useful and accessible.

        Coordinates start at (0,0) in the top left. A run lays text from (x,y) in adjacent columns,
        one Unicode grapheme per column. ASCII spaces advance a column without drawing. Pack repeated
        marks or adjacent glyphs into runs of shared brightness and scale. For a mark that moves between
        frames, use a cell with the same id in each frame. Brightness is 0 through 1; scale defaults
        to 1 and can be 0.25 through 4. In a layer, later marks at the same coordinate replace earlier
        marks. Frame cells are laid after frame runs. An empty frame clears foreground artwork.

        Supply 1 to 16 complete frames. Each has phase thinking, forming, or ready; motion step, glide,
        or curve; durationMs from 0 to 5000; and optional holdMs from 0 to 5000. Use step for an exact
        cut, and glide or curve to move marks with matching ids. The total playback is at most 30 seconds.
        Optional background runs remain fixed across frames. An optional custom glyph maps one visible
        grapheme to up to 12 rows and 12 columns of 0/1 strings. Use custom glyphs when the system's
        characters cannot express a mark. Use a summary in the user's language. Describe a schematic map
        as schematic.
        """
        try:
            program = GlyphProgram(
                summary=summary,
                frames=frames,
                glyphs=glyphs or [],
                background=background or [],
            )
        except ValidationError as error:
            reason = error.errors(include_input=False, include_context=False, include_url=False)[0]["msg"]
            raise ModelRetry(reason) from None
        if (refused := _refused(program, held)) is not None:
            return refused
        try:
            sent = await send(program)
        except TooLarge:
            raise ModelRetry(TOO_LARGE_ON_TALK) from None
        if sent:
            presented(loop, SHOW_GLYPH_MATRIX, "queued")
            return "Glyph matrix sent to the phone."
        return "The glyph matrix could not be shown on this phone."
