"""Storyline cards and the daily diff, written by code (LIFE-GRAPH section 3). Pure text rules, no I/O.

The model reads cards, not raw mail: one short block per open storyline (what it is, where it stands, who it
waits on, the user's next move, its key dates, and the one short quote that shows the last step). A card is
Pisa's own list, but the other side's words in it (a quote, a name, a key) are a stranger's: the builder
returns them (`Card.foreign`), so a context that holds them counts as outside text exactly as an email-made
task title does.

The diff is the morning's "what moved since yesterday": one line per storyline that changed, in the
briefing's language, written here with no model call.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from pisa.catalog import current
from pisa.catalog.models import ActionLabel, CardWords, Labels, Locale

CATALOG = current()

CARDS_MAX = 5  # cards in the chat context
CARD_MAX = 400  # characters of one card
QUOTE_MAX = 110
WHO_MAX = 40
KEY_MAX = 40
DIFF_MAX = 6  # lines of the diff; the rest is one count
DIFF_QUOTE_MAX = 70

# Every word here is read from the catalog: a playbook's own words from its `[labels.<locale>]` (the card is
# English, `en`; the diff is in the briefing's language), the kernel's from `locales/<locale>.toml`. This
# module holds the shape of each line, not its words.


def _words(italian: bool) -> Locale:
    return CATALOG.locales["it" if italian else "en"]


def _card() -> CardWords:
    """The card's words are English only; the loader requires them in `en`."""
    card = CATALOG.locales["en"].card
    assert card is not None
    return card


def _lookup[T](playbook: str | None, italian: bool, pick: Callable[[Labels], T | None]) -> T | None:
    """The first wording `pick` finds: the playbook's own labels first (its `it` wording, else `en`), then
    every other playbook's, in name order. None when no playbook words it."""
    own: list[str] = [playbook] if playbook is not None and playbook in CATALOG.playbooks else []
    names = own + [n for n in CATALOG.playbooks if n != playbook]
    for name in names:
        pb = CATALOG.playbooks[name]
        found = pick(pb.labels.get("it" if italian else "en") or pb.labels["en"])
        if found is not None:
            return found
    return None


def _what(playbook: str, italian: bool) -> str:
    """The playbook's name for itself ("sale"). A playbook the catalog does not hold is named by its key."""
    pb = CATALOG.playbooks.get(playbook)
    if pb is None:
        return playbook.replace("_", " ")
    labels = pb.labels.get("it" if italian else "en") or pb.labels["en"]
    return labels.what or pb.labels["en"].what or playbook.replace("_", " ")


def _action_label(key: str | None, playbook: str | None, italian: bool) -> ActionLabel | None:
    if key is None:
        return None
    return _lookup(playbook, italian, lambda labels: labels.actions.get(key))


def playbook_word(playbook: str, italian: bool) -> str:
    """The playbook's name for itself, in the user's language ("sale")."""
    return _what(playbook, italian)


def storyline_label(label: str | None, playbook: str | None, italian: bool) -> str:
    """What a storyline is called: the subject it opened with while that text is kept; once the purge has
    cleared it, the playbook's own word ("Sale"). Never outside text."""
    if label:
        return label
    word = playbook_word(playbook or "matter", italian)
    return word[:1].upper() + word[1:]


def action_word(key: str | None, playbook: str | None, italian: bool) -> str | None:
    """The short name of the user's next move ("reply"), in the user's language; None for no move."""
    label = _action_label(key, playbook, italian)
    return label.todo if label is not None else None


def _role_word(role: str, playbook: str | None, italian: bool) -> str:
    """Who the storyline waits on: the playbook's word for the role, else the kernel's fallback word."""
    word = _lookup(playbook, italian, lambda labels: labels.roles.get(role))
    return word if word is not None else _words(italian).no_one


def clip(text: str | None, limit: int) -> str:
    """One line, spaces collapsed, cut at a word with an ellipsis when it is longer than `limit`."""
    one = " ".join((text or "").split())
    if len(one) <= limit:
        return one
    cut = one[: limit - 1].rsplit(" ", 1)[0] or one[: limit - 1]
    return cut.rstrip(" ,;:.") + "…"


def state_word(state: str, italian: bool, playbook: str | None = None) -> str:
    word = _lookup(playbook, italian, lambda labels: labels.states.get(state))
    return word if word is not None else state.replace("_", " ")


@dataclass(frozen=True)
class CardFacts:
    """What a card says, as code read it from the replay."""

    ref: str  # "s" and the first characters of the storyline's id
    playbook: str
    state: str
    waiting_on: str
    next_task: str | None  # the action key of the user's pending task, if any
    who: str  # the other side's name, as the mail wrote it
    key: str | None  # the storyline's own key, as the mail wrote it
    last_day: str  # "3 Dec"
    dates: tuple[str, ...] = ()  # key dates, already worded ("check not before 10 Dec")
    quote: str | None = None
    quote_by: str = ""  # who said it: the other side's name, or "the user"
    quote_day: str | None = None
    quote_is_strangers: bool = True  # the owner's own words (chat, sent mail) are not a stranger's


@dataclass(frozen=True)
class Card:
    text: str
    ref: str
    foreign: tuple[str, ...]  # the stranger-written strings the card holds, exactly as it holds them


def render(f: CardFacts) -> Card:
    """One card, in one line: the storyline's reference, playbook and key, the other side, the state, who it
    waits on, the user's next move, the key dates, and the quote that shows the last step. English, for the
    model; the quote stays in its own language. The words are the catalog's (`locales/en.toml`)."""
    card = _card()
    what = _what(f.playbook, False)
    who = clip(f.who, WHO_MAX)
    key = clip(f.key, KEY_MAX) if f.key else ""
    label = _action_label(f.next_task, f.playbook, False)
    nxt = label.next.format(who=who or _words(False).counterpart) if label is not None else card.nothing
    head = (
        f"[{f.ref}] {what}"
        + (f" {key}" if key else "")
        + (f" {card.with_who.format(who=who)}" if who else "")
    )
    parts = [
        f"{head}: {state_word(f.state, False, f.playbook)}.",
        card.waiting.format(who=_role_word(f.waiting_on, f.playbook, False)),
        card.next.format(move=nxt),
        card.dates.format(dates=", ".join((card.last_event.format(day=f.last_day), *f.dates))),
    ]
    quote = clip(f.quote, QUOTE_MAX) if f.quote else ""
    by = clip(f.quote_by, WHO_MAX)
    if quote:
        parts.append(
            card.evidence.format(by=by, day=f.quote_day, quote=quote)
            if f.quote_day
            else card.evidence_undated.format(by=by, quote=quote)
        )
    text = " ".join(parts)
    if len(text) > CARD_MAX:  # a long name or key: the evidence goes first
        text = " ".join(parts[:4])[:CARD_MAX]
    strangers = [s for s in (who, key) if s]
    if quote and f.quote_is_strangers:
        strangers.append(quote)
    if quote and f.quote_is_strangers and by and by != "the user":
        strangers.append(by)
    return Card(text=text, ref=f.ref, foreign=tuple(dict.fromkeys(strangers)))


def header() -> str:
    """The first line of the cards block: the English words the model reads first."""
    return _card().header


def block(cards: list[Card]) -> str:
    """The cards as the day context holds them: a header, then one card a line. '' with no card."""
    if not cards:
        return ""
    return "\n".join([header(), *(c.text for c in cards)])


# ---- the daily diff ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Move:
    """One storyline that moved since the last briefing. `kind`: new (opened), moved (a state change), closed
    (ended in a final state), task (a new thing for the user to do), done (a task of theirs the evidence
    closed), yes (a change Pisa holds for the user's yes)."""

    kind: str
    playbook: str
    who: str
    key: str | None
    before: str | None = None
    after: str | None = None
    task: str | None = None  # an action key, for task and done
    evidence: str | None = None  # the short quote that shows it
    by: str = ""  # who wrote the evidence
    day: str | None = None  # when, "3 Dec"
    held: str | None = None  # for yes: the state it would move to


def diff_line(m: Move, italian: bool) -> str:
    """One line of the diff, in the briefing's language."""
    words = _words(italian)
    what = _what(m.playbook, italian)
    name = (
        what + (f" {clip(m.key, KEY_MAX)}" if m.key else "") + (f" ({clip(m.who, WHO_MAX)})" if m.who else "")
    )
    if m.kind in ("new", "moved", "closed") and m.after:
        after = state_word(m.after, italian, m.playbook)
        change = (
            after
            if m.kind != "moved" or not m.before
            else f"{state_word(m.before, italian, m.playbook)} → {after}"
        )
    elif m.kind in ("task", "done") and m.task:
        label = _action_label(m.task, m.playbook, italian)
        change = label.todo if label is not None else m.task
    elif m.kind == "yes" and m.held:
        to = state_word(m.held, italian, m.playbook)
        return f"{words.diff.yes}: " + words.diff.proposed.format(what=name, to=to) + "."
    else:
        change = ""
    kind = {
        "new": words.diff.new,
        "moved": words.diff.moved,
        "closed": words.diff.closed,
        "task": words.diff.task,
        "done": words.diff.done,
        "yes": words.diff.yes,
    }[m.kind]
    line = f"{kind}: {name}" + (f": {change}" if change else "")
    if m.evidence and m.by:
        line += " " + words.diff.evidence.format(
            by=clip(m.by, WHO_MAX), day=m.day or "", quote=clip(m.evidence, DIFF_QUOTE_MAX)
        ).replace(", )", ")")
    return line + "."


def diff_lines(moves: list[Move], italian: bool) -> list[str]:
    """The diff for the briefing: at most `DIFF_MAX` lines, then a count of the rest. Nothing moved: none."""
    lines = [diff_line(m, italian) for m in moves[:DIFF_MAX]]
    if len(moves) > DIFF_MAX:
        lines.append(_words(italian).diff.more.format(n=len(moves) - DIFF_MAX).capitalize() + ".")
    return lines


@dataclass
class Cards:
    """The cards the chat context holds and the strangers' strings in them."""

    cards: list[Card] = field(default_factory=list)

    @property
    def text(self) -> str:
        return block(self.cards)

    @property
    def foreign(self) -> list[str]:
        return [s for c in self.cards for s in c.foreign]
