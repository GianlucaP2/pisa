"""A tap on a card in a talk that the server refuses says what to do: a refusal that carries its own line
(open the app, open the card) is said with that line; only a plain biometric refusal (a signed yes needed)
says the Face ID line. The approvals service is a fake; synthetic data only."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from pisa.domain.errors import PisaError
from pisa.domain.talk import TAP_FACE_ID
from pisa.services import approvals
from pisa.services.calendar_batch import CARD_ONLY
from pisa.services.talk_turns import tap_decision


class Approvals:
    def __init__(self, refusal: PisaError) -> None:
        self.refusal = refusal

    async def pending_for(self, device_id: uuid.UUID, ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": ids[0], "lang": "it-IT"}]

    async def decide(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise self.refusal


@pytest.mark.parametrize(
    ("refusal", "line"),
    [
        (approvals.OwnLine(approvals.OPEN_THE_APP["it-IT"], "Open pisa"), approvals.OPEN_THE_APP["it-IT"]),
        (approvals.OwnLine(CARD_ONLY["it-IT"], "Open its card in pisa"), CARD_ONLY["it-IT"]),
        (PisaError("biometric_required", "This action needs a signed yes.", "Approve it in pisa"),
         TAP_FACE_ID["it-IT"]),
    ],
    ids=["open-the-app", "card-only", "signed-yes"],
)  # fmt: skip
def test_a_refused_tap_says_its_own_line_and_the_face_id_line_only_for_a_signed_yes(
    refusal: PisaError, line: str
) -> None:
    runtime: Any = SimpleNamespace(approvals=Approvals(refusal))
    said = asyncio.run(tap_decision(runtime, uuid.uuid4(), str(uuid.uuid4()), True, "it-IT"))
    assert said == (line, False)
