"""The extraction call's retry note names the broken rule and its JSON path (not "not valid under any of
the given schemas"), and never echoes the model's value or any text of the item. A fake model answers."""

import copy
import json
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, RetryPromptPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pisa.catalog import load
from pisa.perception.live import extract
from pisa.perception.tools import prompt
from tests.gateway_env import run

RENDERED = prompt.render(load().graph)
COPIED = "zq-outside-words-9"  # stands for any text of the item the model may have copied
POINTER = {"segment": "s1"}
NODE = {
    "ref": "n1",
    "tool": "graph.create_node",
    "arguments": {"type": "org", "evidence": [POINTER], "reason": "r"},
}
EDGE = {
    "ref": "n2",
    "tool": "graph.create_edge",
    "arguments": {"from": "$n1", "to": "$n1", "type": "part_of", "evidence": [POINTER], "reason": "r"},
}
GOOD = {"plan": [NODE]}
MESSAGE = "marker: item-0123456789abcdef\n<item-0123456789abcdef>\n{}\n</item-0123456789abcdef>"
KILL = object()
A = "arguments"


def plan(step: dict[str, Any], *edits: tuple[tuple[str | int, ...], Any]) -> Any:
    """`{"plan": [step]}` with each (path, value) set inside the step; a value of KILL removes the key."""
    out = {"plan": [copy.deepcopy(step)]}
    for path, value in edits:
        node: Any = out["plan"][0]
        for key in path[:-1]:
            node = node[key]
        if value is KILL:
            del node[path[-1]]
        else:
            node[path[-1]] = value
    return out


# (reply, the path the note must name, the rule it must name)
CASES: dict[str, tuple[Any, str, str]] = {
    "a tool that is no tool": (plan(NODE, (("tool",), COPIED)), "plan/0/tool", "is not one of"),
    "a read tool in an extraction plan": (
        plan(NODE, (("tool",), "graph.search")),
        "plan/0/tool",
        "is not one of",
    ),
    "no tool": (plan(NODE, (("tool",), KILL)), "plan/0/tool", "is not one of"),
    "a step that is not an object": ({"plan": [COPIED]}, "plan/0", "is not of type 'object'"),
    "an extra property on the step": (plan(NODE, (("extra",), COPIED)), "plan/0", "extra"),
    "an extra argument": (plan(NODE, ((A, "extra"), COPIED)), "plan/0/arguments", "extra"),
    "a missing required argument": (
        plan(NODE, ((A, "reason"), KILL)),
        "plan/0/arguments",
        "'reason' is a required",
    ),
    "a ref that is not n and a number": (
        plan(NODE, (("ref",), COPIED)),
        "plan/0/ref",
        "does not match the pattern",
    ),
    "a segment that is not a segment id": (
        plan(NODE, ((A, "evidence", 0, "segment"), COPIED)),
        "plan/0/arguments/evidence/0/segment",
        "is not a segment id: give the segment's own id, like s3, never a sentence or word id",
    ),
    "a word id that is not a word id": (
        plan(NODE, ((A, "evidence", 0, "from"), COPIED)),
        "plan/0/arguments/evidence/0/from",
        "is not a word id: give three parts, segment, sentence and word, like s3.2.1",
    ),
    "a description id that is not one": (
        plan(NODE, ((A, "evidence", 0, "description"), COPIED)),
        "plan/0/arguments/evidence/0/description",
        "does not match the pattern ^d[0-9]+$",
    ),
    "a slot that is not one of the slots": (
        plan(NODE, ((A, "evidence", 0, "slot"), COPIED)),
        "plan/0/arguments/evidence/0/slot",
        "is not one of",
    ),
    "a reason over 200 characters": (
        plan(NODE, ((A, "reason"), COPIED * 30)),
        "plan/0/arguments/reason",
        "200",
    ),
    "a label over 40 characters": (plan(EDGE, ((A, "label"), COPIED * 5)), "plan/0/arguments/label", "40"),
    "more than 6 evidence pointers": (
        plan(NODE, ((A, "evidence"), [POINTER] * 7)),
        "plan/0/arguments/evidence",
        "6",
    ),
    "no evidence pointer": (plan(NODE, ((A, "evidence"), [])), "plan/0/arguments/evidence", "1"),
    "more than 8 facets": (
        plan(NODE, ((A, "facets"), [{"name": "n", "value": POINTER}] * 9)),
        "plan/0/arguments/facets",
        "8",
    ),
    "a facet with no value": (
        plan(NODE, ((A, "facets"), [{"name": "n"}])),
        "plan/0/arguments/facets/0",
        "'value' is a required",
    ),
    "a reason that is not text": (
        plan(NODE, ((A, "reason"), 5)),
        "plan/0/arguments/reason",
        "is not of type 'string'",
    ),
    "a plan that is not a list": ({"plan": COPIED}, "plan", "is not of type 'array'"),
    "no plan": ({}, "the top", "'plan' is a required"),
}


class Recorder:
    """A fake model: first answers `first`, then a plan that fits; it keeps the retry notes it got."""

    def __init__(self, first: Any) -> None:
        self.first = first
        self.notes: list[str] = []

    def model(self) -> FunctionModel:
        return FunctionModel(self._answer, model_name="fake-plan")

    def _answer(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for m in messages:
            for p in getattr(m, "parts", ()):
                if isinstance(p, RetryPromptPart):
                    self.notes.append(p.model_response())
        reply = self.first if not self.notes else GOOD
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, json.dumps(reply))])


def note_for(reply: Any) -> str:
    rec = Recorder(reply)
    run(lambda: extract.read(rec.model(), RENDERED, MESSAGE))
    assert rec.notes, "the reply was accepted"
    return rec.notes[0]


@pytest.mark.parametrize("name", list(CASES))
def test_the_retry_note_names_the_broken_rule_and_its_path(name: str) -> None:
    reply, path, rule = CASES[name]
    note = note_for(reply)
    assert f"at {path}:" in note, note
    assert rule in note, note
    assert "not valid under any of the given schemas" not in note


@pytest.mark.parametrize("name", list(CASES))
def test_the_retry_note_never_echoes_the_models_value(name: str) -> None:
    assert COPIED not in note_for(CASES[name][0])


def test_there_are_at_least_sixteen_kinds() -> None:
    assert len(CASES) >= 16


def test_the_note_is_short() -> None:
    for reply, _, _ in CASES.values():
        assert len(note_for(reply)) <= extract.RETRY_NOTE_CHARS


@pytest.mark.parametrize(
    "key", ["k" * 41, "has space", "caf\u00e9", "zq-outside words", "tab\there", "a/b'c"]
)
def test_an_unexpected_key_outside_the_bound_is_not_named(key: str) -> None:
    for step, path in (
        (plan(NODE, ((key,), COPIED)), "plan/0"),
        (plan(NODE, ((A, key), COPIED)), "plan/0/arguments"),
    ):
        note = note_for(step)
        assert f"at {path}: an unexpected property" in note, note
        assert key not in note and COPIED not in note, note
        assert "an unexpected property'" not in note


def test_an_unexpected_key_inside_the_bound_is_named() -> None:
    for key in ("extra", "k" * 40, "a.b-c_9"):
        assert f"'{key}'" in note_for(plan(NODE, ((key,), COPIED)))


def test_a_good_key_is_named_and_a_bad_one_beside_it_is_not() -> None:
    step = plan(NODE, (("extra",), COPIED), (("zq-outside words",), COPIED))
    note = note_for(step)
    assert "'extra'" in note and "zq-outside" not in note


# -- the note names every place that breaks the schema, up to six (F2) ---------------------------------------


def bad_steps(n: int) -> Any:
    """`n` steps, each with a segment id that is a sentence id and a `to` that is one too."""
    steps = []
    for i in range(n):
        step = copy.deepcopy(NODE)
        step["ref"] = f"n{i + 1}"
        step["arguments"]["evidence"] = [{"segment": "s1.2", "to": "s1.2"}]
        steps.append(step)
    return {"plan": steps}


def test_a_single_error_keeps_its_one_place_form() -> None:
    note = note_for(plan(NODE, ((A, "reason"), 5)))
    assert note.startswith(
        "The answer does not fit the schema at plan/0/arguments/reason: is not of type 'string'\n"
    )  # then the library's "Fix the errors and try again."


def test_two_bad_steps_give_both_paths_in_one_note() -> None:
    answer = {"plan": [copy.deepcopy(NODE), copy.deepcopy(NODE)]}
    answer["plan"][0]["arguments"]["evidence"] = [{"segment": COPIED}]
    answer["plan"][1]["ref"] = "n2"
    answer["plan"][1]["arguments"]["reason"] = 5
    note = note_for(answer)
    assert note.startswith("The answer does not fit the schema in 2 places: ")
    assert "plan/0/arguments/evidence/0/segment: is not a segment id" in note
    assert "plan/1/arguments/reason: is not of type 'string'" in note
    assert COPIED not in note


def test_several_errors_of_one_step_are_all_named() -> None:
    note = note_for(plan(NODE, ((A, "evidence", 0, "segment"), COPIED), ((A, "reason"), 5)))
    assert "in 2 places" in note and "evidence/0/segment" in note and "arguments/reason" in note


def test_the_note_names_at_most_six_places_and_fits_its_budget() -> None:
    note = note_for(bad_steps(9))
    assert "in 6 places" in note and note.count("is not a segment id") + note.count("is not a word id") == 6
    assert len(note) <= extract.RETRY_NOTE_CHARS


def test_the_longest_six_place_note_fits_the_budget() -> None:
    answer = bad_steps(11)  # paths as long as a plan's: plan/10/arguments/evidence/0/segment
    for step in answer["plan"]:
        step["arguments"]["evidence"] = [{"segment": COPIED}] * 6
    note = note_for(answer)
    assert note.count(" is not a ") == 6 and len(note) <= extract.RETRY_NOTE_CHARS


def test_no_note_holds_a_doubled_backslash() -> None:
    notes = [note_for(reply) for reply, _, _ in CASES.values()] + [note_for(bad_steps(3))]
    assert all("\\\\" not in n for n in notes)
    answer = plan(NODE, ((A, "evidence", 0, "description"), COPIED))
    assert "\\" not in note_for(answer) and "^d[0-9]+$" in note_for(answer)


def test_a_pattern_is_given_as_a_plain_string_with_its_backslashes_once() -> None:
    import jsonschema

    schema = {"type": "string", "pattern": "^a\\.b$"}
    (error,) = jsonschema.Draft202012Validator(schema).iter_errors("zzz")
    assert extract.said(error, ("x",)) == "does not match the pattern ^a\\.b$"
