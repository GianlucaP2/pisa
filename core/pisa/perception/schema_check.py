"""A small JSON Schema (draft 2020-12) checker for the keywords the observation schema and the model tools'
schemas (`pisa.perception.tools`) use, and no others.

It exists because the product image carries no JSON Schema library. It reports codes and pointers, never a
value of the instance: the instance is outside text. A keyword it does not know raises `ValueError`, so a
schema edit that outgrows it fails loudly (a test compares it with the reference library on every fixture).

Pointers: a missing required property is reported at the pointer of the missing property (a name from the
schema); an unknown property is reported at its parent object (its name is the instance's own).
Codes: `schema_type`, `schema_const`, `schema_enum`, `schema_pattern`, `schema_format`, `schema_min_length`,
`schema_max_length`, `schema_minimum`, `schema_maximum`, `schema_min_items`, `schema_max_items`,
`schema_required`, `schema_additional`, `schema_one_of`.

`supported(schema)` walks a whole schema and raises `ValueError` on the first keyword, type or format the
checker does not know, so a schema is refused when it is loaded, not when an instance first reaches the
branch.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date, time
from typing import Any

_ANNOTATIONS = frozenset({"$schema", "$id", "title", "$defs", "description", "default"})
_KNOWN = _ANNOTATIONS | {
    "type",
    "const",
    "enum",
    "pattern",
    "format",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "$ref",
    "oneOf",
    "allOf",
    "if",
    "then",
}
_DATE_TIME = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:[Zz]|[+-](\d{2}):(\d{2}))$"
)
_URI_REF_BAD = re.compile(r"[\s<>\"{}|\\^`\x00-\x1f\x7f]")

type Found = list[tuple[str, str]]


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _is_date_time(value: str) -> bool:
    m = _DATE_TIME.match(value)
    if not m:
        return False
    year, month, day, hour, minute, second = (int(g) for g in m.groups()[:6])
    try:
        date(year, month, day)
        time(hour, minute, min(second, 59))
    except ValueError:
        return False
    return second <= 60 and (m.group(7) is None or (int(m.group(7)) < 24 and int(m.group(8)) < 60))


def _format_ok(name: str, value: str) -> bool:
    if name == "date-time":
        return _is_date_time(value)
    if name == "uri-reference":
        return not _URI_REF_BAD.search(value)
    raise ValueError(f"unsupported format {name}")


def _is_type(name: str, value: Any) -> bool:
    if name == "object":
        return isinstance(value, Mapping)
    if name == "array":
        return isinstance(value, Sequence) and not isinstance(value, str | bytes)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer()
        )
    if name == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    raise ValueError(f"unsupported type {name}")


def _same(a: Any, b: Any) -> bool:
    """JSON equality: `True` is not `1`."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b


def check(schema: Mapping[str, Any], instance: Any) -> Found:
    """Every (code, pointer) at which `instance` breaks `schema`; an empty list when it conforms."""
    found: Found = []
    _walk(schema, schema, instance, "", found)
    return found


_TYPES = frozenset({"object", "array", "string", "boolean", "integer", "number"})
_FORMATS = frozenset({"date-time", "uri-reference"})
_SUBSCHEMA = ("items", "if", "then")
_SUBSCHEMAS = ("oneOf", "allOf")


def supported(schema: Mapping[str, Any], root: Mapping[str, Any] | None = None) -> None:
    """Raise `ValueError` unless every keyword, type and format in `schema` (and its `$defs`) is one `check`
    knows and every `$ref` resolves."""
    root = schema if root is None else root
    if not isinstance(schema, Mapping):
        raise ValueError("schema not an object")
    unknown = schema.keys() - _KNOWN
    if unknown:
        raise ValueError(f"unsupported keyword {sorted(unknown)[0]}")
    if "type" in schema and schema["type"] not in _TYPES:
        raise ValueError(f"unsupported type {schema['type']}")
    if "format" in schema and schema["format"] not in _FORMATS:
        raise ValueError(f"unsupported format {schema['format']}")
    if "$ref" in schema:
        _resolve(root, schema["$ref"])
    for key in _SUBSCHEMA:
        if key in schema:
            supported(schema[key], root)
    for key in _SUBSCHEMAS:
        for sub in schema.get(key, ()):
            supported(sub, root)
    for sub in schema.get("properties", {}).values():
        supported(sub, root)
    if isinstance(schema.get("additionalProperties"), Mapping):
        raise ValueError("unsupported keyword additionalProperties (a schema)")
    for sub in schema.get("$defs", {}).values():
        supported(sub, root)


def _resolve(root: Mapping[str, Any], ref: str) -> Mapping[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError("unsupported $ref")
    node: Any = root
    for token in ref[2:].split("/"):
        node = node[token.replace("~1", "/").replace("~0", "~")]
    return node


def _walk(root: Mapping[str, Any], schema: Mapping[str, Any], inst: Any, ptr: str, found: Found) -> None:
    unknown = schema.keys() - _KNOWN
    if unknown:
        raise ValueError(f"unsupported keyword {sorted(unknown)[0]}")
    if "$ref" in schema:
        _walk(root, _resolve(root, schema["$ref"]), inst, ptr, found)
    if "type" in schema and not _is_type(schema["type"], inst):
        found.append(("schema_type", ptr))
        return
    if "const" in schema and not _same(schema["const"], inst):
        found.append(("schema_const", ptr))
    if "enum" in schema and not any(_same(v, inst) for v in schema["enum"]):
        found.append(("schema_enum", ptr))
    if isinstance(inst, str):
        if "pattern" in schema and not re.search(schema["pattern"], inst):
            found.append(("schema_pattern", ptr))
        if "format" in schema and not _format_ok(schema["format"], inst):
            found.append(("schema_format", ptr))
        if "minLength" in schema and len(inst) < schema["minLength"]:
            found.append(("schema_min_length", ptr))
        if "maxLength" in schema and len(inst) > schema["maxLength"]:
            found.append(("schema_max_length", ptr))
    if isinstance(inst, int | float) and not isinstance(inst, bool):
        if "minimum" in schema and inst < schema["minimum"]:
            found.append(("schema_minimum", ptr))
        if "maximum" in schema and inst > schema["maximum"]:
            found.append(("schema_maximum", ptr))
    if isinstance(inst, Mapping):
        _object(root, schema, inst, ptr, found)
    elif isinstance(inst, list):
        if "minItems" in schema and len(inst) < schema["minItems"]:
            found.append(("schema_min_items", ptr))
        if "maxItems" in schema and len(inst) > schema["maxItems"]:
            found.append(("schema_max_items", ptr))
        if "items" in schema:
            for i, item in enumerate(inst):
                _walk(root, schema["items"], item, f"{ptr}/{i}", found)
    for sub in schema.get("allOf", ()):
        _walk(root, sub, inst, ptr, found)
    if "if" in schema:
        trial: Found = []
        _walk(root, schema["if"], inst, ptr, trial)
        if not trial and "then" in schema:
            _walk(root, schema["then"], inst, ptr, found)
    if "oneOf" in schema:
        matches = 0
        for sub in schema["oneOf"]:
            trial = []
            _walk(root, sub, inst, ptr, trial)
            matches += not trial
        if matches != 1:
            found.append(("schema_one_of", ptr))


def _object(
    root: Mapping[str, Any], schema: Mapping[str, Any], inst: Mapping[str, Any], ptr: str, found: Found
) -> None:
    props: Mapping[str, Any] = schema.get("properties", {})
    for name in schema.get("required", ()):
        if name not in inst:
            found.append(("schema_required", f"{ptr}/{_escape(name)}"))
    for key, value in inst.items():
        if key in props:
            _walk(root, props[key], value, f"{ptr}/{_escape(key)}", found)
    if schema.get("additionalProperties") is False and inst.keys() - props.keys():
        found.append(("schema_additional", ptr))
