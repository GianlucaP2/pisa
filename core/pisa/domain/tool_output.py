"""The two shapes a tool's text takes, as JSON Schemas (a tool's `output=`). Pure data.

- `TEXT`: prose, for the model to read or say. Whether it is Pisa's own or outside text is the tool's
  `own` and `outside` fields, not a mark in the schema.
- `RESULT`: a write's result, the JSON line `pisa.domain.results` builds (`done`, `needs_yes`,
  `error`); the line may sit inside a data block, after the tool's words.

Neither reaches the model's tool definitions: they are for the MCP listing and the sandbox's typed stubs.
"""

from types import MappingProxyType

TEXT = MappingProxyType({"type": "string"})

RESULT = MappingProxyType({
    "type": "object",
    "properties": {
        "status": {"enum": ["done", "needs_yes", "error"]},
        "id": {"type": "string"},
        "receipt": {"type": "string"},
        "stored": {"type": "object"},
        "undo": {"type": "string"},
        "reason": {"type": "string"},
        "ask": {"type": "string"},
        "feedback": {"type": "string"},
        "verified": {"type": "boolean"},
    },
    "required": ["status", "receipt"],
    "additionalProperties": False,
})  # fmt: skip
