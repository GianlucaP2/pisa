"""The catalog of the deferred tools, in the cached prefix (D-184 §7).

Nothing offers a tool for a word the user said, so the model needs to know what exists: one line per
deferred tool, `name: its first sentence`, the whole line at most `LINE_MAX` characters, in the registry's
order (`pisa.domain.tools`). It is built once, from the tools the agent has and their own descriptions, and it
is the same bytes on every turn, spoken or typed: what a turn offers at once never enters it. `search_tools`
loads the ones the model picks.
"""

import re
from collections.abc import Mapping

from pisa.domain.tools import REGISTRY

LINE_MAX = 60
# TODO(A1 wording): the line above the catalog, model-input text (a plain draft)
HEADER = "\nOther tools, loaded with search_tools (name: what it does):\n"
_SENTENCE = re.compile(r"(?<=[.!?])\s|\n\s*\n|:\s")


def first_sentence(description: str) -> str:
    """The description's first sentence, on one line."""
    text = " ".join((description or "").split())
    return _SENTENCE.split(text, maxsplit=1)[0].rstrip(".!?: ") if text else ""


def line(name: str, description: str) -> str:
    """`name: first sentence`, cut at a word so the whole line is at most `LINE_MAX` characters (the name
    alone
    when no word of it fits)."""
    room = LINE_MAX - len(name) - 2
    said = first_sentence(description)
    if room < 4 or not said:
        return name
    if len(said) > room:
        said = said[: room + 1].rsplit(" ", 1)[0] if " " in said[: room + 1] else ""
        said = said[:room].rstrip(" ,;:-(")
    return f"{name}: {said}" if said else name


def catalog(described: Mapping[str, str]) -> str:
    """The catalog for these deferred tools (name -> description), in the registry's order; the tools the
    registry doesn't have after them, by name. "" when there are none."""
    order = {name: i for i, name in enumerate(REGISTRY)}
    names = sorted(described, key=lambda n: (order.get(n, len(order)), n))
    return HEADER + "\n".join(line(n, described[n]) for n in names) if names else ""
