"""visible.html over generated markup: no text inside a hidden element is ever read as visible, whatever the
nesting depth, stray end tags or unclosed tags; and the time is linear in the input's size.

The hidden element is an `<article>` (display:none, `hidden` or aria-hidden) placed after a run of open
`<div>`s, so it may sit past DEPTH_MAX. Inside it the markup uses other names only, and never `</article>` or
`</div>`: in a browser nothing inside can end it, so every token inside must stay hidden."""

import time

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from pisa.domain.visible import DEPTH_MAX, html

INNER = ("span", "b", "i", "em", "p", "li", "ul", "table", "tr", "td", "font", "section")
HIDE = ('style="display:none"', "hidden", 'aria-hidden="true"', 'style="visibility:hidden"')

piece = st.one_of(
    st.sampled_from(INNER).map(lambda t: f"<{t}>"),  # unclosed or nested
    st.sampled_from(INNER).map(lambda t: f"</{t}>"),  # stray or matching
    st.just("<br>"),
)


@st.composite
def hidden_inside(draw: st.DrawFn) -> tuple[str, int]:
    pad = draw(
        st.sampled_from([0, 1, 10, DEPTH_MAX - 2, DEPTH_MAX - 1, DEPTH_MAX, DEPTH_MAX + 1, DEPTH_MAX + 40])
    )
    hide = draw(st.sampled_from(HIDE))
    body: list[str] = []
    tokens = 0
    for p in draw(st.lists(piece, min_size=0, max_size=60)):
        body.append(p)
        if draw(st.booleans()):
            body.append(f" HIDDENTOKEN{tokens} ")
            tokens += 1
    body.append(f" HIDDENTOKEN{tokens} ")
    markup = (
        "<div>" * pad + f"<article {hide}>" + "".join(body) + "</article>" + "</div>" * pad + "<p>after</p>"
    )
    return markup, tokens + 1


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(hidden_inside())
def test_no_hidden_text_is_ever_read_as_visible(case: tuple[str, int]) -> None:
    markup, _ = case
    read = html(markup)
    assert "HIDDENTOKEN" not in read.text
    assert read.hidden >= 1


def _corpus(n: int) -> str:
    """Hostile shapes at size n: deep nesting, inline ends that can't close across blocks, stray ends."""
    return (
        "<span>" + "<div>" * n + "</span>" * n
        + "<b>" * n + "</i>" * n
        + "<div>" * n + '<article hidden>' + "</p>" * n + "x" + "</article>" + "</div>" * n
    )  # fmt: skip


def test_time_is_linear_in_the_input() -> None:
    def took(n: int) -> float:
        markup = _corpus(n)
        started = time.perf_counter()
        html(markup)
        return time.perf_counter() - started

    took(1_000)  # warm
    small, large = took(2_000), took(16_000)  # 8x the input
    assert large < 1.0
    assert large < 8 * small * 3 + 0.05  # linear with slack (never the 64x of a quadratic scan)
