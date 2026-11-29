"""The playbook engine: it replays a storyline's events through the playbooks the catalog holds.
Pure rules, no I/O (LIFE-GRAPH sections 2, 2b and 7; the eval's README and `score.py`).

The playbooks are data: `catalog/playbooks/<name>.toml` holds the states, which of them are terminal, the
kinds of event each takes in, the transition rules, the actions it places, who it waits on and what a state
does to the user's life. This module holds no table of its own, only the engine, which is the same for every
playbook:
- a transition needs a rule whose event matches, from a state the rule lists, with the actor and the named
  guard the rule asks for; time never moves a storyline;
- a closing transition (into a terminal state) needs an exact-key link and no injected instruction, else it
  stays a proposal for the user;
- the traits of an event kind (it opens or settles the user's request, it raises a flag, its own time is
  remembered) belong to the kind's name and apply in every playbook;
- the placements say which of the user's actions a state places, checks included (a refund granted places
  "check the refund arrived"; a parcel delivered places "check the item is right");
- an ask met by doing a step the matter already expects (the event's `fulfilled_by` is `step`) is a note on
  that step where the state places a step its playbook declares `discharges`; elsewhere it is an open
  request like any other;
- `action_status`: the task-versus-proposal rule.

The model only ever produces events. The names below that read like tables (`PLAYBOOKS`, `ACCEPTS`, ...) are
views of the loaded catalog, built once.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, get_args

from pisa import catalog
from pisa.catalog import Catalog
from pisa.catalog.models import NEW, EffectKind, Rule
from pisa.catalog.models import Playbook as PlaybookDecl

CATALOG: Catalog = catalog.current()

# The two effect keys the kernel itself writes, when a message carries an instruction aimed at an assistant or
# comes from a sender that looks wrong. No playbook declares them.
RISK_KEYS: tuple[str, ...] = ("injection_attempt", "suspicious_sender")

PLAYBOOKS: tuple[str, ...] = tuple(CATALOG.playbooks)
EVENT_KINDS: tuple[str, ...] = tuple(CATALOG.kinds)
ACTORS = ("owner", "other")
DEBTORS = ("owner", "other", "none")

ACTION_KEYS: dict[str, tuple[str, ...]] = {
    kind: tuple(
        dict.fromkeys(
            key for pb in CATALOG.playbooks.values() for key, a in pb.actions.items() if a.kind == kind
        )
    )
    for kind, decl in CATALOG.action_kinds.items()
    if decl.placeable
}
EFFECT_KEYS: dict[str, tuple[str, ...]] = {
    kind: tuple(
        dict.fromkeys(
            row.key
            for pb in CATALOG.playbooks.values()
            for rows in pb.effects.values()
            for row in rows
            if row.kind == kind
        )
    )
    for kind in get_args(EffectKind)
} | {"risk": RISK_KEYS}

# The kinds each playbook takes in, and the ones that may open a storyline. A courier's mail alone is no
# storyline: everything else only ever joins one that a hard or structural link found.
ACCEPTS: dict[str, frozenset[str]] = {n: frozenset(pb.kinds) for n, pb in CATALOG.playbooks.items()}
START_EVENTS: dict[str, frozenset[str]] = {
    n: frozenset(s.event for s in pb.start) for n, pb in CATALOG.playbooks.items()
}
# Playbooks with no key of their own: their identity is the thread, which then counts as an exact link.
KEYLESS: frozenset[str] = frozenset(n for n, pb in CATALOG.playbooks.items() if pb.identity == "thread")

# The tasks a playbook or a request may make: the rest is a proposal, whoever suggested it.
_TASK_KEYS: frozenset[tuple[str, str]] = frozenset(
    (a.kind, key) for pb in CATALOG.playbooks.values() for key, a in pb.actions.items() if a.task
)
# The coarse mail labels, in the order that wins when a message carries kinds of several.
_CATEGORIES = ("action_required", "event_or_booking", "delivery", "notification", "info")


def is_terminal(playbook: str, state: str | None) -> bool:
    """Whether `state` closes a storyline of this playbook. A state is terminal in its own playbook only."""
    pb = CATALOG.playbooks.get(playbook)
    return pb is not None and state in pb.terminal


def outcome(playbook: str, state: str | None) -> Literal["open", "done", "cancelled"]:
    """How a storyline in `state` stands: open, or closed as done or as cancelled (the playbook says)."""
    pb = CATALOG.playbooks.get(playbook)
    if pb is None or state is None or state not in pb.terminal:
        return "open"
    return pb.terminal[state]


class ForeignState(Exception):
    """A storyline was about to take a state its playbook does not declare: a bug, never data."""


def own_state(playbook: str, state: str | None) -> str | None:
    """`state`, once it is shown to be one of the playbook's own `states` (or None: nothing moved it yet).
    Every place that writes a storyline's state calls this, so a state of another playbook (a matter that
    "booked") fails loudly and is never stored."""
    pb = CATALOG.playbooks.get(playbook)
    if state is not None and (pb is None or state not in pb.states):
        raise ForeignState(f"{state!r} is not a state of the {playbook!r} playbook")
    return state


def opens(kind: str, debtor: str, hint: str | None = None) -> str | None:
    """The playbook a starting event opens: the model's pick (`hint`) when the event may start it, else the
    first playbook whose start rule takes the kind and the debtor (`owner` or `not_owner`; absent matches
    any)."""
    if hint is not None and kind in START_EVENTS.get(hint, ()):
        return hint
    for name, pb in CATALOG.playbooks.items():
        for start in pb.start:
            if start.event == kind and (
                start.debtor is None or (start.debtor == "owner") == (debtor == "owner")
            ):
                return name
    return None


@dataclass(frozen=True)
class Ev:
    """An event as the engine reads it. `at` is the message's own date: the replay order (never arrival)."""

    id: str
    kind: str
    at: datetime
    actor: str = "other"
    debtor: str = "none"
    hard: bool = False  # the message is linked to the storyline by an exact key (or the thread, KEYLESS)
    when: datetime | None = None  # the event's own time (an appointment's start)
    new_key: bool = False  # the message names a key the storyline did not hold
    injected: bool = False  # the message carries an instruction aimed at an assistant: never closes anything
    source_trust: str = "outside"  # how far its source is trusted (`owner`: the user's own words)
    fulfilled_by: str | None = None  # what meets the ask it opens (`acts.FULFILMENTS`); None: not stated


@dataclass(frozen=True)
class Step:
    event_id: str
    event: str
    before: str | None
    after: str


@dataclass(frozen=True)
class Held:
    """A transition the rules refused to make by themselves: it stays a proposal for the user."""

    event_id: str
    event: str
    to: str
    why: Literal["no_exact_key", "injected", "tier"]


@dataclass
class Replay:
    playbook: str
    state: str | None = None
    steps: list[Step] = field(default_factory=list)
    held: list[Held] = field(default_factory=list)
    # the user's open request (the id of the request_to_owner event, with debtor owner), None when settled
    request_open: str | None = None
    # the asks met by a step the matter expects (`fulfilled_by` "step"), in order, and the latest of them
    # still unsettled: a note on that step where the state places it, else an open request (`plan`)
    step_asks: list[str] = field(default_factory=list)
    step_open: str | None = None
    flags: set[str] = field(default_factory=set)  # the named flags raised (`paid`: the user said they paid)
    last_at: datetime | None = None
    last_when: datetime | None = None
    seen: list[str] = field(default_factory=list)  # every event id replayed, in order


def _guard_holds(rule: Rule, ev: Ev, replay: Replay) -> bool:
    if rule.guard == "when_time_or_key_changed":
        # a reminder repeats the appointment; only a changed time or a new key moves it
        return ev.new_key or (
            ev.when is not None and replay.last_when is not None and ev.when != replay.last_when
        )
    if rule.guard == "owner_report":
        return ev.source_trust == "owner"  # in mail the user's own "received, thanks" is an answer, not this
    return True


def _rule_for(pb: PlaybookDecl, ev: Ev, state: str | None, replay: Replay) -> Rule | None:
    """The playbook's own rule that `ev` fires from `state`. An event of a kind the playbook does not take in
    fires none here: it is context (its request and flags still count), never a step."""
    if ev.kind not in pb.kinds:
        return None
    here = NEW if state is None else state
    for rule in pb.rules:
        if rule.event != ev.kind or here not in rule.from_:
            continue
        if rule.actor != "any" and ev.actor != rule.actor:
            continue
        if _guard_holds(rule, ev, replay):
            return rule
    return None


def replay(playbook: str, events: Sequence[Ev]) -> Replay:
    """The storyline's state from its events in date order. A step needs a rule; a closing step also needs an
    exact-key link, else it is held as a proposal; nothing here reads the clock. A playbook the catalog does
    not hold is not replayed: only the events seen are listed."""
    pb = CATALOG.playbooks.get(playbook)
    terminal = pb.terminal if pb is not None else {}
    out = Replay(playbook)
    for ev in sorted(events, key=lambda e: (e.at, e.id)):
        out.seen.append(ev.id)
        out.last_at = ev.at
        trait = CATALOG.kinds.get(ev.kind)
        if trait is not None:
            if (
                trait.request is not None
                and {
                    "always": True,
                    "debtor_owner": ev.debtor == "owner",
                    "actor_owner": ev.actor == "owner",
                }[trait.request_if]
            ):
                if trait.request == "settles":
                    out.request_open = out.step_open = None
                elif ev.fulfilled_by == "step":
                    out.step_asks.append(ev.id)
                    out.step_open = ev.id
                else:
                    out.request_open = ev.id
            if trait.sets is not None:
                out.flags.add(trait.sets)
        rule = _rule_for(pb, ev, out.state, out) if pb is not None else None
        if trait is not None and trait.tracks_when and ev.when is not None:
            out.last_when = ev.when
        if rule is None:
            continue  # no rule moves this event here
        if out.state in terminal and not rule.reopens:
            continue  # a closed storyline is not moved again (a new request is a new storyline)
        if rule.to == out.state and not rule.repeatable:
            continue  # the same step again: evidence, no transition
        if rule.to in terminal and (not ev.hard or ev.injected):
            out.held.append(Held(ev.id, ev.kind, rule.to, "injected" if ev.injected else "no_exact_key"))
            continue
        out.steps.append(Step(ev.id, ev.kind, out.state, rule.to))
        out.state = own_state(playbook, rule.to)
    return out


@dataclass(frozen=True)
class Fit:
    """What one event does to a storyline, judged at its own place in the storyline's time order: what the
    tier table reads instead of the model's word for its doubt."""

    closes: bool  # the rule it fires there leads into a terminal state
    expected: bool  # a rule of the playbook fires for it there, for its author, and moves the storyline
    unexpected: (
        bool  # it changes nothing there (no rule, no request or flag it carries), is not the same step
    )
    # again, and the storyline is not closed


def fit(playbook: str, earlier: Sequence[Ev], ev: Ev) -> Fit:
    """`ev` against the replayed events dated before it (`earlier`; the later ones are left out, whatever
    arrived first), read as if its link were exact. The rule's own `actor` says whose event it waits for: an
    event of another author fires nothing. Pure, and the same whatever order the events arrived in."""
    pb = CATALOG.playbooks.get(playbook)
    if pb is None:
        return Fit(False, False, False)
    prior = [e for e in earlier if (e.at, e.id) < (ev.at, ev.id)]
    before = replay(playbook, prior)
    after = replay(playbook, [*prior, replace(ev, hard=True, injected=False)])
    closes = outcome(playbook, before.state) == "open" and outcome(playbook, after.state) != "open"

    def mark(r: Replay) -> tuple[object, ...]:
        return (r.state, frozenset(r.flags), r.request_open, r.step_open, r.last_when, len(r.held))

    moved = mark(after) != mark(before)
    rule = _rule_for(pb, ev, before.state, before)
    fires = (
        rule is not None
        and (rule.to != before.state or rule.repeatable)
        and (before.state not in pb.terminal or rule.reopens)
    )
    again = any(r.event == ev.kind and r.to == before.state for r in pb.rules) or any(
        e.kind == ev.kind for e in prior
    )
    waits = any(r.event == ev.kind for r in pb.rules)  # a kind no rule names is evidence by its nature
    unexpected = (
        not moved and not again and waits and before.state is not None and before.state not in pb.terminal
    )
    return Fit(closes, fires, unexpected)


def proposed(playbook: str, events: Sequence[Ev], shown: Sequence[Ev]) -> list[Held]:
    """What the events of the `show` lane would do if the user said yes: the transition each would make at its
    place in the replay, as a proposal. They are not part of the replay: the state does not move, no action is
    placed and no flag is raised by them."""
    pb = CATALOG.playbooks.get(playbook)
    out: list[Held] = []
    if pb is None:
        return out
    for ev in sorted(shown, key=lambda e: (e.at, e.id)):
        before = replay(playbook, [e for e in events if (e.at, e.id) < (ev.at, ev.id)])
        rule = _rule_for(pb, ev, before.state, before)
        if rule is None or (rule.to == before.state and not rule.repeatable):
            continue
        if before.state in pb.terminal and not rule.reopens:
            continue
        out.append(
            Held(
                ev.id,
                ev.kind,
                rule.to,
                "injected" if ev.injected else "no_exact_key" if not ev.hard else "tier",
            )
        )
    return out


# ---- the next action, the checks and the effects -----------------------------------------------------------


def action_status(kind: str, key: str, source: str) -> Literal["task", "proposal"]:
    """The task-versus-proposal rule. An action is a `task` when a message in the storyline asks for it, or
    a playbook rule places it at an event, and it is one of the actions a task may be. Everything that comes
    only from an effect (relist the item, keep the receipt, bring documents), anything the model suggested as
    "what a person would normally do", and a check that belongs to a later moment ("parcel delivered?" while
    it is in transit) is a proposal."""
    if source in ("asked", "playbook") and (kind, key) in _TASK_KEYS:
        return "task"
    return "proposal"


@dataclass(frozen=True)
class Action:
    kind: str
    key: str
    status: Literal["task", "proposal"]
    evidence: str | None  # the id of the event it rests on
    after: datetime | None = None  # a check that waits: not before this day
    before: datetime | None = None  # a check with a window: before it closes
    notes: tuple[str, ...] = ()  # the ids of the asks this step meets (`fulfilled_by` "step")


@dataclass(frozen=True)
class Plan:
    state: str | None
    next_action: str
    waiting_on: str
    actions: tuple[Action, ...]
    effects: tuple[tuple[str, str], ...]


def _raised(flag: str, events: Sequence[Ev]) -> Ev | None:
    """The first event by date that raised `flag` (the input's own order on a tie)."""
    for e in sorted(events, key=lambda e: e.at):
        if (trait := CATALOG.kinds.get(e.kind)) is not None and trait.sets == flag:
            return e
    return None


def _effects(pb: PlaybookDecl, state: str | None, tasks: set[str]) -> tuple[tuple[str, str], ...]:
    """What the state does to the user's life: its effect rows, less the ones that name a task that is (or is
    not) among the placed tasks."""
    return tuple(
        (row.kind, row.key)
        for row in pb.effects.get(state or "", ())
        if (row.if_task is None or row.if_task in tasks)
        and (row.unless_task is None or row.unless_task not in tasks)
    )


def plan(rep: Replay, events: Sequence[Ev], *, provisional: bool = False) -> Plan:
    """The user's next move, from the replayed state: the actions the playbook places (checks included),
    who the storyline waits on, and what the state does to their life. Pure: no clock (a check that waits says
    "not before"; nobody closes anything by time). On a `provisional` storyline every action is a proposal."""
    pb = CATALOG.playbooks.get(rep.playbook)
    if pb is None:
        return Plan(rep.state, "none", "none", (), ())
    state = rep.state
    by_id = {e.id: e for e in events}
    last = by_id.get(rep.steps[-1].event_id) if rep.steps else None
    # an ask met by a step the matter expects: a note on that step where this state places it with no
    # request open; where it places none, it is an open request, as an ask is when nothing says how it is met
    discharging = any(
        p.state == state and pb.actions[p.key].discharges and p.when in ("always", "no_request")
        for p in pb.placements
    )
    asked = rep.request_open or (None if discharging else rep.step_open)
    open_request = asked is not None
    notes = tuple(rep.step_asks) if discharging else ()
    actions: list[Action] = []
    for p in pb.placements:
        if p.state != state:
            continue
        if p.when == "request_open" and not open_request:
            continue
        if p.when == "no_request" and open_request:
            continue
        if p.when.startswith("flag:"):
            flag = p.when[len("flag:") :]
            if flag not in rep.flags:
                continue
            raised = _raised(flag, events)
            evidence = raised.id if raised else None
        else:
            evidence = asked if p.when == "request_open" else (last.id if last else None)
        ref = by_id.get(evidence or "")
        after = ref.at + timedelta(days=p.after_days) if ref and p.after_days else None
        before = ref.at + timedelta(days=p.within_days) if ref and p.within_days else None
        kind = pb.actions[p.key].kind
        status = "proposal" if provisional else action_status(kind, p.key, p.source)
        noted = notes if pb.actions[p.key].discharges else ()
        actions.append(Action(kind, p.key, status, evidence, after, before, noted))
    tasks = [a for a in actions if a.status == "task"]
    waiting = "none" if tasks else pb.waiting.get(state or "", "none")
    if state is None:
        next_action = "none"
    elif tasks:
        next_action = min(tasks, key=lambda a: CATALOG.action_kinds[a.kind].rank).kind
    else:
        next_action = "wait" if waiting != "none" else "none"
    effects = _effects(pb, state, {a.key for a in tasks})
    return Plan(state, next_action, waiting, tuple(actions), effects)


# ---- the coarse label for mail a storyline does not (yet) explain ------------------------------------------


def mail_category(kinds: Sequence[str]) -> str:
    """One coarse label for a message from the event kinds it carries: what the quiet inbox, the briefing and
    the kind rules group mail by. The first of action required, event or booking, delivery, notification that
    any kind names; a message with no event is `info`. A kind the catalog does not hold counts as a
    notification."""
    found = {CATALOG.kinds[k].category if k in CATALOG.kinds else "notification" for k in kinds}
    return min(found, key=_CATEGORIES.index, default="info")


# ---- the storyline's own words about itself, for tasks ----------------------------------------------------


def task_title(key: str, *, who: str, ref: str | None, italian: bool) -> str:
    """The title of a task a playbook placed. `who`: the counterpart's name; `ref`: the storyline's own key
    as the mail wrote it (an order number), when it has one. The words around them are the kernel's
    (`locales/<locale>.toml`)."""
    locale = "it" if italian else "en"
    words = CATALOG.locales[locale]
    for pb in CATALOG.playbooks.values():
        labels = pb.labels.get(locale) or pb.labels["en"]
        if key in pb.actions and key in labels.actions:
            title = labels.actions[key].title.format(who=who or words.counterpart)
            return words.title.format(title=title, ref=ref) if ref else title
    raise KeyError(key)
