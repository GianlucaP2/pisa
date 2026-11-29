"""Release audit §48 l1v-en-1 rep 1: a spoken turn mixed two languages. An English round before get_tasks,
then a round whose first line, "Tutto bene, grazie.", has no marker of any language: it was said at once and
the Italian lines after it were held, so the reply was "Ciao, going well, thanks. Your afternoon is free.
Tutto bene, grazie.". One answer is one language: a line no marker places waits for the next line of its
round, and goes with it when that is another language's.

Scripted model only, synthetic titles. The turn's first words, and what an earlier round said aloud, are
said and stay said.
"""

from tests.replay.scenarios import c
from tests.test_rounds_said_once import IT_TASKS, _play  # pyright: ignore[reportPrivateUsage]

HOW_IT = "Ciao, come va?"
HOW_EN = "Hi, how are you?"
IT_ANSWER = "Hai due cose aperte: pagare la bolletta della luce e chiamare l'idraulico, entrambe entro oggi."
EN_ANSWER = "You have two things open: pay the electricity bill and call the plumber, both due today."
EN_TASKS = ["Pay the electricity bill", "Call the plumber"]


def test_l1v_en_a_line_no_marker_places_goes_with_the_other_language_lines_of_its_round(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, clock, http_handler
) -> None:
    script = [
        ["Ciao, going well, thanks. Your afternoon is free. ", c("get_tasks", group="today")],
        [f"Tutto bene, grazie. {IT_ANSWER}"],
    ]
    result = _play(client, db, fake_models, secrets_key, clock, http_handler, "en-US",
                   [{"owner": HOW_IT}], [script], IT_TASKS)  # fmt: skip
    reply = str(result.turns[0].reply)
    assert "Tutto bene" not in reply and "bolletta" not in reply, reply
    assert "Your afternoon is free." in reply, reply


def test_l1v_it_a_line_no_marker_places_goes_with_the_other_language_lines_of_its_round(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, clock, http_handler
) -> None:
    script = [
        ["Ciao, tutto bene, grazie. Oggi hai la giornata libera. ", c("get_tasks", group="today")],
        [f"Two things, both today. {EN_ANSWER}"],
    ]
    result = _play(client, db, fake_models, secrets_key, clock, http_handler, "it-IT",
                   [{"owner": HOW_EN}], [script], EN_TASKS)  # fmt: skip
    reply = str(result.turns[0].reply)
    assert "Two things" not in reply and "electricity" not in reply, reply
    assert "giornata libera" in reply, reply


def test_l1v_a_line_no_marker_places_is_said_in_order_when_its_round_stays_in_the_turn_language(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key, clock, http_handler
) -> None:
    script = [
        ["Hi, going well. Your afternoon is free. ", c("get_tasks", group="today")],
        [f"Pay bill, call plumber. {EN_ANSWER}"],
    ]
    result = _play(client, db, fake_models, secrets_key, clock, http_handler, "en-US",
                   [{"owner": HOW_EN}], [script], EN_TASKS)  # fmt: skip
    reply = str(result.turns[0].reply)
    assert reply.index("Pay bill, call plumber.") < reply.index("You have two things"), reply
