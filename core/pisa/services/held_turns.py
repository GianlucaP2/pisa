"""The turn refused for want of the user's AI consent, held until they allow it.

A run on the live socket that ends `ai_consent_required` leaves its input here, one per device (the latest).
When the user taps Allow (`POST /v1/ai/consent`) the held run goes again, once, on the device's live socket,
under a run id of its own, with no second ask. It is memory only (a restart forgets it), it expires after
`HOLD_S`, and it is taken out on the first use. Its words are never logged: only the device id and the run
ids.
"""

import time
import uuid
from collections.abc import Callable
from typing import Any

from pisa.logging import get_logger

_log = get_logger("pisa.held_turns")

HOLD_S = 300.0  # five minutes: after that the user asks again


class HeldTurns:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._held: dict[uuid.UUID, tuple[float, dict[str, Any]]] = {}

    def hold(self, device_id: uuid.UUID, body: dict[str, Any]) -> None:
        """The refused run's input, replacing the device's earlier one. Its own consent (the stale one the
        refusal was about) is dropped, so the resumed run reads the device's recorded consent."""
        pisa = dict((body.get("forwardedProps") or {}).get("pisa") or {})
        pisa.pop("consent", None)
        props = dict(body.get("forwardedProps") or {}) | {"pisa": pisa}
        self._held[device_id] = (self._clock() + HOLD_S, body | {"forwardedProps": props})

    def take(self, device_id: uuid.UUID) -> dict[str, Any] | None:
        """The device's held run input, once; None when there is none or it expired."""
        entry = self._held.pop(device_id, None)
        if entry is None:
            return None
        if self._clock() > entry[0]:
            _log.info("held_turn_expired", device_id=str(device_id))
            return None
        return entry[1]
