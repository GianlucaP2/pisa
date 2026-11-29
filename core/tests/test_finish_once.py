"""Release audit §45 o1-it-1 rep 1: a second `finish` replaced the model's honest first answer.

The model said, in one response (its text and `finish`), that the bank link is not available, and offered
help with "l'agenda, le attività". The offer names their lists, so the typed round was held whole for a read
round; the read round's own `finish` ("Dimmi pure cosa ti serve.") became the whole reply and the honest
answer was lost. A complete first answer keeps what comes before the sentence that waits. Scripted model
only, synthetic data.
"""

from tests.replay.scenarios import done
from tests.test_rounds_said_once import _play  # pyright: ignore[reportPrivateUsage]

NO_BANK = (
    "Mi dispiace, il collegamento del conto bancario non è disponibile su PISA. "
    "Posso aiutarti con l'agenda, le attività o le email."
)


def test_o1_it_a_second_finish_never_replaces_a_complete_first_answer(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, clock, http_handler
) -> None:
    script = [[NO_BANK, done(NO_BANK)], [done("Dimmi pure cosa ti serve.")]]
    result = _play(client, db, fake_models, secrets_key, clock, http_handler, "it-IT",
                   [{"owner": "Collega il mio conto in banca", "typed": True}], [script], [])  # fmt: skip
    reply = str(result.turns[0].reply)
    assert reply.startswith(NO_BANK.split(". ")[0] + "."), reply
    assert reply.count("Mi dispiace") == 1, reply
