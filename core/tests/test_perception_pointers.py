"""F1, the strict pointer normaliser (`pisa.perception.tools.pointers`) and its place in
`extract.read`: a sentence or word id given where a segment id goes, or a sentence id where a word
id goes, is rewritten only when it has exactly one meaning in what the call showed. Anything else is
left for the schema, the plan checks and the retry as before. A fake model answers; no counts of ids
are logged, only shapes."""

import copy
import json
from typing import Any

import jsonschema
import pytest
from structlog.testing import capture_logs

from pisa.catalog import load
from pisa.perception.live import extract
from pisa.perception.tools import plan as planmod
from pisa.perception.tools import pointers, prompt, words
from pisa.perception.tools.plan import Context, Shown
from tests.gateway_env import run
from tests.test_perception_live_notes import scripted
from tests.test_perception_live_retry_note import MESSAGE

CATALOG = load()
RENDERED = prompt.render(CATALOG.graph)
TEXT = "Hello there. We ship it today, yes."  # s3: sentence 1 has 3 words, sentence 2 has 6
SPLIT = words.split(TEXT)


def shown(origin: str = "new", split: Any = SPLIT) -> Shown:
    return Shown(local=True, author="counterpart", origin=origin, trust="unknown", words=split)


def context(**segments: Shown) -> Context:
    return Context(segments=segments)


CTX = context(s3=shown(), s4=shown("quoted"), s5=Shown(True, "counterpart", "new", "unknown"))


def step(*pointers_: dict[str, Any]) -> dict[str, Any]:
    return {
        "plan": [
            {
                "ref": "n1",
                "tool": "graph.create_node",
                "arguments": {"type": "org", "evidence": list(pointers_), "reason": "r"},
            }
        ]
    }


def evidence(out: Any) -> list[dict[str, Any]]:
    return out["plan"][0]["arguments"]["evidence"]


S2 = len(SPLIT[1])  # words of the second sentence

# (name, given pointer, the pointer it becomes, shapes counted)
REWRITES = [
    (
        "a sentence id as the segment, with words of that segment",
        {"segment": "s3.2", "from": "s3.2.1", "to": f"s3.2.{S2}"},
        {"segment": "s3", "from": "s3.2.1", "to": f"s3.2.{S2}"},
        {"segment_from_sentence": 1},
    ),
    (
        "a word id as the segment, with words of that segment",
        {"segment": "s3.2.4", "from": "s3.2.1", "to": "s3.2.4"},
        {"segment": "s3", "from": "s3.2.1", "to": "s3.2.4"},
        {"segment_from_word": 1},
    ),
    (
        "from as a sentence id",
        {"segment": "s3", "from": "s3.2", "to": "s3.2.4"},
        {"segment": "s3", "from": "s3.2.1", "to": "s3.2.4"},
        {"from_sentence": 1},
    ),
    (
        "to as a sentence id: its last word",
        {"segment": "s3", "from": "s3.1.1", "to": "s3.2"},
        {"segment": "s3", "from": "s3.1.1", "to": f"s3.2.{S2}"},
        {"to_sentence": 1},
    ),
    (
        "from and to as sentence ids",
        {"segment": "s3", "from": "s3.1", "to": "s3.2"},
        {"segment": "s3", "from": "s3.1.1", "to": f"s3.2.{S2}"},
        {"from_sentence": 1, "to_sentence": 1},
    ),
    (
        "a sentence id alone: its whole span",
        {"segment": "s3.2"},
        {"segment": "s3", "from": "s3.2.1", "to": f"s3.2.{S2}"},
        {"sentence_only": 1},
    ),
    (
        "a sentence id as the segment and sentence ids as from and to",
        {"segment": "s3.2", "from": "s3.2", "to": "s3.2"},
        {"segment": "s3", "from": "s3.2.1", "to": f"s3.2.{S2}"},
        {"segment_from_sentence": 1, "from_sentence": 1, "to_sentence": 1},
    ),
]


@pytest.mark.parametrize(("name", "given", "becomes", "shapes"), REWRITES, ids=[r[0] for r in REWRITES])
def test_each_shape_is_rewritten_to_its_one_meaning(
    name: str, given: dict[str, Any], becomes: dict[str, Any], shapes: dict[str, int]
) -> None:
    out, counts = pointers.normalise(step(given), CTX.segments)
    assert evidence(out) == [becomes] and dict(counts) == shapes


@pytest.mark.parametrize(("name", "given", "becomes", "shapes"), REWRITES, ids=[r[0] for r in REWRITES])
def test_a_rewritten_answer_passes_the_schema_and_the_plan_checks(
    name: str, given: dict[str, Any], becomes: dict[str, Any], shapes: dict[str, int]
) -> None:
    out, _ = pointers.normalise(step(given), CTX.segments)
    assert extract.retry_note(RENDERED.schema, jsonschema.Draft202012Validator(RENDERED.schema), out) is None
    checked = planmod.validate(planmod.steps_of(out), CATALOG.graph, CTX)
    assert all(not s.refusals for s in checked.steps)


@pytest.mark.parametrize(("name", "given", "becomes", "shapes"), REWRITES, ids=[r[0] for r in REWRITES])
def test_through_read_a_shape_is_taken_with_one_request_and_no_note(
    name: str, given: dict[str, Any], becomes: dict[str, Any], shapes: dict[str, int]
) -> None:
    notes: list[str] = []
    output, usage = run(lambda: extract.read(scripted(step(given)), RENDERED, MESSAGE, CTX, notes))
    assert usage.requests == 1 and notes == [] and evidence(output) == [becomes]


def test_the_input_is_not_changed_and_a_good_pointer_is_left_alone() -> None:
    good = step({"segment": "s3", "from": "s3.1.1", "to": "s3.2.2"})
    before = copy.deepcopy(good)
    out, counts = pointers.normalise(good, CTX.segments)
    assert out == before and good == before and not counts


NEVER = [
    ("a segment that is not shown", {"segment": "s9.1"}),
    ("a sentence out of range", {"segment": "s3.7"}),
    ("a word out of range", {"segment": "s3.2.99", "from": "s3.2.1", "to": "s3.2.2"}),
    ("a sentence of 0", {"segment": "s3.0"}),
    ("from a sentence out of range", {"segment": "s3", "from": "s3.7", "to": "s3.2.2"}),
    ("to a sentence out of range", {"segment": "s3", "from": "s3.1.1", "to": "s3.9"}),
    ("from a sentence of another segment", {"segment": "s3", "from": "s4.1", "to": "s3.2.2"}),
    ("words of another segment than the sentence id's", {"segment": "s3.2", "from": "s4.1.1"}),
    ("a segment with no words shown", {"segment": "s5.1"}),
    ("a word id alone", {"segment": "s3.2.4"}),
    ("a leading zero", {"segment": "s3.02"}),
    ("a capital", {"segment": "S3.2"}),
    ("a space", {"segment": "s3.2 "}),
    ("a number that is not an id", {"segment": 3}),
]


@pytest.mark.parametrize(("name", "given"), NEVER, ids=[n[0] for n in NEVER])
def test_what_is_not_shown_or_out_of_range_or_ambiguous_is_never_rewritten(
    name: str, given: dict[str, Any]
) -> None:
    out, counts = pointers.normalise(step(given), CTX.segments)
    assert out == step(given) and not counts


def test_one_unfixable_pointer_leaves_the_fixable_ones_beside_it_fixed_and_the_answer_still_retries() -> None:
    notes: list[str] = []
    answer = step({"segment": "s3.2"}, {"segment": "s9.1"})
    out, _ = pointers.normalise(answer, CTX.segments)
    assert evidence(out)[0]["segment"] == "s3" and evidence(out)[1] == {"segment": "s9.1"}
    with pytest.raises(extract.Unreadable):
        run(lambda: extract.read(scripted(answer), RENDERED, MESSAGE, CTX, notes))
    assert len(notes) == 2 and "arguments/evidence/" in notes[0]  # an error of the answer as given


def test_the_note_describes_the_answer_as_given_when_the_rewrite_still_does_not_fit_the_schema() -> None:
    answer = step({"segment": "s3.2"})
    answer["plan"][0]["arguments"]["reason"] = 5  # a different error: the rewrite is of no help
    notes: list[str] = []
    with pytest.raises(extract.Unreadable):
        run(lambda: extract.read(scripted(answer), RENDERED, MESSAGE, CTX, notes))
    assert "arguments/reason" in notes[0]


def test_without_a_context_nothing_is_rewritten() -> None:
    notes: list[str] = []
    with pytest.raises(extract.Unreadable):
        run(lambda: extract.read(scripted(step({"segment": "s3.2"})), RENDERED, MESSAGE, notes=notes))
    assert len(notes) == 2


def test_a_quoted_segment_rule_still_holds_after_a_rewrite() -> None:
    out, counts = pointers.normalise(step({"segment": "s4.2"}), CTX.segments)
    assert evidence(out) == [{"segment": "s4", "from": "s4.2.1", "to": f"s4.2.{S2}"}] and counts
    checked = planmod.validate(planmod.steps_of(out), CATALOG.graph, CTX)
    assert [r.code for s in checked.steps for r in s.refusals] != []  # a quoted segment supports no node


def test_a_rewrite_never_moves_a_pointer_to_another_segment() -> None:
    out, _ = pointers.normalise(step({"segment": "s3.2", "from": "s3.1", "to": "s3.2"}), CTX.segments)
    assert {p["segment"] for p in evidence(out)} == {"s3"}


def test_pointers_in_facets_are_normalised_too() -> None:
    answer = step({"segment": "s3"})
    answer["plan"][0]["arguments"]["facets"] = [{"name": "name", "value": {"segment": "s3.1"}}]
    out, counts = pointers.normalise(answer, CTX.segments)
    assert out["plan"][0]["arguments"]["facets"][0]["value"]["segment"] == "s3" and dict(counts) == {
        "sentence_only": 1
    }


def test_the_log_carries_shapes_and_counts_only() -> None:
    answer = step({"segment": "s3.2"}, {"segment": "s3.1"}, {"segment": "s3", "from": "s3.2", "to": "s3.2.3"})
    with capture_logs() as logs:
        run(lambda: extract.read(scripted(answer), RENDERED, MESSAGE, context=CTX))
    rows = [e for e in logs if e["event"] == "pointer_normalised"]
    assert {(e["shape"], e["n"]) for e in rows} == {("sentence_only", 2), ("from_sentence", 1)}
    for e in rows:
        assert set(e) <= {"event", "log_level", "shape", "n"}
    assert "s3" not in json.dumps(logs)
