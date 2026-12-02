"""Generate core:3, the frozen core:2 superset extended with PixelMatrix."""
import copy
import runpy
from pathlib import Path

V2 = runpy.run_path(str(Path(__file__).resolve().parent / "gen_catalog_v2.py"))
CATALOG = copy.deepcopy(V2["CATALOG"])
CATALOG["$id"] = CATALOG["catalogId"] = "urn:pisa:a2ui:catalog:core:3"
CATALOG["title"] = "PISA core catalog, version 3"
CATALOG["description"] = "core:2 and PixelMatrix. " + V2["CATALOG"]["description"]

CATALOG["components"]["PixelMatrix"] = V2["comp"](
    "PixelMatrix",
    "A 76-column by 140-row pixel drawing. The origin is top left. Unlit cells are blank, "
    "overlapping runs use the highest brightness, and an empty list clears the matrix.",
    {
        "id": {"type": "string", "minLength": 1},
        "columns": {"type": "integer", "const": 76},
        "rows": {"type": "integer", "const": 140},
        "summary": {
            "type": "string", "minLength": 1, "maxLength": 240, "pattern": r"\S",
            "description": "Plain-language description of the drawing for accessibility and text fallback.",
        },
        "runs": {
            "type": "array", "maxItems": 256,
            "description": "Horizontal runs that light consecutive cells from (x, y). Each must satisfy x + length <= 76.",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["x", "y", "length", "brightness"],
                "properties": {
                    "x": {"type": "integer", "minimum": 0, "maximum": 75},
                    "y": {"type": "integer", "minimum": 0, "maximum": 139},
                    "length": {"type": "integer", "minimum": 1, "maximum": 76},
                    "brightness": {"type": "integer", "minimum": 1, "maximum": 3},
                },
            },
        },
    },
    ["id", "columns", "rows", "summary", "runs"],
    "summary",
)
CATALOG["components"]["PixelMatrix"]["additionalProperties"] = False
CATALOG["$defs"]["anyComponent"]["oneOf"].append({"$ref": "#/components/PixelMatrix"})
