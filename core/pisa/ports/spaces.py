"""What the brain's space tools need: find, create, read and change a space (`services.spaces`)."""

from dataclasses import dataclass, field
from typing import Any, Protocol

from pisa.domain.spaces import Actor


@dataclass
class Grounding:
    """What a change by pisa may name: this turn's places (pisa's id → its provider), the pages it read, and
    the user's words this turn (a label is his own only when he said it). The owner's changes are his."""

    places: dict[str, str | None] = field(default_factory=dict)
    pages: set[str] = field(default_factory=set)
    words: str = ""
    names: dict[str, str] = field(default_factory=dict)  # this turn's places' names, by id (marked in text)
    reads: list[tuple[str, str]] = field(default_factory=list)  # this turn's (tool, result): Google's values


class SpacesData(Protocol):
    async def find(self, title: str, grounding: Any = None) -> dict[str, Any] | None:
        """The space with this title (pisa's, as kept, with `grounding`), or None."""
        ...

    async def create(self, title: str, lang: str, *, grounding: Any = None) -> dict[str, Any]:
        """A new, empty space: {space_id, title, revision}; pisa's title (`grounding`) keeps a Google name
        as its mark."""
        ...

    async def read(self, space_id: str, *, filled: bool = True) -> dict[str, Any]:
        """The space (with what code fills on read, unless `filled` is False); `PisaError` not_found."""
        ...

    async def change(
        self, space_id: str, base_revision: int, ops: list[dict[str, Any]], *, actor: Actor,
        turn_id: str | None = None, grounding: Any = None,
    ) -> dict[str, Any]:  # fmt: skip
        """Apply the ops as one revision; `PisaError` space_conflict, space_place_unknown or
        validation_failed."""
        ...
