"""A keyword guard for the plan schema (E1's 0.1.14 note on `extract.py`'s retry note).

The retry note quotes the broken rule and a path, never a value of the answer. That holds because the plan
schema is flat in two ways the note's key check relies on: the only `oneOf` is the plan step's (the one
`_branch_error` unpacks), and no object is a map, so a path never carries a key the model chose.
`additionalProperties` as a schema, `patternProperties`, `unevaluatedProperties` or a second `oneOf` would let
the answer's own words into a path or a message. This fails if the rendered plan schema ever gains one."""

from typing import Any

from pisa.catalog import load
from pisa.perception.tools import prompt

STEP_ONE_OF = "properties/plan/items/oneOf"
MAP_KEYWORDS = ("patternProperties", "unevaluatedProperties", "propertyNames")
NAME_MAPS = ("properties", "$defs", "definitions")  # their keys are names, not keywords


def offences(schema: Any) -> list[str]:
    out: list[str] = []

    def walk(node: Any, path: tuple[str, ...]) -> None:
        if isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, (*path, str(i)))
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            here = (*path, key)
            if path and path[-1] in NAME_MAPS:  # `key` is a property name: look inside its schema only
                walk(value, here)
                continue
            where = "/".join(here)
            if key == "oneOf" and "/".join(path) != STEP_ONE_OF.rsplit("/", 1)[0]:
                out.append(f"{where}: a oneOf other than the plan step's")
            elif key == "additionalProperties" and value is not False:
                out.append(f"{where}: additionalProperties is not false (a map)")
            elif key in MAP_KEYWORDS:
                out.append(f"{where}: {key}")
            walk(value, here)

    walk(schema, ())
    return out


def test_the_rendered_plan_schema_has_no_nested_one_of_and_no_map_properties() -> None:
    schema = prompt.render(load().graph).schema
    assert "oneOf" in str(schema["properties"]["plan"]["items"])  # the step's oneOf is there: not vacuous
    assert offences(schema) == []


def test_the_guard_fails_a_nested_one_of() -> None:
    schema = prompt.render(load().graph).schema
    nested = schema["properties"]["plan"]["items"]["oneOf"][0]["properties"]["arguments"]
    nested["oneOf"] = [{"type": "string"}, {"type": "integer"}]
    assert offences(schema) == [
        "properties/plan/items/oneOf/0/properties/arguments/oneOf: a oneOf other than the plan step's"
    ]


def test_the_guard_fails_pattern_properties_and_a_map() -> None:
    schema = prompt.render(load().graph).schema
    args = schema["properties"]["plan"]["items"]["oneOf"][1]["properties"]["arguments"]
    args["patternProperties"] = {"^x": {"type": "string"}}
    args["additionalProperties"] = {"type": "string"}
    found = offences(schema)
    assert any("patternProperties" in f for f in found)
    assert any("additionalProperties is not false" in f for f in found)
    assert len(found) == 2
