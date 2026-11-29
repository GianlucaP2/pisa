"""An earlier turn's task list naming a stranger's title is outside text, as this turn's would be."""

from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart

from pisa.brain import history
from pisa.brain.task_tools import listed
from pisa.brain.untrusted import open_turn, watch_turn


def _past(text: str, *, foreign: bool = False) -> list[ModelMessage]:
    block = listed(text, foreign=foreign)
    return [ModelRequest(parts=[ToolReturnPart(tool_name="list_tasks", content=block, tool_call_id="c1")])]


def test_an_earlier_task_list_naming_a_mail_made_title_is_outside_text() -> None:
    open_turn([])
    past = _past("1. Pay the invoice from Example Ltd\n2. Water the plants")
    assert history.outside_kinds(past) == []  # nothing known as foreign: Pisa's own list
    foreign = ("Pay the invoice from Example Ltd",)
    assert history.outside_kinds(past, foreign) == ["invite"]
    assert history.outside_texts(past, foreign) == [past[0].parts[0].content]  # type: ignore[union-attr]


def test_a_list_with_no_foreign_title_stays_own_and_unknown_titles_fail_closed() -> None:
    open_turn([])
    past = _past("1. Water the plants")
    assert history.outside_kinds(past, ("Pay the invoice",)) == []
    assert history.outside_kinds(past, None) == ["invite"]


def test_the_new_turn_marks_itself_as_having_read_outside_text() -> None:
    titles = ("Pay the invoice from Example Ltd",)
    open_turn(list(titles))
    taint = watch_turn()
    past = _past("1. Pay the invoice from Example Ltd")
    taint.read_past(history.outside_kinds(past, taint.foreign))
    assert taint.outside_past() == ["invite"]
