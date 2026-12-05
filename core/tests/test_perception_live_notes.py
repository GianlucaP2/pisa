"""Every retry note is kept (F0): `read` appends each note it sends to the list it is given, `Unreadable`
carries them, `call` returns them on `Plan`, and `note_classes` sorts them (rule + last name of the path). A
note holds a path and a rule only, never the item's words or the model's value. A fake model answers."""

import json
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.catalog import load
from pisa.perception.live import extract
from pisa.perception.tools import prompt
from tests.gateway_env import run
from tests.test_perception_live_retry_note import COPIED, GOOD, MESSAGE, NODE, A, plan

RENDERED = prompt.render(load().graph)
BAD = plan(NODE, ((A, "evidence", 0, "segment"), COPIED))  # segment is not a segment id
WORSE = plan(NODE, ((A, "reason"), 5))  # reason is not a string


def scripted(*replies: Any) -> FunctionModel:
    """A fake model that gives `replies` in order (the last one again, if asked more)."""
    seen = {"n": 0}

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        reply = replies[min(seen["n"], len(replies) - 1)]
        seen["n"] += 1
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, json.dumps(reply))])

    return FunctionModel(answer, model_name="fake-plan")


def test_a_good_answer_sends_no_note() -> None:
    notes: list[str] = []
    run(lambda: extract.read(scripted(GOOD), RENDERED, MESSAGE, notes=notes))
    assert notes == []


def test_bad_then_good_keeps_the_one_note() -> None:
    notes: list[str] = []
    output, usage = run(lambda: extract.read(scripted(BAD, GOOD), RENDERED, MESSAGE, notes=notes))
    assert output == GOOD and usage.requests == 2
    assert len(notes) == 1 and "at plan/0/arguments/evidence/0/segment: is not a segment id" in notes[0]


def test_bad_twice_keeps_both_notes_on_unreadable_and_in_the_list() -> None:
    notes: list[str] = []
    with pytest.raises(extract.Unreadable) as info:
        run(lambda: extract.read(scripted(BAD, WORSE), RENDERED, MESSAGE, notes=notes))
    assert len(notes) == 2
    assert info.value.notes == notes
    assert "evidence/0/segment" in notes[0] and "plan/0/arguments/reason" in notes[1]
    assert "is not of type 'string'" in notes[1]


def test_unreadable_carries_its_notes_without_a_list_given() -> None:
    with pytest.raises(extract.Unreadable) as info:
        run(lambda: extract.read(scripted(BAD), RENDERED, MESSAGE))
    assert len(info.value.notes) == 2


def test_notes_hold_paths_and_rules_never_the_items_words_or_the_models_value() -> None:
    notes: list[str] = []
    with pytest.raises(extract.Unreadable):
        run(lambda: extract.read(scripted(BAD), RENDERED, MESSAGE, notes=notes))
    assert notes and all(COPIED not in n and len(n) <= extract.RETRY_NOTE_CHARS for n in notes)


@pytest.mark.parametrize(
    ("note", "classes"),
    [
        (
            "The answer does not fit the schema at plan/3/arguments/evidence/1/to: "
            "is not a word id: give three parts, segment, sentence and word, like s3.2.1",
            ["is not a word id|to"],
        ),
        (
            "The answer does not fit the schema at plan/0/ref: does not match the pattern ^n[0-9]+$",
            ["does not match the pattern|ref"],
        ),
        (
            "The answer does not fit the schema at plan/0/arguments/evidence: has more than 6 items",
            ["has more than items|evidence"],
        ),
        (
            "The answer does not fit the schema at plan/2/tool: is not one of ['a', 'b']",
            ["is not one of|tool"],
        ),
        (
            "The answer does not fit the schema at plan/0: 'extra' is an unexpected property",
            ["is an unexpected property|plan"],
        ),
        (
            "The answer does not fit the schema at the top: 'plan' is a required property",
            ["is a required property|the top"],
        ),
        (
            "The answer does not fit the schema in 2 places: plan/0/arguments/evidence/0/segment: "
            "is not a segment id: give the segment's own id, like s3, never a sentence or word id; "
            "plan/3/arguments/reason: is not of type 'string'",
            ["is not a segment id|segment", "is not of type|reason"],
        ),
    ],
)
def test_the_class_of_each_place_is_its_rule_and_the_last_name_of_its_path(
    note: str, classes: list[str]
) -> None:
    assert extract.note_classes(note) == classes
