"""Generate proposed core:4, the frozen core:2 superset extended with GlyphMatrix."""

import copy
import runpy
from pathlib import Path
from typing import Any

V2 = runpy.run_path(str(Path(__file__).resolve().parent / "gen_catalog_v2.py"))
CATALOG = copy.deepcopy(V2["CATALOG"])
CATALOG["$id"] = CATALOG["catalogId"] = "urn:pisa:a2ui:catalog:core:4"
CATALOG["title"] = "PISA core catalog, version 3"
CATALOG["description"] = "core:2 and GlyphMatrix. " + V2["CATALOG"]["description"]

COLUMNS = 120
ROWS = 216
SLOTS = COLUMNS * ROWS


def integer(minimum: int, maximum: int) -> dict[str, Any]:
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


def string(maximum: int, **properties: Any) -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": maximum, **properties}


def array(path: str, maximum: int = SLOTS, **properties: Any) -> dict[str, Any]:
    return {"type": "array", "maxItems": maximum, "items": {"$ref": f"#/$defs/{path}"}, **properties}


def obj(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": required, "properties": properties}


mark = {
    "x": integer(0, COLUMNS - 1),
    "y": integer(0, ROWS - 1),
    "brightness": {"type": "number", "minimum": 0, "maximum": 1},
    "scale": {"type": "number", "minimum": 0.25, "maximum": 4, "default": 1},
}
symbol = string(32, description="A single visible Unicode extended grapheme cluster.")
CATALOG["$defs"].update({
    "glyphRun": obj(["x", "y", "brightness", "text"], {
        **mark,
        "text": string(256, description="One grapheme per column; ASCII spaces advance without drawing."),
    }),
    "glyphCell": obj(["id", "x", "y", "brightness", "symbol"], {
        **mark,
        "id": string(64, pattern=r"\S", description="A stable motion tracking id, unique within a frame."),
        "symbol": symbol,
    }),
    "glyphBitmap": obj(["symbol", "bitmap"], {
        "symbol": symbol,
        "bitmap": {
            "type": "array", "minItems": 1, "maxItems": 12,
            "items": string(12, pattern=r"^[01]+$"),
            "description": "Rows of 0/1 slots, all with the same width.",
        },
    }),
    "glyphFrame": obj(["phase", "motion", "durationMs"], {
        "phase": {"type": "string", "enum": ["thinking", "forming", "ready"]},
        "motion": {"type": "string", "enum": ["step", "glide", "curve"]},
        "durationMs": integer(0, 5000),
        "holdMs": {**integer(0, 5000), "default": 0},
        "runs": array("glyphRun", default=[]),
        "cells": array("glyphCell", default=[]),
    }),
})
CATALOG["components"]["GlyphMatrix"] = V2["comp"](
    "GlyphMatrix",
    "A 120-column by 216-row native canvas with model-authored glyphs, timing and keyframes.",
    {
        "id": {"type": "string", "const": "root"},
        "columns": {"type": "integer", "const": COLUMNS},
        "rows": {"type": "integer", "const": ROWS},
        "summary": string(240, pattern=r"\S", description="Accessible description and text fallback."),
        "glyphs": array("glyphBitmap", default=[]),
        "background": array("glyphRun", default=[]),
        "frames": array("glyphFrame", 16, minItems=1),
    },
    ["id", "columns", "rows", "summary", "frames"],
    "summary",
)
CATALOG["components"]["GlyphMatrix"]["additionalProperties"] = False
CATALOG["$defs"]["anyComponent"]["oneOf"].append({"$ref": "#/components/GlyphMatrix"})
