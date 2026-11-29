"""The catalog engine against the v0.1.6 engine: the same events must give the same `Replay` and the same
`Plan`, field for field, and the tables the catalog files hold must equal the Python tables they replaced.

The reference is `tests/playbooks_v016.py`, the module as it stood before the playbooks became data. The test
checks its hash, so the reference cannot drift. The events come from every fixture there is:
- A: `test_playbooks.py` runs its engine tests on both engines;
- B: the ten scenarios of `data/storylines_mini.jsonl`, each labelled storyline, with exact links and without;
- C: `data/parity_v016.jsonl`, every `(playbook, events)` the storyline tests replayed at v0.1.6 (ids, kinds,
  times and flags only);
- E: every sequence of up to three events over the kinds a playbook takes in;
- F: seeded random sequences over all 17 kinds, with equal times, instructions, new keys and appointment
  times.

The frozen engine knows one generic playbook, `conversation_request`; the catalog's is `matter`, the same
playbook widened. `matter` is compared with it on the four old kinds (every comparison below maps the name),
and `test_what_matter_adds_is_exactly_this` lists everything it has beyond that: three states, six kinds, six
rules, one action. The old kinds never reach the new states, which the replays here prove.
"""

import hashlib
import importlib.util
import itertools
import json
import random
import sys
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pisa.domain import playbooks as new
from pisa.services import storylines
from tests import playbooks_v016 as old

HERE = Path(__file__).parent
REFERENCE_SHA256 = "c6e07563d1062afe9ceb8995e92105339a5df316eb095dcf6b509c3c5fd2fd4e"
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
ALL = new.CATALOG.playbooks

# the one playbook that was renamed, and the parts `matter` has that `conversation_request` had not
NEW_NAME = {"conversation_request": "matter"}
OLD_NAME = {v: k for k, v in NEW_NAME.items()}
ADDED_STATES = ("awaiting", "offered", "dropped")
ADDED_KINDS = (
    "owner_request",
    "promise_to_owner",
    "offer_to_owner",
    "owner_offer",
    "done_for_owner",
    "declined",
)
ADDED_STARTS = ("owner_request", "promise_to_owner", "offer_to_owner", "owner_offer")

# An event as plain data: what both engines are built from.
Raw = dict[str, Any]


def raw(id: str, kind: str, at: datetime, **more: Any) -> Raw:
    base: Raw = {
        "id": id,
        "kind": kind,
        "at": at,
        "actor": "other",
        "debtor": "none",
        "hard": True,
        "when": None,
        "new_key": False,
        "injected": False,
    }
    return base | more


def old_events(events: Sequence[Raw]) -> list[old.Ev]:
    return [old.Ev(**e) for e in events]


def new_events(events: Sequence[Raw], trust: str = "owner") -> list[new.Ev]:
    # the v0.1.6 engine took the owner's closing word from any source: a source of the owner's own words
    return [new.Ev(**e, source_trust=trust) for e in events]


def old_result(playbook: str, events: Sequence[Raw]) -> tuple[Any, Any]:
    evs = old_events(events)
    rep = old.replay(playbook, evs)
    pl = old.plan(rep, evs)
    return (
        (
            rep.state,
            [(s.event_id, s.event, s.before, s.after) for s in rep.steps],
            [(h.event_id, h.event, h.to, h.why) for h in rep.held],
            rep.request_open,
            {"paid"} if rep.paid else set(),
            rep.last_at,
            rep.last_when,
            rep.seen,
        ),
        _plan_tuple(pl),
    )


def new_result(playbook: str, events: Sequence[Raw], trust: str = "owner") -> tuple[Any, Any]:
    evs = new_events(events, trust)
    rep = new.replay(playbook, evs)
    pl = new.plan(rep, evs)
    return (
        (
            rep.state,
            [(s.event_id, s.event, s.before, s.after) for s in rep.steps],
            [(h.event_id, h.event, h.to, h.why) for h in rep.held],
            rep.request_open,
            rep.flags,
            rep.last_at,
            rep.last_when,
            rep.seen,
        ),
        _plan_tuple(pl),
    )


def _plan_tuple(pl: Any) -> tuple[Any, ...]:
    return (
        pl.state,
        pl.next_action,
        pl.waiting_on,
        [(a.kind, a.key, a.status, a.evidence, a.after, a.before) for a in pl.actions],
        list(pl.effects),
    )


def assert_same(playbook: str, events: Sequence[Raw]) -> None:
    """`playbook` in either name: the old engine gets the old one, the catalog engine the new one."""
    got = new_result(NEW_NAME.get(playbook, playbook), events)
    assert got == old_result(OLD_NAME.get(playbook, playbook), events), (playbook, events)


# -- the reference itself ----------------------------------------------------------------------------------


def test_the_reference_is_the_frozen_v016_module() -> None:
    assert hashlib.sha256((HERE / "playbooks_v016.py").read_bytes()).hexdigest() == REFERENCE_SHA256


# -- the tables --------------------------------------------------------------------------------------------


def _from(rule: Any) -> frozenset[str | None]:
    return frozenset(None if s == "@new" else s for s in rule.from_)


def _without_added(states: frozenset[str | None]) -> frozenset[str | None]:
    return frozenset(x for x in states if x not in ADDED_STATES)


def test_the_five_playbooks_are_the_old_five() -> None:
    assert set(ALL) == set(new.PLAYBOOKS) == {NEW_NAME.get(n, n) for n in old.PLAYBOOKS}
    assert new.KEYLESS == {NEW_NAME.get(n, n) for n in old.KEYLESS}
    for oname in old.PLAYBOOKS:
        name = NEW_NAME.get(oname, oname)
        pb = ALL[name]
        grown = (
            name in OLD_NAME
        )  # `matter`: the old part is compared, the rest is listed in test_what_matter_adds
        assert tuple(s for s in pb.states if s not in ADDED_STATES) == old.STATES[oname], name
        assert set(pb.terminal) - ({"dropped"} if grown else set()) == old.TERMINAL[oname], name
        assert new.START_EVENTS[name] - (set(ADDED_STARTS) if grown else set()) == old.START_EVENTS[oname], (
            name
        )
        assert new.ACCEPTS[name] - (set(ADDED_KINDS) if grown else set()) == old.ACCEPTS[oname], name
        # the rules of the old kinds, in the old order: where they start from is old's, plus the new states
        got = [
            (r.event, r.to, _without_added(_from(r)), r.actor) for r in pb.rules if r.event not in ADDED_KINDS
        ]
        assert got == [(r.event, r.to, r.sources, r.actor) for r in old.RULES if r.playbook == oname], name
        want_wait = {s: w for (p, s), w in old._WAITING.items() if p == oname}  # pyright: ignore[reportPrivateUsage]
        assert {s: w for s, w in pb.waiting.items() if s not in ADDED_STATES} == want_wait, name
        assert storylines._PLAYBOOK_ENTITY[name] == pb.entity_kind, name  # pyright: ignore[reportPrivateUsage]


def test_what_matter_adds_is_exactly_this() -> None:
    """Everything `matter` has that `conversation_request` had not. It is the whole difference."""
    pb = ALL["matter"]
    assert pb.fallback and [n for n, p in ALL.items() if p.fallback] == ["matter"]
    assert tuple(s for s in pb.states if s in ADDED_STATES) == ADDED_STATES
    assert pb.terminal == {"resolved": "done", "dropped": "cancelled"}
    assert {s.event for s in pb.start} == {"request_to_owner", "owner_promise", *ADDED_STARTS}
    assert set(pb.kinds) == set(old.ACCEPTS["conversation_request"]) | set(ADDED_KINDS)
    assert {k: (d.act, d.author, d.category) for k, d in pb.kinds.items() if k in ADDED_KINDS} == {
        "owner_request": ("request", "owner", "info"),
        "promise_to_owner": ("promise", "counterpart", "notification"),
        "offer_to_owner": ("offer", "counterpart", "notification"),
        "owner_offer": ("offer", "owner", "info"),
        "done_for_owner": ("report_done", "counterpart", "notification"),
        "declined": ("refuse_or_cancel", "any", "notification"),
    }
    assert [(r.event, r.to, r.from_, r.actor) for r in pb.rules if r.event in ADDED_KINDS] == [
        ("owner_request", "awaiting", ("@new", "answered", "awaiting"), "owner"),
        ("promise_to_owner", "awaiting", ("@new", "answered", "awaiting"), "other"),
        ("offer_to_owner", "offered", ("@new",), "other"),
        ("owner_offer", "awaiting", ("@new",), "owner"),
        ("done_for_owner", "resolved", ("awaiting",), "other"),
        ("declined", "dropped", ("requested", "promised", "answered", "awaiting", "offered"), "any"),
    ]
    assert set(pb.actions) == {"reply", "answer_offer"} and pb.actions["answer_offer"].kind == "decide"
    assert [(p.state, p.key, p.source) for p in pb.placements if p.state in ADDED_STATES] == [
        ("offered", "answer_offer", "asked")
    ]
    assert pb.waiting == {"answered": "person", "awaiting": "person"}
    assert {s: [(e.kind, e.key) for e in rows] for s, rows in pb.effects.items() if s in ADDED_STATES} == {
        "awaiting": [("people", "waiting_on_person")],
        "offered": [("people", "person_waiting_on_owner")],
        "dropped": [],
    }


def test_the_placements_are_the_old_ones_in_order() -> None:
    for oname in old.PLAYBOOKS:
        name = NEW_NAME.get(oname, oname)
        pb = ALL[name]
        for state in pb.states:
            if state in ADDED_STATES:
                continue
            got = [
                (pb.actions[p.key].kind, p.key, p.source, p.when, p.after_days, p.within_days)
                for p in pb.placements
                if p.state == state and not p.when.startswith("flag:")
            ]
            want = [
                (p.kind, p.key, p.source, p.when, p.after_days, p.within_days)
                for p in old.PLACEMENTS.get((oname, state), ())
            ]
            assert got == want, (name, state)
    # the one placement that the old plan wrote by name (`paid`, in an ordered purchase) is now a row
    flagged = [(n, p.state, p.key, p.source) for n, pb in ALL.items() for p in pb.placements if ":" in p.when]
    assert flagged == [("purchase_delivery", "ordered", "payment_cleared", "later")]
    assert [p.key for p in ALL["purchase_delivery"].placements if p.state == "ordered"] == [
        "pay",
        "payment_cleared",
    ]


def test_the_unions_equal_the_old_lists_and_what_matter_adds() -> None:
    assert set(new.EVENT_KINDS) == set(old.EVENT_KINDS) | set(ADDED_KINDS)
    added_actions = {k: set(v) for k, v in old.ACTION_KEYS.items()}
    added_actions["decide"] = added_actions.get("decide", set()) | {"answer_offer"}
    assert {k: set(v) for k, v in new.ACTION_KEYS.items()} == added_actions
    assert {k: set(v) for k, v in new.EFFECT_KEYS.items()} == {k: set(v) for k, v in old.EFFECT_KEYS.items()}
    roles = {r for pb in ALL.values() for r in pb.roles}
    assert roles | {"none"} == set(old.WAITING_ON)
    tasks = {(a.kind, k) for pb in ALL.values() for k, a in pb.actions.items() if a.task}
    assert tasks == old.TASK_KEYS | {("decide", "answer_offer")}
    keys = {(a.kind, k) for pb in ALL.values() for k, a in pb.actions.items()}
    assert keys == {(kind, key) for kind, ks in old.ACTION_KEYS.items() for key in ks} | {
        ("decide", "answer_offer")
    }


def test_the_derived_support_table_equals_the_old_one_and_the_scorers() -> None:
    derived: dict[str, set[str]] = {}
    for pb in ALL.values():
        for state, events in pb.support.items():
            derived.setdefault(state, set()).update(events)
    want = {s: set(e) for s, e in old.SUPPORT.items()}
    want["resolved"] |= {"done_for_owner"}  # the old kinds support what they did; `matter` adds its own
    want |= {
        "awaiting": {"owner_request", "promise_to_owner", "owner_offer"},
        "offered": {"offer_to_owner"},
        "dropped": {"declined"},
    }
    assert derived == want
    spec = importlib.util.spec_from_file_location("score", HERE.parents[1] / "scripts" / "eval" / "score.py")
    assert spec is not None and spec.loader is not None
    score = importlib.util.module_from_spec(spec)
    sys.modules["score"] = score
    spec.loader.exec_module(score)
    assert {s: set(e) for s, e in score.SUPPORT.items()} == derived
    assert {n: list(pb.states) for n, pb in ALL.items()} == score.STATES
    assert {n: set(pb.terminal) for n, pb in ALL.items()} == score.TERMINAL


def test_the_effects_of_every_state_under_every_combination() -> None:
    for name, pb in ALL.items():
        for state in (*(s for s in pb.states if s not in ADDED_STATES), None):
            for confirm, send_info, pay in itertools.product((False, True), repeat=3):
                tasks = {k for k, on in (("confirm", confirm), ("send_info", send_info), ("pay", pay)) if on}
                got = list(new._effects(pb, state, tasks))  # pyright: ignore[reportPrivateUsage]
                want = old._effects(
                    OLD_NAME.get(name, name), state, confirm=confirm, send_info=send_info, pay=pay
                )  # pyright: ignore[reportPrivateUsage]
                assert got == want, (name, state, tasks)
    assert old._effects("nothing", "x", confirm=True, send_info=True, pay=True) == []  # pyright: ignore[reportPrivateUsage]


def test_the_small_functions() -> None:
    for kind, key in sorted(old.TASK_KEYS | {(k, x) for k, ks in old.ACTION_KEYS.items() for x in ks}):
        for source in ("asked", "playbook", "effect", "later"):
            assert new.action_status(kind, key, source) == old.action_status(kind, key, source)
    # one coarse label for every set of kinds
    kinds = old.EVENT_KINDS
    for mask in range(1 << len(kinds)):
        picked = [k for i, k in enumerate(kinds) if mask >> i & 1]
        assert new.mail_category(picked) == old.mail_category(picked), picked
    # whether a state closes, and how
    for name, pb in ALL.items():
        for state in (*(s for s in pb.states if s not in ADDED_STATES), None):
            assert new.is_terminal(name, state) == old.is_terminal(state)
            was = "open"
            if state in old.TERMINAL.get(OLD_NAME.get(name, name), ()):
                was = "cancelled" if state in ("cancelled", "refused") else "done"
            assert new.outcome(name, state) == was
    assert new.outcome("matter", "dropped") == "cancelled" and new.is_terminal("matter", "dropped")
    assert new.outcome("matter", "awaiting") == new.outcome("matter", "offered") == "open"
    assert new.outcome("nothing", "delivered") == "open" and not new.is_terminal("nothing", "delivered")
    # which playbook a starting event opens: the model's pick when it may start it, else its kind and debtor
    for kind, debtor, hint in itertools.product(old.EVENT_KINDS, old.DEBTORS, (None, *old.PLAYBOOKS)):
        was = _old_playbook_for(kind, debtor, hint)
        assert new.opens(kind, debtor, NEW_NAME.get(hint or "", hint)) == NEW_NAME.get(was or "", was), (
            kind,
            debtor,
            hint,
        )
    # the titles of the tasks
    for key, (en, it) in old.TITLES.items():
        for italian, who, ref in itertools.product((False, True), ("", "Ada"), (None, "ORD-1")):
            assert new.task_title(key, who=who, ref=ref, italian=italian) == old.task_title(
                key, who=who, ref=ref, italian=italian
            )
        assert en and it
    with pytest.raises(KeyError):
        new.task_title("parcel_delivered", who="", ref=None, italian=False)


def _old_playbook_for(kind: str, debtor: str, hint: str | None) -> str | None:
    """`services/storylines._playbook_for` as it was, with its three inputs."""
    if hint in old.PLAYBOOKS and kind in old.START_EVENTS[hint]:  # type: ignore[index]
        return hint
    if kind == "order_placed":
        return "marketplace_sale" if debtor == "owner" else "purchase_delivery"
    for pb in old.PLAYBOOKS:
        if kind in old.START_EVENTS[pb]:
            return pb
    return None


# -- B: the labelled scenarios -----------------------------------------------------------------------------


def _scenario_storylines() -> Iterator[tuple[str, str, list[Raw], dict[str, Any]]]:
    for line in (HERE / "data" / "storylines_mini.jsonl").read_text().splitlines():
        sc = json.loads(line)
        owner = {sc["owner"]["address"], *sc["owner"].get("aliases", [])}
        items = {i["id"]: i for i in sc["items"]}
        for label in sc["labels"]["storylines"]:
            events: list[Raw] = []
            for n, ev in enumerate(e for e in sc["labels"]["events"] if e["item_id"] in label["items"]):
                item = items[ev["item_id"]]
                if item["type"] == "chat":
                    actor = "owner"
                else:
                    address = item["from"].rsplit("<", 1)[-1].rstrip(">")
                    actor = "owner" if address in owner else "other"
                at = datetime.fromisoformat(item["date"])
                # the labels carry no appointment time: a later one for each event stands in for it
                when = at + timedelta(days=30 + n) if ev["kind"] == "appointment" else None
                events.append(raw(ev["item_id"], ev["kind"], at, actor=actor, debtor=ev["debtor"], when=when))
            yield sc["id"], label["playbook"], events, label


def test_the_labelled_scenarios_replay_the_same() -> None:
    seen = 0
    for sid, playbook, events, label in _scenario_storylines():
        seen += 1
        for hard in (True, False):
            assert_same(playbook, [e | {"hard": hard} for e in events])
        # and the catalog engine agrees with the labels where the old one did: equal but wrong cannot pass
        rep, pl = new_result(playbook, events)
        assert rep[0] == label["state"], (sid, label["id"])
        assert (pl[1], pl[2]) == (label["next_action"], label["waiting_on"]), (sid, label["id"])
        assert {(a[0], a[1], a[2]) for a in pl[3]} == {
            (a["kind"], a["key"], a["status"]) for a in label["actions"]
        }, (sid, label["id"])
        assert set(pl[4]) == {(e["kind"], e["key"]) for e in label["effects"] if e["kind"] != "risk"}, (
            sid,
            label["id"],
        )
    assert seen == 11


# -- C: what the storyline tests replayed at v0.1.6 --------------------------------------------------------


def test_every_replay_the_storyline_tests_made_at_v016() -> None:
    n = 0
    for line in (HERE / "data" / "parity_v016.jsonl").read_text().splitlines():
        row = json.loads(line)
        events = [
            raw(
                e["id"],
                e["kind"],
                datetime.fromisoformat(e["at"]),
                actor=e["actor"],
                debtor=e["debtor"],
                hard=e["hard"],
                when=datetime.fromisoformat(e["when"]) if e["when"] else None,
                new_key=e["new_key"],
                injected=e["injected"],
            )
            for e in row["events"]
        ]
        assert_same(row["playbook"], events)
        n += 1
    assert n >= 100


# -- E and F: generated ------------------------------------------------------------------------------------


def test_every_short_sequence_of_the_kinds_a_playbook_takes_in() -> None:
    """E: all sequences of up to three events, over the kinds the playbook takes in, the actor, the debtor and
    whether the link is exact (the same for the whole sequence: F mixes it)."""
    for name in old.PLAYBOOKS:
        kinds = sorted(old.ACCEPTS[name])
        options = list(itertools.product(kinds, ("owner", "other"), ("owner", "none")))
        for length in (1, 2, 3):
            for combo in itertools.product(options, repeat=length):
                for hard in (True, False):
                    events = [
                        raw(f"e{i}", k, T0 + timedelta(minutes=10 * i), actor=a, debtor=d, hard=hard)
                        for i, (k, a, d) in enumerate(combo)
                    ]
                    assert_same(name, events)


def _random_sequence(rng: random.Random) -> list[Raw]:
    t1, t2 = T0 + timedelta(days=9), T0 + timedelta(days=11)
    events = []
    for i in range(rng.randint(1, 8)):
        events.append(
            raw(
                f"e{i}",
                rng.choice(old.EVENT_KINDS),
                T0 + timedelta(minutes=rng.choice((0, 0, 5, 10, 20))),  # equal times on purpose
                actor=rng.choice(("owner", "other")),
                debtor=rng.choice(old.DEBTORS),
                hard=rng.random() < 0.7,
                when=rng.choice((None, None, t1, t2)),
                new_key=rng.random() < 0.15,
                injected=rng.random() < 0.1,
            )
        )
    return events


@pytest.mark.parametrize("playbook", old.PLAYBOOKS)
def test_random_sequences_over_all_the_kinds(playbook: str) -> None:
    """F: 20,000 seeded sequences of up to eight events over all 17 kinds (so kinds a playbook does not take
    in are covered), in any order of arrival."""
    rng = random.Random(f"parity-{playbook}")  # noqa: S311
    for _ in range(20_000):
        assert_same(playbook, _random_sequence(rng))


# -- what the catalog changed on purpose -------------------------------------------------------------------


def test_the_only_difference_is_the_closing_word_from_a_source_that_is_not_the_users() -> None:
    """The v0.1.6 engine let the user's own `acknowledged` resolve a conversation whatever the source. The
    catalog engine asks for a source whose trust is `owner`. Everywhere else the two agree, with any trust."""
    rng = random.Random("trust")  # noqa: S311
    differing = 0
    for _ in range(5_000):
        playbook = rng.choice(old.PLAYBOOKS)
        events = _random_sequence(rng)
        if new_result(NEW_NAME.get(playbook, playbook), events, "known_sender") != old_result(
            playbook, events
        ):
            differing += 1
            assert playbook == "conversation_request"  # the old name: the catalog's is `matter`
            assert any(e["kind"] == "acknowledged" and e["actor"] == "owner" for e in events)
    assert differing > 0
