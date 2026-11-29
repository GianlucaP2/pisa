"""The tier table's fixed rows hold for any table and any set of lanes (they are written on properties)."""

import dataclasses
import tomllib

import pytest

from pisa.catalog import BUILTIN_ROOT, load
from pisa.catalog.models import Tiers
from pisa.catalog.tiers import TierInputs, clamp, decide

SURE = TierInputs(
    gate="pass",
    flag="none",
    grade="hard",
    confidence="high",
    status="done",
    conditional=False,
    stakes="normal",
    sender_rule="none",
    closes=False,
    by_owner=False,
    instruction=False,
    asserted=True,
    origin="new",
    joins=True,
)


def tiers(text: str) -> Tiers:
    return Tiers.model_validate(tomllib.loads(text))


BOLD = """
schema = 1
[lanes.bold]
rank = 9
replays = true
surface = "storyline"
[lanes.act]
rank = 4
replays = true
surface = "storyline"
[lanes.show]
rank = 3
replays = false
surface = "storyline"
[lanes.forse]
rank = 2
replays = false
surface = "apart"
[[rows]]
lane = "bold"
reason = "always"
"""


def test_the_builtin_table_reproduces_v016_on_a_sure_event() -> None:
    assert decide(load().tiers, SURE)[:2] == ("act", "default")
    assert decide(load().tiers, dataclasses.replace(SURE, sender_rule="muted"))[:2] == (
        "hold",
        "sender_muted",
    )
    assert decide(load().tiers, dataclasses.replace(SURE, grade="soft", confidence="low"))[:2] == (
        "hold",
        "soft_low",
    )


@pytest.mark.parametrize(
    ("change", "lane", "fixed"),
    [
        ({"closes": True, "grade": "soft"}, "show", "F1"),
        ({"closes": True, "grade": "structural"}, "show", "F1"),
        ({"closes": True, "instruction": True}, "show", "F2"),
        ({"stakes": "money", "grade": "soft"}, "forse", "F3"),
        ({"stakes": "legal", "grade": "soft", "closes": True}, "forse", "F3"),
        ({"asserted": False}, "show", "F5"),
        ({"origin": "forwarded"}, "show", "F5"),
        ({"joins": False, "asserted": False}, "forse", "F5"),
    ],
)
@pytest.mark.parametrize("table", ["builtin", "bold"])
def test_no_table_lifts_a_fixed_row(table: str, change: dict[str, object], lane: str, fixed: str) -> None:
    lanes = tiers(BOLD) if table == "bold" else tiers((BUILTIN_ROOT / "tiers.toml").read_text())
    start = "bold" if table == "bold" else "act"
    got, bitten = clamp(lanes.lanes, start, dataclasses.replace(SURE, **change))
    assert (got, fixed in bitten) == (lane, True)
    assert lanes.lanes[got].replays is False


def test_a_closing_the_user_names_or_a_hard_link_is_not_held() -> None:
    lanes = load().tiers.lanes
    assert clamp(lanes, "act", dataclasses.replace(SURE, closes=True)) == ("act", ())
    owner = dataclasses.replace(SURE, closes=True, grade="structural", by_owner=True)
    assert clamp(lanes, "act", owner) == ("act", ())


def test_a_lane_that_already_satisfies_the_rows_is_kept() -> None:
    lanes = load().tiers.lanes
    assert clamp(lanes, "hold", dataclasses.replace(SURE, closes=True, instruction=True)) == ("hold", ())
    # with no storyline to show it on, a non-replaying event is shown apart, never on a card
    assert clamp(lanes, "show", dataclasses.replace(SURE, joins=False))[0] == "forse"
    assert clamp(lanes, "act", dataclasses.replace(SURE, joins=False))[0] == "act"


def test_a_fixed_row_names_itself_in_the_reason() -> None:
    sure_close = dataclasses.replace(SURE, closes=True, grade="structural")
    assert decide(load().tiers, sure_close) == ("show", "fixed_f1", ("F1",))
    both = dataclasses.replace(sure_close, instruction=True)
    assert decide(load().tiers, both) == ("show", "fixed_f1_f2", ("F1", "F2"))
