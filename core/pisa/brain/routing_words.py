"""The v0.1.8 remainder of routing by the user's words.

Everything else that used to show a tool because of a word (`domain/tool_choice.py`) is now structural: a
tool declares `when=` (`pisa.domain.offers`), its `tier` puts it in front of the model, or the tool search
finds it. These ELEVEN rules have no structural replacement: the evidence that the tool is wanted is the
sentence, and nothing else the turn holds says so. They stay as they were, one module, under the language
ratchet (`tests/test_tool_offer_conditions.py`: exactly eleven rules, and no regex is added to this file or
to the routing code without that test's count changing). They leave in v0.1.8 with the conversation's other
rails (the hint lines below are prompt rules).

A rule only shows a tool at once in the turn (not behind `search_tools`); the model still decides, and every
tool's own rails still apply.
"""

import re
from collections.abc import Callable, Collection

from pisa.brain import memoria_tools
from pisa.domain import countries, coverage
from pisa.domain import intentions as intention_rules
from pisa.domain import memoria as memoria_rules
from pisa.domain import talk as talk_rules
from pisa.domain import visual as visual_rules

# a note for when they are at a place (never a task, never a timed reminder)
_AT_A_PLACE = re.compile(
    r"\b(?:quando|appena|se)\s+(?:sono|passo|arrivo|vado|entro|mi\s+trovo)\s+(?:da|a|al|alla|allo|ai|"
    r"in|dal|dalla|dallo|nel|nella|vicino)\b|\bwhen\s+i(?:'m|\s+am|\s+get|\s+pass|\s+go)\s+"
    r"(?:at|to|by|near|in)\b",
    re.IGNORECASE,
)
# "chiudiamo" (the closing sheet)
_CLOSE_DAY = re.compile(
    r"^\W*(?:pisa\W+)?chiudiamo\b|\bchiudiamo\s+(?:la\s+)?giornata\b|\bclose\s+(?:the|my)\s+day\b|"
    r"^\W*let'?s\s+(?:wrap\s+up|close)\b",
    re.IGNORECASE,
)
# a wish ("vorrei che tu potessi…") becomes a skill
_WISH = re.compile(
    r"\bvorrei\s+che\s+tu\s+(?:potessi|sapessi|riuscissi)\b|\bmi\s+piacerebbe\s+che\s+tu\b|"
    r"\bimpara\s+a\b|\bi\s+wish\s+you\s+could\b|\blearn\s+(?:how\s+)?to\b",
    re.IGNORECASE,
)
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
_ANYWHERE = re.compile(r"\b(?:si\s+pu[oò]\s+fare|can\s+be\s+done)\s+(?:ovunque|anywhere)\b", re.IGNORECASE)


def _keeps_an_intention(words: str) -> bool:
    """ "ricordami di…", "devo…", "non farmi dimenticare…", "aspetto il contratto da Marco": their intention
    kept (a place they name stays a place note)."""
    return (intention_rules.intends(words) or intention_rules.waits(words)) and not _AT_A_PLACE.search(words)


# rule -> (the tools it shows at once, whether these words ask for it): the eleven
RULES: dict[str, tuple[tuple[str, ...], Callable[[str], bool]]] = {
    "remember_at_place": (("remember_at_place",), lambda w: bool(_AT_A_PLACE.search(w))),
    "close_day": (("close_day",), lambda w: bool(_CLOSE_DAY.search(w))),
    "wish_skill": (("wish_skill",), lambda w: bool(_WISH.search(w))),
    "note_hunch": (("note_hunch",), lambda w: bool(_HABIT.search(w))),
    "tell_the_team": (("tell_the_team",), talk_rules.asks_team),  # "segnalalo al team"
    "show_sheet": (("show_sheet",), visual_rules.asks),  # a structure, a flow or numbers to see
    "keep_intention": (("keep_intention",), _keeps_an_intention),
    "set_task_country": (  # a task bound to a country by their words
        ("set_task_country",),
        lambda w: countries.said_country(w) is not None or bool(_ANYWHERE.search(w)),
    ),
    "remember_instruction": ((memoria_tools.REMEMBER,), memoria_rules.asks_to_keep),
    "forget_instruction": ((memoria_tools.FORGET,), memoria_rules.asks_to_forget),
    "save_note": ((memoria_tools.SAVE,), memoria_rules.asks_to_note),
}


def says(rule: str, words: str) -> bool:
    """Whether these words are the rule's (`says("note_hunch", words)`)."""
    return RULES[rule][1](words or "")


def tools_for(words: str) -> frozenset[str]:
    """The tools these words point to, among the eleven rules (none for most turns)."""
    text = words or ""
    return frozenset(tool for tools, asked in RULES.values() if asked(text) for tool in tools)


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
