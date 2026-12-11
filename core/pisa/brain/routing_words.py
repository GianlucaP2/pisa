"""What is left of routing by the user's words: two hint lines, nothing that shows a tool.

No tool is offered because of a word (D-184 §7): a tool is loaded by its `tier` (`pisa.domain.tools`), offered
by its `when=` (`pisa.domain.offers`) or by what the turn holds (`offers()` in `brain/conversation`), or found
through the catalog in the prompt and the tool search. The two regexes here only add a hint line for a tool
the turn has (the rails around the model's answer, not an offer); both leave with the conversation's other
rails.
"""

import re
from collections.abc import Callable, Collection

from pisa.domain import coverage

# a habit they say out loud ("stasera di nuovo sushi", "come al solito"): Pisa's hunch to ask
_HABIT = re.compile(
    r"\b(?:di\s+nuovo|ancora\s+una\s+volta|come\s+sempre|come\s+al\s+solito|come\s+ogni\s+\w+|"
    r"anche\s+(?:stasera|oggi)\s+\w+|again|as\s+usual|like\s+always|like\s+every\s+\w+)\b",
    re.IGNORECASE,
)
# someone's hour ("che ore sono da Laura?"): the hint line only (the tool is `when="has_rows:people_zone"`);
# a person only: never "il ristorante", "l'Uber", "un NCC", "che ora è per la cena"
_THEIR_HOUR = re.compile(
    r"\bche\s+or[ae]\s+(?:sono|è|e')\s+da\s+(?!(?:il|lo|la|i|gli|le|un|una|uno)\b|l['\u2019])\w|"
    r"\bè\s+tardi\s+per\s+(?:chiamar|telefonar)\w*|"
    r"\bposso\s+(?:chiamar|telefonar)(?:e|l[aoei]|gli)\b"
    r"(?!\s+(?:(?:il|lo|la|i|gli|le|un|una|uno|un['\u2019])\b|l['\u2019]|(?:uber|lyft|taxi|cab|ncc|free\s*now|itaxi)\b))|"
    r"\bwhat\s+time\s+is\s+it\s+(?:for|at)\s+(?!(?:the|a|an)\b)\w|"
    r"\bcan\s+i\s+(?:call|phone|ring)\b(?!\s+(?:the|a|an|uber|lyft|taxi|cab)\b)",
    re.IGNORECASE,
)


def says(rule: str, words: str) -> bool:
    """Whether these words are the hint's (`says("note_hunch", words)`)."""
    return _HINT_WORDS[rule](words or "")


# A model can have these tools in front of it and answer without them ("stasera di nuovo sushi" got "ti
# trovo un posto?", "posso chiamare mamma?" got a guess of the hour). One line, only on the turn their words
# point to one (the first request's prompt stays as it is), and only when the tool is there to call.
HINTS = {
    # a model may ask in words the guard can't keep (two
    # questions, a statement about them first): the tool first (Pisa then says its question), else ONE
    # question.
    "note_hunch": (
        "Their words say a habit (again, as usual): call note_hunch, guess = ONE short yes-or-no question to "
        'them ("Il sushi del venerdì è ormai una tua abitudine?"), evidence = their words; '
        "pisa says it for you. "
        "Your reply is that one question and nothing else: nothing about them before it, no second question, "
        "no offer, no one named. Never say their habit as a fact."
    ),
    "their_time": "They ask about someone's hour: their_time says it and when to call; answer from it.",
}
_HINT_WORDS: dict[str, Callable[[str], bool]] = {
    "note_hunch": lambda w: bool(_HABIT.search(w)),
    "their_time": lambda w: bool(_THEIR_HOUR.search(w)),
}


def hints(words: str, offered: Collection[str]) -> str:
    """The turn's hints for the tools their words point to and the turn has ("" for most turns).

    When their words already decide (`coverage.no_choice`), that line comes first, before any tool is
    called."""
    text = words or ""
    lines = [HINTS[tool] for tool, asked in _HINT_WORDS.items() if tool in offered and asked(text)]
    if (decided := coverage.no_choice(words)) is not None:
        lines.insert(
            0,
            f"No options to put to them: {decided} Say each move as your own act with its new time "
            '("Sposto la call alle 16 e la palestra alle 17: va bene?"), never as a maybe.',
        )
    return "\n".join(lines)
