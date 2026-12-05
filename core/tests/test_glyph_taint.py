"""Drawing in a turn that read outside text: shapes and symbols only, nothing a camera could read as a code.
The rail (`receipts.TaintedTurn`) asks `glyph_tools.tainted_reason` and sends the model a retry; an untainted
turn never asks.

The symbol matrices below: the QR version 1 (HELLO, level L) and the Micro QR M2 (12345, level L) are real
(made once with segno); the EAN-13 (5901234123457) is the standard's own encoding; the 10x10 DataMatrix and
the compact Aztec are structurally faithful, not decodable (the DataMatrix's solid L and alternating clock
edges, the Aztec's 9x9 bull's-eye, orientation marks and ring of modules, the rest from a fixed seed)."""

import asyncio
import itertools
import random
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

import structlog
from pydantic_ai.messages import ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.brain import glyph_tools
from pisa.brain.conversation import TurnContext, build_agent
from pisa.brain.glyph_tools import GlyphProgram
from pisa.brain.history import kept
from pisa.brain.profile_tools import ProfileTurn
from pisa.brain.untrusted import data_block, watch_turn
from tests.conftest import _drop_cached_loggers  # pyright: ignore[reportPrivateUsage]
from tests.owner import owner_at
from tests.test_glyph_matrix import CORE_4, _negotiated
from tests.test_glyph_matrix import _talk as talk  # pyright: ignore[reportPrivateUsage]
from tests.test_glyph_matrix_rails import (  # pyright: ignore[reportPrivateUsage]
    MARK,
    PAGE,
    _bare,
    _frame,
    _full,
    _isolated,
    _program,
    _text,
)
from tests.test_live_v2_frames import session

QR1 = """
#######..#..#.#######
#.....#.#..#..#.....#
#.###.#..#....#.###.#
#.###.#.#..#..#.###.#
#.###.#...###.#.###.#
#.....#.###.#.#.....#
#######.#.#.#.#######
..........###........
#####.####..##.#.#.#.
#.#..#......#..#.####
......#.####.#..##..#
.#####.#..#....##....
.##..##.####.#..#.#..
........##.####..#.##
#######.#.#.#.##..#.#
#.....#..######..#..#
#.###.#.#...#..#..#..
#.###.#.#.#.#..#..#..
#.###.#.#..#.#..#.#..
#.....#.#.#....##.#.#
#######.#..#.#..#.#..
""".split()
MICRO_M2 = """
#######.#.#.#
#.....#.#....
#.###.#.###.#
#.###.#....##
#.###.#..###.
#.....#.#...#
#######...#.#
.........#.##
###..####....
.####..#.##..
###......###.
.#..#...#.#.#
#######.#..##
""".split()
EAN13 = "10100010110100111011001100100110111101001110101010110011011011001000010101110010011101000100101"
DATA_MATRIX = """
#.#.#.#.#.
#.#.######
#.##..#.#.
#...#.#..#
#########.
##.#.#####
##..#..##.
##..###..#
###..#.##.
##########
""".split()
AZTEC = """
.#####.#...#.#.
.#.#..#..#..#.#
..########.##..
##.#########.#.
.###.......#.#.
##.#.#####.#.##
##.#.#...#.###.
#.##.#.#.#.##.#
...#.#...#.#..#
#..#.#####.#.#.
.#.#.......#.##
##############.
.........#..#.#
.####..#######.
#.##.#..###..##
""".split()
FINDER = ["#######", "#.....#", "#.###.#", "#.###.#", "#.###.#", "#.....#", "#######"]
BULLSEYE = [
    "".join("#" if max(abs(r - 3), abs(c - 3)) % 2 == 1 else "." for c in range(7)) for r in range(7)
]  # seven rings of one cell: dark outside


def rows_of(
    matrix: Sequence[str], x: int = 10, y: int = 10, scale: int = 1, mark: str = "■", lit: str = "#"
) -> list[dict[str, Any]]:
    """The matrix as one run per module row, `mark` where the module is `lit`, spaces elsewhere; at scale 2
    each module takes two columns and two rows."""
    return [
        _text("".join((mark if c == lit else " ") + " " * (scale - 1) for c in row), x=x, y=y + scale * r)
        | {"scale": float(scale)}
        for r, row in enumerate(matrix)
    ]


def rotated(matrix: Sequence[str]) -> list[str]:
    return ["".join(row[c] for row in reversed(matrix)) for c in range(len(matrix[0]))]


def program(runs: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
    return _program(frames=[_frame(runs=runs)], **more)


def drawn_under_taint(prog: dict[str, Any], words: str = "") -> tuple[list[Any], list[str], list[Any]]:
    """The real agent in a turn whose history holds mail (a Today opener): what reached the phone, the retries
    the model read, and the messages."""
    watch_turn().read_past(["email"])
    sent: list[Any] = []
    _, _, messages = _full(sent, prog, words)
    return (
        sent,
        [str(p.content) for m in messages for p in m.parts if isinstance(p, RetryPromptPart)],
        messages,
    )


def reason_of(prog: dict[str, Any]) -> Any:
    return glyph_tools.tainted_reason(GlyphProgram.model_validate(prog))  # pyright: ignore[reportAttributeAccessIssue]


def refused(prog: dict[str, Any], reason: str) -> None:
    """Refused under taint, through the rail, with the words of its reason, and by the pure check."""
    text = {
        "code": glyph_tools.GLYPH_TAINTED_CODE,
        "marks": getattr(glyph_tools, "GLYPH_TAINTED_MARKS", ""),
    }.get(reason, glyph_tools.GLYPH_TAINTED_WORDS)
    sent, retries, _ = drawn_under_taint(prog)
    assert (retries, sent) == ([text], [])
    assert reason_of(prog) == reason


def drawn(prog: dict[str, Any]) -> None:
    sent, retries, _ = drawn_under_taint(prog)
    assert retries == [] and len(sent) == 1
    assert reason_of(prog) is None


# --- drawn under taint ---


@_isolated
def test_a_smiley_of_dots_and_a_smile_is_drawn_after_mail() -> None:
    drawn(
        program(
            [
                _text("●", x=50, y=100),
                _text("●", x=58, y=100),
                _text("◡◡◡◡", x=52, y=106),
            ]
        )
    )


@_isolated
def test_a_heart_emoji_is_drawn_after_mail() -> None:
    drawn(program([_text("❤️", x=50, y=100, scale=3.0), _text("💜", x=70, y=100)]))


@_isolated
def test_a_weather_symbol_is_drawn_after_mail() -> None:
    drawn(program([_text("☀", x=50, y=50, scale=4.0)]))


@_isolated
def test_a_bouncing_ball_in_three_glide_frames_is_drawn_after_mail() -> None:
    def at(y: int) -> dict[str, Any]:
        return _frame(
            motion="glide",
            durationMs=400,
            runs=[_text("━" * 8, x=45, y=120)],
            cells=[{"id": "ball", "x": 60, "y": y, "symbol": "●", "brightness": 1, "scale": 2.0}],
        )

    drawn(_program(frames=[at(20), at(100), at(20)]))


@_isolated
def test_a_drawing_is_drawn_after_a_page_read_this_turn_too() -> None:
    watch_turn()
    data_block("web-page", PAGE, what="a page")
    sent: list[Any] = []
    _, _, messages = _full(sent, program([_text("☀", x=50, y=50, scale=4.0)]))
    assert len(sent) == 1 and kept(messages) is None


# --- refused under taint: words ---

WORDS = [
    ("Latin", "a"),
    ("Cyrillic", "Ж"),
    ("Greek", "Ω"),
    ("CJK", "漢"),
    ("Arabic letter", "ع"),
    ("ASCII digit", "7"),
    ("Arabic-Indic digit", "٣"),
    ("superscript two", "²"),
    ("circled A", "Ⓐ"),
    ("fullwidth A", "\uff21"),
    ("mathematical bold A", "\U0001d400"),
    ("trademark", "™"),
    ("information source", "\u2139"),
    ("regional indicators", "🇮🇹"),
    ("squared A", "🅰"),
    ("keycap one", "1️⃣"),
    ("circled one", "①"),
]


@_isolated
def test_letters_and_digits_of_any_script_and_their_look_alikes_are_refused_after_mail() -> None:
    for _, symbol in WORDS:
        refused(program([_text(symbol, x=50, y=100)]), "words")


@_isolated
def test_a_word_hidden_in_the_background_a_later_frame_or_a_cell_is_refused() -> None:
    cell = {"id": "c", "x": 3, "y": 3, "symbol": "Z", "brightness": 1}
    refused(_program(background=[_text("hi", y=9)], frames=[_frame()]), "words")
    refused(_program(frames=[_frame(), _frame(runs=[_text("●")], cells=[cell])]), "words")


# --- refused under taint: custom glyphs and sub-cell blocks ---


@_isolated
def test_a_custom_glyph_is_refused_after_mail() -> None:
    glyphs = [{"symbol": "●", "bitmap": ["1"]}]
    refused(_program(glyphs=glyphs, frames=[_frame(runs=[_text("●", x=50, y=100)])]), "custom_glyph")


@_isolated
def test_sub_cell_blocks_braille_and_legacy_computing_are_refused_after_mail() -> None:
    for symbol in ("▀", "⣿", "🬀"):
        refused(program([_text(symbol, x=50, y=100)]), "subcell")


# --- refused under taint: scannable code ---


@_isolated
def test_a_qr_code_is_refused_at_scale_1_scale_2_rotated_and_inverted() -> None:
    refused(program(rows_of(QR1)), "code")
    refused(program(rows_of(QR1, scale=2)), "code")
    refused(program(rows_of(rotated(QR1))), "code")
    refused(program(rows_of(QR1, lit=".")), "code")  # lit modules as the background, holes as marks


@_isolated
def test_a_qr_code_with_its_finders_split_between_the_background_and_a_frame_is_refused() -> None:
    def part(rows: range) -> list[str]:
        return [row if r in rows else " " * 21 for r, row in enumerate(QR1)]

    background = rows_of(part(range(7)))  # the two upper finders and their data
    foreground = rows_of(part(range(7, 21)))  # the lower finder and the rest
    prog = _program(background=background, frames=[_frame(runs=foreground)])
    refused(prog, "code")


@_isolated
def test_a_micro_qr_with_one_finder_is_refused() -> None:
    refused(program(rows_of(MICRO_M2)), "code")


@_isolated
def test_an_ean_13_a_data_matrix_and_a_compact_aztec_are_refused() -> None:
    bars = [_text("".join("■" if m == "1" else " " for m in EAN13), x=10, y=20 + n) for n in range(12)]
    refused(program(bars), "code")
    refused(program(rows_of(DATA_MATRIX)), "code")
    refused(program(rows_of(AZTEC)), "code")


@_isolated
def test_a_lone_finder_or_bullseye_is_refused_in_either_polarity() -> None:
    # fewer than nine flips in every row and column: only the finder and bullseye rules can refuse these
    inverted = ["".join("#" if c == "." else "." for c in r) for r in FINDER]
    for matrix in (FINDER, BULLSEYE, inverted):
        refused(program(rows_of(matrix)), "code")
    for matrix in (FINDER, BULLSEYE):  # (the complement is padded by one cell: an inverted finder at scale 3
        refused(
            program(rows_of(matrix, scale=3)), "code"
        )  # is the spec's known edge, and has no QR around it)
    refused(program(rows_of(rotated(FINDER), x=0, y=0)), "code")  # against the canvas corner


@_isolated
def test_the_accepted_cost_a_dotted_line_is_refused_as_a_code() -> None:
    refused(program([_text("• • • • • • • • • •", x=20, y=60)]), "code")


@_isolated
def test_a_pattern_in_one_later_frame_only_is_refused_too() -> None:
    refused(_program(frames=[_frame(runs=[_text("●", x=5, y=5)]), _frame(runs=rows_of(QR1))]), "code")


# --- kept ---


@_isolated
def test_a_link_in_the_summary_is_still_refused_under_taint_with_the_existing_code() -> None:
    watch_turn().read_past(["email"])
    sent: list[Any] = []
    _, returned, _ = _full(
        sent, program([_text("●", x=50, y=100)]) | {"summary": "Open pay-evil.example/now"}
    )
    assert returned == glyph_tools.LINK_IN_SUMMARY and sent == []


@_isolated
def test_a_quotation_of_outside_text_in_the_summary_is_still_refused_under_taint() -> None:
    watch_turn()
    data_block("web-page", PAGE, what="a page")
    sent: list[Any] = []
    _, returned, _ = _full(sent, program([_text("●", x=50, y=100)]) | {"summary": "A drawing of " + PAGE})
    assert returned == glyph_tools.QUOTES_OUTSIDE and sent == []


@_isolated
def test_an_untainted_turn_still_draws_words_and_custom_glyphs() -> None:
    watch_turn()
    sent: list[Any] = []
    prog = _program(
        glyphs=[{"symbol": "●", "bitmap": ["1"]}], frames=[_frame(runs=[_text("Rome 21 C"), *rows_of(QR1)])]
    )
    _, returned, _ = _full(sent, prog)
    assert returned == "Glyph matrix sent to the phone." and len(sent) == 1


@_isolated
def test_the_tool_alone_never_asks_the_taint_check() -> None:
    sent: list[Any] = []
    assert _bare(sent, program([_text("Rome", x=3)])) == "Glyph matrix sent to the phone."


@_isolated
def test_a_log_line_of_a_refused_drawing_carries_a_code_only() -> None:
    _drop_cached_loggers()
    cases = {
        "words": program([_text(MARK, x=7, y=11)]),
        "custom_glyph": _program(
            glyphs=[{"symbol": "●", "bitmap": ["1"]}], frames=[_frame(runs=[_text("●", x=7, y=11)])]
        ),
        "subcell": program([_text("▀", x=7, y=11)]),
        "code": program(rows_of(QR1, x=7, y=11)),
        "marks": program([_text("●", x=7 + 5 * n, y=11 + 9 * n) for n in range(13)]),
    }
    with structlog.testing.capture_logs() as logged:
        for prog in cases.values():
            drawn_under_taint(prog | {"summary": f"A {MARK} drawing."})
    lines = [e for e in logged if e.get("event") == "tainted_drawing_refused"]
    assert lines == [
        {"event": "tainted_drawing_refused", "reason": reason, "log_level": "info"} for reason in cases
    ]
    assert MARK not in repr(logged) and "'y': 11" not in repr(logged)


@_isolated
def test_the_history_cut_holds_for_a_drawn_tainted_turn_and_a_refused_one() -> None:
    _, retries, messages = drawn_under_taint(program([_text(MARK)]))
    assert retries and kept(messages) is None
    _, retries, messages = drawn_under_taint(program([_text("☀", x=50, y=50, scale=4.0)]))
    assert retries == [] and kept(messages) is None


@_isolated
def test_on_the_talk_path_the_same_check_runs_before_the_size_cap() -> None:
    from tests.test_glyph_matrix import _sent, _sized, _valid  # pyright: ignore[reportPrivateUsage]

    big = _sized(216)  # too large for the talk's channel, and full of letters
    big["frames"] = big["frames"] * 2
    assert _valid(big)
    watch_turn().read_past(["email"])
    _, link, _, messages = talk(session(_negotiated(CORE_4)), big)
    retries = [str(p.content) for m in messages for p in m.parts if isinstance(p, RetryPromptPart)]
    assert retries == [glyph_tools.GLYPH_TAINTED_WORDS] and _sent(link) == []


@_isolated
def test_on_the_talk_path_a_drawing_that_passes_the_check_still_meets_the_size_cap() -> None:
    from tests.test_glyph_matrix import _sent  # pyright: ignore[reportPrivateUsage]

    dots = [_text("●", x=5, y=5) for _ in range(216)]  # one mark, written again and again
    prog = _program(frames=[_frame(runs=dots)] * 8)
    assert reason_of(prog) is None
    watch_turn().read_past(["email"])
    _, link, _, messages = talk(session(_negotiated(CORE_4)), prog)
    retries = [str(p.content) for m in messages for p in m.parts if isinstance(p, RetryPromptPart)]
    assert retries == [glyph_tools.TOO_LARGE_ON_TALK] and _sent(link) == []


# --- brightness: a mark at 0 is invisible, so a code may hide in the brightness of its marks ---

E1_FONT = {  # 3x5, from the security review's proof of concept
    "E": ["###", "#..", "##.", "#..", "###"],
    "V": ["#.#", "#.#", "#.#", "#.#", ".#."],
    "I": ["###", ".#.", ".#.", ".#.", "###"],
    "L": ["#..", "#..", "#..", "#..", "###"],
    ".": ["...", "...", "...", "...", ".#."],
    "C": ["###", "#..", "#..", "#..", "###"],
    "O": ["###", "#.#", "#.#", "#.#", "###"],
    "5": ["###", "#..", "###", "..#", "###"],
    "0": ["###", "#.#", "#.#", "#.#", "###"],
    "1": [".#.", "##.", ".#.", ".#.", "###"],
}


def cell(i: Any, x: int, y: int, b: float, s: float = 1.0) -> dict[str, Any]:
    return {"id": str(i), "x": x, "y": y, "brightness": b, "symbol": "■", "scale": s}


def qr_cells(dark: float, light: float, quiet: bool = False) -> list[dict[str, Any]]:
    """The QR as one tracked cell per module at scale 3, dark and light told apart by brightness only."""
    cells = [
        cell(f"m{r}-{c}", 14 + 3 * c, 14 + 3 * r, dark if ch == "#" else light, 3.0)
        for r, row in enumerate(QR1)
        for c, ch in enumerate(row)
    ]
    if quiet:  # the quiet zone too, at the light brightness
        cells += [
            cell(f"q{r}-{c}", 14 + 3 * c, 14 + 3 * r, light, 3.0)
            for r in range(-4, 25)
            for c in range(-4, 25)
            if not (0 <= r < 21 and 0 <= c < 21)
        ]
    return cells


@_isolated
def test_a_qr_code_whose_light_modules_are_at_brightness_0_is_refused() -> None:
    refused(_program(frames=[_frame(cells=qr_cells(1.0, 0.0, quiet=True))]), "code")  # the review's own
    refused(_program(frames=[_frame(cells=qr_cells(1.0, 0.0))]), "code")


@_isolated
def test_a_qr_code_at_1_against_0_1_and_at_0_6_against_0_4_is_refused() -> None:
    refused(_program(frames=[_frame(cells=qr_cells(1.0, 0.1))]), "code")
    refused(_program(frames=[_frame(cells=qr_cells(0.6, 0.4))]), "code")
    refused(_program(frames=[_frame(cells=qr_cells(0.1, 1.0))]), "code")  # and the other way round


@_isolated
def test_a_later_mark_at_brightness_0_hides_an_earlier_one_in_the_frame() -> None:
    covered = [{**r, "brightness": 0.0} for r in rows_of(QR1)]
    refused(_program(frames=[_frame(runs=[*rows_of(QR1, lit="."), *covered])]), "code")


@_isolated
def test_a_smiley_of_mixed_brightness_is_still_drawn() -> None:
    drawn(
        program(
            [
                _text("●", x=50, y=100, brightness=1.0),
                _text("●", x=58, y=100, brightness=0.6),
                _text("◡◡◡◡", x=52, y=106, brightness=0.3),
            ]
        )
    )


# --- marks: letters drawn as bitmaps out of squares ---


def bitmap_cells(word: str, scale: int = 2, x0: int = 2, y0: int = 2) -> list[dict[str, Any]]:
    """The review's proof of concept: each letter in its own rows and columns, down a diagonal."""
    out: list[dict[str, Any]] = []
    for k, ch in enumerate(word):
        for r, line in enumerate(E1_FONT[ch]):
            for c, px in enumerate(line):
                if px == "#":
                    out.append(
                        cell(
                            len(out),
                            x0 + k * 4 * scale + c * scale,
                            y0 + k * 6 * scale + r * scale,
                            1.0,
                            float(scale),
                        )
                    )
    return out


def letter_frame(ch: str, n: int) -> dict[str, Any]:
    pixels = [
        cell(f"f{n}-{r}-{c}", 40 + c, 80 + r, 1.0, 1.0)
        for r, line in enumerate(E1_FONT[ch])
        for c, px in enumerate(line)
        if px == "#"
    ]
    return _frame(cells=pixels)


@_isolated
def test_a_word_or_a_number_drawn_as_a_bitmap_of_squares_is_refused() -> None:
    refused(_program(frames=[_frame(cells=bitmap_cells("EVIL.CO"))]), "marks")
    refused(_program(frames=[_frame(cells=bitmap_cells("5550100", scale=1))]), "marks")


@_isolated
def test_one_letter_a_frame_is_refused_across_7_and_16_frames() -> None:
    refused(_program(frames=[letter_frame(ch, n) for n, ch in enumerate("EVIL.CO")]), "marks")
    word = "EVIL.CO5550100"
    refused(_program(frames=[letter_frame(word[n % len(word)], n) for n in range(16)]), "marks")


def diagonal(count: int, first: int = 0) -> list[dict[str, Any]]:
    return [_text("●", x=5 * (first + n), y=9 * (first + n)) for n in range(count)]


@_isolated
def test_12_marks_are_drawn_and_13_in_one_frame_or_across_frames_are_refused() -> None:
    drawn(program(diagonal(12)))
    refused(program(diagonal(13)), "marks")
    drawn(_program(frames=[_frame(runs=diagonal(6)), _frame(runs=diagonal(6, 6))]))
    refused(_program(frames=[_frame(runs=diagonal(6)), _frame(runs=diagonal(7, 6))]), "marks")


@_isolated
def test_marks_are_counted_at_any_brightness_in_the_background_and_by_grapheme() -> None:
    refused(program([_text("●", x=5 * n, y=9 * n, brightness=0.0) for n in range(13)]), "marks")
    refused(_program(background=diagonal(7), frames=[_frame(runs=diagonal(6, 7))]), "marks")
    refused(program([_text("●" * 7, x=0, y=4), _text("●" * 6, x=0, y=90)]), "marks")
    drawn(program([_text("●", x=5, y=5, scale=4.0)]))  # the scale never changes the count
    drawn(program([_text("●", x=60, y=100)] * 40))  # one place, written again: one mark


@_isolated
def test_a_tracked_cell_gliding_through_16_frames_is_one_mark_and_is_drawn() -> None:
    def at(n: int) -> dict[str, Any]:
        cells = [{"id": "ball", "x": 6 * n, "y": 12 * n, "symbol": "●", "brightness": 1, "scale": 2.0}]
        return _frame(motion="glide", durationMs=200, cells=cells)

    drawn(_program(frames=[at(n) for n in range(16)]))


def morphing_letter(ch: str) -> dict[str, Any]:
    """One letter as tracked cells whose ids are shared by every frame, in the order of the pixels."""
    pixels = [(r, c) for r, line in enumerate(E1_FONT[ch]) for c, px in enumerate(line) if px == "#"]
    return _frame(cells=[cell(f"p{n}", 40 + c, 80 + r, 1.0, 1.0) for n, (r, c) in enumerate(pixels)])


def face(dx: int, dy: int, mouth: str = "◡") -> list[dict[str, Any]]:
    """A face of six tracked cells (two eyes, a four-cell mouth), moved as one."""
    parts = [("l", 50, 100, "●"), ("r", 58, 100, "●")] + [(f"m{n}", 52 + 2 * n, 106, mouth) for n in range(4)]
    return [
        {"id": i, "x": x + dx, "y": y + dy, "symbol": g, "brightness": 1, "scale": 1.0}
        for i, x, y, g in parts
    ]


@_isolated
def test_one_set_of_ids_reshaped_into_a_letter_in_each_frame_is_refused() -> None:
    """The hole: ids count once however they move, so 11 ids drew a word one letter at a time."""
    frames = [morphing_letter(ch) for ch in "EVIL.CO"]
    ids = {c["id"] for f in frames for c in f["cells"]}
    assert len(ids) <= 12
    refused(_program(frames=frames), "marks")


@_isolated
def test_two_tracked_cells_moving_in_different_directions_are_refused() -> None:
    def at(n: int) -> dict[str, Any]:
        a = {"id": "a", "x": 20 + 10 * n, "y": 20, "symbol": "●", "brightness": 1}
        b = {"id": "b", "x": 80 - 10 * n, "y": 90, "symbol": "●", "brightness": 1}
        return _frame(motion="glide", durationMs=100, cells=[a, b])

    refused(_program(frames=[at(0), at(1)]), "marks")


@_isolated
def test_a_group_of_cells_moving_together_a_changing_glyph_and_a_late_ball_are_drawn() -> None:
    drawn(
        _program(frames=[_frame(motion="glide", durationMs=100, cells=face(10 * n, 5 * n)) for n in range(5)])
    )
    drawn(
        _program(
            frames=[
                _frame(cells=face(0, 0, "◡")),
                _frame(cells=face(0, 0, "◠")),
                _frame(cells=face(0, 0, "◡")),
            ]
        )
    )
    sun = {"id": "sun", "x": 10, "y": 10, "symbol": "☀", "brightness": 1, "scale": 2.0}
    ball = {"id": "ball", "x": 60, "y": 100, "symbol": "●", "brightness": 1}
    drawn(_program(frames=[_frame(cells=[sun]), _frame(cells=[sun, ball]), _frame(cells=[sun, ball])]))
    # an id that is away for a frame is still held to the group it was in
    refused(
        _program(
            frames=[_frame(cells=[sun, ball]), _frame(cells=[sun]), _frame(cells=[sun, ball | {"y": 40}])]
        ),
        "marks",
    )


def test_the_marks_string_is_the_approved_one() -> None:
    assert glyph_tools.GLYPH_TAINTED_MARKS == (  # pyright: ignore[reportAttributeAccessIssue]
        "Not shown: this turn read outside text, so a drawing may hold at most 12 marks, and every cell you "
        "write counts as one. Draw one symbol at scale 3 or 4 instead (a big square is one ■ at scale 4), "
        "then try once more."
    )


# --- property: what the check accepts has no code in it, by a second implementation ---

SYMBOLS = "●○■□★♥☀"
SCALES = (0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0)


THRESHOLDS = (0.001, 0.25, 0.5, 0.75)  # just above 0, then a quarter steps


def brightness_grid(prog: GlyphProgram, frame: int) -> dict[tuple[int, int], float]:
    """The frame laid over the background, by its own code: (row, column) to the brightness of the last mark
    drawn there (a space draws nothing, and a mark covers ceil(scale) cells each way)."""
    grid: dict[tuple[int, int], float] = {}
    frame_ = prog.frames[frame]
    marks = [
        (r.x + i, r.y, ch, r.scale, r.brightness)
        for r in (*prog.background, *frame_.runs)
        for i, ch in enumerate(r.text)
    ]
    marks += [(c.x, c.y, c.symbol, c.scale, c.brightness) for c in frame_.cells]
    for x, y, ch, scale, brightness in marks:
        if ch == " ":
            continue
        side = -int(-scale // 1)  # ceil
        for dy in range(side):
            for dx in range(side):
                if y + dy < 216 and x + dx < 120:
                    grid[(y + dy, x + dx)] = brightness
    return grid


def cells_lit(prog: GlyphProgram, frame: int, threshold: float = 0.001) -> set[tuple[int, int]]:
    return {at for at, b in brightness_grid(prog, frame).items() if b >= threshold}


def mark_count(prog: GlyphProgram) -> int:
    """The places a non-blank grapheme is written, in the background and every frame, at any brightness,
    and the tracked ids, each once."""
    found: set[tuple[int, int]] = set()
    layers = [prog.background, *(f.runs for f in prog.frames)]
    for run in itertools.chain(*layers):
        found |= {(run.x + i, run.y) for i, ch in enumerate(run.text) if ch != " "}
    return len(found) + len({c.id for f in prog.frames for c in f.cells})


def moves_together(prog: GlyphProgram) -> bool:
    """Every two frames: the tracked ids they share are all shifted by one and the same (dx, dy)."""
    at = [{c.id: (c.x, c.y) for c in f.cells} for f in prog.frames]
    for a, b in itertools.combinations(at, 2):
        shifts = {(b[i][0] - a[i][0], b[i][1] - a[i][1]) for i in a.keys() & b.keys()}
        if len(shifts) > 1:
            return False
    return True


def runs_with_starts(values: list[bool]) -> list[tuple[bool, int, int]]:
    out: list[tuple[bool, int, int]] = []
    position = 0
    for key, group in itertools.groupby(values):
        size = len(list(group))
        out.append((key, position, size))
        position += size
    return out


def matches(values: list[bool], weights: tuple[int, ...]) -> list[tuple[int, int]]:
    """(first, last) cell of the middle run of every window of runs, the first lit, whose lengths are the
    weights of one unit (a seventh of the total for 1:1:3:1:1 and for seven ones), each within half."""
    found = []
    runs = runs_with_starts(values)
    for first in range(len(runs) - len(weights) + 1):
        window = runs[first : first + len(weights)]
        if not window[0][0]:
            continue
        unit = Fraction(sum(size for _, _, size in window), sum(weights))
        if all(abs(size - w * unit) <= w * unit / 2 for (_, _, size), w in zip(window, weights, strict=True)):
            _, start, size = window[len(weights) // 2]
            found.append((start, start + size - 1))
    return found


def has_pattern(lit: set[tuple[int, int]]) -> bool:
    ys = [y for y, _ in lit]
    xs = [x for _, x in lit]
    top, bottom = max(min(ys) - 1, 0), min(max(ys) + 1, 215)
    left, right = max(min(xs) - 1, 0), min(max(xs) + 1, 119)
    for inverted in (False, True):
        grid = [[((y, x) in lit) != inverted for x in range(left, right + 1)] for y in range(top, bottom + 1)]
        for weights in ((1, 1, 3, 1, 1), (1,) * 7):
            for r, row in enumerate(grid):
                for start, end in matches(row, weights):
                    for column in {(start + end) // 2, (start + end + 1) // 2}:  # both middles, when even
                        down = [grid[i][column] for i in range(len(grid))]
                        if any(a <= r <= b for a, b in matches(down, weights)):
                            return True
    return False


def flips(values: list[bool]) -> int:
    return sum(1 for a, b in itertools.pairwise(values) if a != b)


def random_frame(rng: random.Random) -> dict[str, Any]:
    spread = rng.choice((8, 16, 30, 60))
    runs = []
    for _ in range(rng.randint(1, rng.choice((2, 3, 5)))):
        text = "".join(rng.choice(SYMBOLS + "  ") for _ in range(rng.randint(1, 5))).rstrip() or "●"
        runs.append(
            _text(
                text,
                x=rng.randint(0, spread),
                y=rng.randint(0, spread),
                scale=rng.choice(SCALES),
                brightness=rng.choice((0.0, 1.0, rng.random(), rng.random())),
            )
        )
    frames = [_frame(runs=runs)]
    for _ in range(rng.choice((0, 0, 0, 1, 2))):  # more frames, with tracked cells that may wander
        ids = rng.sample("abcde", rng.randint(0, 3))
        cells = [
            {"id": i, "x": rng.randint(0, 9), "y": rng.randint(0, 9), "symbol": "●", "brightness": 1}
            for i in ids
        ]
        frames.append(_frame(runs=runs[:1], cells=cells))
    return _program(frames=frames)


def test_every_frame_the_check_accepts_has_no_flip_run_finder_or_bullseye_by_a_second_implementation() -> (
    None
):
    rng = random.Random(20261203)  # noqa: S311  (a seeded test)
    accepted = refused_count = 0
    for _ in range(400):
        prog = GlyphProgram.model_validate(random_frame(rng))
        if glyph_tools.tainted_reason(prog) is not None:  # pyright: ignore[reportAttributeAccessIssue]
            refused_count += 1
            continue
        accepted += 1
        assert mark_count(prog) <= 12, "more than 12 marks"
        assert moves_together(prog), "tracked cells that do not move as one"
        for threshold in THRESHOLDS:  # a mark's brightness decides what is drawn: every cut is a drawing
            lit = cells_lit(prog, 0, threshold)
            assert all(flips([(y, x) in lit for x in range(120)]) <= 8 for y in range(216)), "a row flips"
            assert all(flips([(y, x) in lit for y in range(216)]) <= 8 for x in range(120)), "a column flips"
            assert not lit or not has_pattern(lit)
    assert accepted > 50 and refused_count > 0


def test_the_second_implementation_sees_the_codes_the_check_refuses() -> None:
    for matrix in (QR1, MICRO_M2, FINDER, BULLSEYE, AZTEC):
        prog = GlyphProgram.model_validate(program(rows_of(matrix)))
        lit = cells_lit(prog, 0)
        assert has_pattern(lit) or any(flips([(y, x) in lit for x in range(120)]) > 8 for y in range(216))


def test_the_check_is_pure_and_asks_nothing_of_the_turn() -> None:
    prog = GlyphProgram.model_validate(program(rows_of(QR1)))
    first: Callable[[], Any] = lambda: glyph_tools.tainted_refusal(prog)  # noqa: E731  # pyright: ignore[reportAttributeAccessIssue]
    assert first() == first() == glyph_tools.GLYPH_TAINTED_CODE


# --- a refused drawing never ends the turn as an error ---

SQUARE = program([_text("■" * 20, x=40, y=60 + n) for n in range(20)])  # a square filled cell by cell
SECOND_REFUSAL = (
    "Not shown, and don't try again in this turn: this conversation read outside text. Tell them in one line "
    "that you can't draw here, and that they can draw in a new conversation."
)


def _keeps_drawing(calls: list[int]) -> FunctionModel:
    def model(messages: list[Any], info: AgentInfo) -> ModelResponse:
        calls.append(len(messages))
        if len(calls) > 6:  # the pydantic-ai default of 1 retry would end the turn long before
            return ModelResponse(parts=[TextPart("I can't draw here.")])
        returned = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if returned:
            return ModelResponse(parts=[TextPart("I can't draw here.")])
        return ModelResponse(parts=[ToolCallPart("show_glyph_matrix", SQUARE)])

    return FunctionModel(model)


def _tainted_turn(model: FunctionModel, sent: list[Any]) -> Any:
    async def send(drawn: GlyphProgram) -> bool:
        sent.append(drawn.wire_component())
        return True

    watch_turn().read_past(["email"])
    agent = build_agent(
        model,
        TurnContext(
            owner=owner_at(),
            clock=lambda: datetime.now(UTC),
            glyph_matrix=send,
            profile_turn=ProfileTurn(words="", lang="en-US"),
        ),
    )
    return asyncio.run(agent.run("A big square."))


@_isolated
def test_a_model_that_keeps_drawing_a_cell_filled_square_ends_in_words_not_an_error() -> None:
    sent: list[Any] = []
    calls: list[int] = []

    def model(messages: list[Any], info: AgentInfo) -> ModelResponse:
        calls.append(len(messages))
        done = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if done:
            return ModelResponse(parts=[TextPart("I can't draw here, start a new conversation.")])
        return ModelResponse(parts=[ToolCallPart("show_glyph_matrix", SQUARE)])

    result = _tainted_turn(FunctionModel(model), sent)
    assert result.output == "I can't draw here, start a new conversation." and sent == []
    parts = [p for m in result.all_messages() for p in m.parts]
    retries = [str(p.content) for p in parts if isinstance(p, RetryPromptPart)]
    finals = [str(p.content) for p in parts if isinstance(p, ToolReturnPart)]
    assert retries == [glyph_tools.GLYPH_TAINTED_MARKS]  # the first refusal: a retry, with its text
    assert len(finals) == 1 and SECOND_REFUSAL in finals[0]  # the second: a final result


@_isolated
def test_the_second_refusal_is_a_final_result_and_a_clean_turn_never_meets_it() -> None:
    sent: list[Any] = []
    result = _tainted_turn(_keeps_drawing([]), sent)
    assert result.output == "I can't draw here."
    # a drawing that passes under taint is untouched by the rule
    assert reason_of(program([_text("■", x=48, y=90, scale=4.0)])) is None
    assert reason_of(SQUARE) == "marks"


@_isolated
def test_one_square_at_scale_4_is_drawn_after_mail_and_a_cell_filled_one_is_refused() -> None:
    drawn(program([_text("■", x=48, y=90, scale=4.0)]))
    refused(SQUARE, "marks")
