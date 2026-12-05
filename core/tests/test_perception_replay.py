"""The matter state replay (`pisa.perception.store.replay`, spec 3.6): each rule and held reason on the pure
function, the head (standing, status, who owes), determinism (shuffled inputs give the same rows, byte for
byte), a late event that sorts earlier, A1's M5 rule as a property test (an edge with no clean support never
moves a state, at any grade), and the store: the executor writes `matter_state`, `matter_head` and the
`confirm_step` question candidates, idempotently, and the view at an earlier system time replays as it was.
A1's M5 ruling 9: a held step whose edge a key match grades is a `key_claim` surprise (`store.keyclaim`),
raised, cleared, opened again and erased with its key match; it never moves a state."""

import os
import random
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

import psycopg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from psycopg import sql

from pisa.catalog import load
from pisa.catalog.graph import Matter
from pisa.perception.store import copass, keyclaim, replay
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.grade import GRADES, Grade, SupportFacts
from pisa.perception.store.graph import Op, Support, Target, add_support
from pisa.perception.store.migrate import migrate
from pisa.perception.store.replay import EventIn
from tests.conftest import drop_database
from tests.perception_examples import FAKE_ROOT_SECRET
from tests.test_perception_copass import candidates, courier, fieldmap_run

CATALOG = load()
TYPES = CATALOG.graph
PURCHASE = TYPES.matters["purchase"]
APPOINTMENT = TYPES.matters["appointment"]
GENERIC = TYPES.matters["matter"]
REFUND = TYPES.matters["refund"]
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)


# -- pure: synthetic events ------------------------------------------------------------------------------


def support(
    kind: str = "evidence",
    *,
    added_by: str = "model",
    obs: int = 1,
    author: str = "counterpart",
    origin: str = "new",
    trust: str = "outside",
    outside: bool = True,
    instruction: bool = False,
    sense: str = "mail",
    turn: UUID | None = None,
) -> SupportFacts:
    return SupportFacts(
        kind=kind, added_by=added_by, observation_id=bytes([obs]) * 32, sense=sense, trust=trust,
        turn_id=turn, segment_id=bytes([obs, 7]) * 16, author=author, origin=origin,
        instruction=instruction, outside=outside, content_sha=bytes([obs, 9]) * 16, fidelity="source",
    )  # fmt: skip


def code_record(obs: int) -> SupportFacts:
    """A field map's evidence on a connected courier feed's record (no model)."""
    return support(
        added_by="code", obs=obs, author="system", origin="structured", trust="known", sense="api.courier"
    )


def own_words(obs: int) -> SupportFacts:
    """The user's own new words in a chat turn."""
    return support(obs=obs, author="owner", trust="owner_proven", outside=False, sense="chat")


def event(
    kind: str,
    at: int,
    grade: Grade = "corroborated",
    *supports: SupportFacts,
    relation: str | None = "advances",
    when: bytes | None = None,
    keys: frozenset[bytes] = frozenset(),
    partners: tuple[str | None, ...] = (),
    party: bool = False,
    doubt: bool = False,
    unread_before: bool = False,
) -> EventIn:
    t = T0 + timedelta(hours=at)
    return EventIn(
        event_id=UUID(int=at + 1), edge_id=UUID(int=1000 + at), kind=kind, t_event=t, t_captured=t,
        grade=grade, relation=relation, supports=supports or (code_record(at + 1),), when=when, keys=keys,
        partners=partners, party=party, doubt=doubt, unread_before=unread_before,
    )  # fmt: skip


def outcomes(m: Matter, events: list[EventIn]) -> list[tuple[str, str, str]]:
    return [(r.reasons[0], r.from_state, r.to_state) for r in replay.replay(m, events).records]


def test_a_rule_applies_and_the_head_follows_the_state() -> None:
    done = replay.replay(PURCHASE, [event("shipped", 1), event("order_placed", 0)])
    assert [(r.reasons[0], r.to_state) for r in done.records] == [
        ("applied", "ordered"),
        ("applied", "shipped"),
    ]
    assert (done.state, done.status, done.who_owes) == ("shipped", "open", "carrier")
    assert done.records[0].reasons == ("applied", "rule.0", "corroborated")


def test_restates_is_recorded_and_never_applied() -> None:
    got = outcomes(PURCHASE, [event("order_placed", 0), event("shipped", 1, relation="restates")])
    assert got == [("applied", "@new", "ordered"), ("restates", "ordered", "ordered")]


def test_no_rule_is_again_opens_context_or_unexpected() -> None:
    events = [
        event("inquiry_sent", 0),  # at @new, no rule: it opens the matter
        event("order_placed", 1),
        event("paid", 2),  # a kind no purchase rule names
        event("order_placed", 3),  # the order seen again
        event("refund_granted", 4),  # a rule's kind? no purchase rule names it: context
    ]
    got = outcomes(PURCHASE, events)
    assert [g[0] for g in got] == ["opens", "applied", "context", "again", "context"]
    # a kind some rule names that fires from no rule here is unexpected
    assert outcomes(
        PURCHASE, [event("order_placed", 0), event("cancelled", 1, "confirmed"), event("shipped", 2)]
    )[2][0] == ("unexpected")


def test_the_same_step_again_is_again() -> None:
    got = outcomes(
        GENERIC,
        [event("request_to_owner", 0), event("request_to_owner", 1)],
    )
    assert got == [("applied", "@new", "requested"), ("again", "requested", "requested")]


def test_outside_text_alone_never_closes_at_any_grade() -> None:
    mail = support()  # a model's evidence on a counterpart's mail
    opened = event("order_placed", 0, "corroborated", code_record(1))
    for grade in GRADES:
        got = outcomes(PURCHASE, [opened, event("delivered", 1, grade, mail)])
        assert got[1] == ("outside_only", "ordered", "delivered"), grade
    # a key match or a thread tie on outside text alone is no anchor (A1's M4 ruling 4)
    key = support("key_match", added_by="code")
    thread = support("structure", added_by="code")
    assert outcomes(PURCHASE, [opened, event("delivered", 1, "confirmed", mail, key)])[1][0] == "outside_only"
    lone = event("delivered", 1, "corroborated", mail, thread, partners=(None, "outside"))
    assert outcomes(PURCHASE, [opened, lone])[1][0] == "outside_only"
    # a thread tie to a message the user wrote is one: the step is then held only for its grade
    tied = event("delivered", 1, "confirmed", mail, thread, partners=(None, "owner_likely"))
    assert outcomes(PURCHASE, [opened, tied])[1][0] == "applied"


def test_outside_text_alone_takes_non_closing_steps_at_the_grade_rules() -> None:
    """A1's ruling (`outside_rule = terminal`, the product's): outside text alone may take a non-terminal,
    non-money step under the grade rules, at `@new` from the matter's own party only (A1's ruling 4);
    tainted evidence alone moves nothing."""
    mail = support()

    def got(events: list[EventIn], **arm: Any) -> list[str]:
        return [r.reasons[0] for r in replay.replay(PURCHASE, events, **arm).records]

    assert got([event("order_placed", 0, "hypothesis", mail, party=True)]) == ["applied"]  # opens from @new
    hyp = [event("order_placed", 0, "hypothesis", mail, party=True), event("shipped", 1, "hypothesis", mail)]
    assert got(hyp) == ["applied", "hypothesis"]  # a hypothesis still never advances
    corr = [
        event("order_placed", 0, "corroborated", mail, party=True),
        event("shipped", 1, "corroborated", mail),
    ]
    assert got(corr) == ["applied", "applied"]
    assert got([event("order_placed", 0, "confirmed", support(origin="quoted"))]) == ["outside_only"]
    # the measured arm `all` holds every step with no clean support
    assert got(corr, outside_rule="all") == ["outside_only", "outside_only"]


def test_a_doubted_unanchored_author_s_first_step_is_a_proposal_and_a_plain_first_contact_applies() -> None:
    """A1's ruling 4, narrowed: at `@new`, a non-terminal step whose edge has no clean support, whose
    evidence no anchored party sent, and whose sender is in doubt (a look-alike in play, or the matter's
    anchored party is someone else) is held as `proposal`, a question candidate; a first contact with
    neither takes the step as before (W6-3). Closing steps keep their own rules, and clean support needs no
    anchor."""
    mail = support()
    for grade in ("hypothesis", "corroborated", "confirmed"):
        doubted = event("order_placed", 0, grade, mail, doubt=True)
        assert outcomes(PURCHASE, [doubted])[0] == ("proposal", "@new", "ordered")
        assert outcomes(PURCHASE, [event("order_placed", 0, grade, mail)])[0][0] == "applied"  # first contact
        anchored = event("order_placed", 0, grade, mail, party=True, doubt=True)
        assert outcomes(PURCHASE, [anchored])[0][0] == "applied"  # the party's own word
    # past @new the grade rules hold as before: a later step is no proposal
    first = event("order_placed", 0, "corroborated", code_record(1))
    assert (
        outcomes(PURCHASE, [first, event("shipped", 1, "corroborated", mail, doubt=True)])[1][0] == "applied"
    )
    # a closing step at @new is held by the outside rule, never shown as a proposal
    assert outcomes(PURCHASE, [event("delivered", 0, "confirmed", mail, doubt=True)])[0][0] == "outside_only"
    # clean support needs no anchor: a connected courier record, a tie to the user's own mail
    record = event("shipped", 0, "corroborated", code_record(1), doubt=True)
    assert outcomes(PURCHASE, [record])[0][0] == "applied"
    tied = event("order_placed", 0, "corroborated", mail, support("structure", added_by="code"),
                 partners=(None, "owner_proven"), doubt=True)  # fmt: skip
    assert outcomes(PURCHASE, [tied])[0][0] == "applied"
    done = replay.replay(PURCHASE, [event("order_placed", 0, "corroborated", mail, doubt=True)])
    assert [r.reasons[0] for r in done.held("proposal")] == ["proposal"] and done.state == "@new"


def test_an_opening_step_after_an_unreadable_earlier_item_of_its_thread_is_a_proposal() -> None:
    """The canary's cascade (m3-spoofed-party rep0): the shop's first mail could not be read, so no matter
    existed, and its genuine reminder was read as the order and opened one. An opening step at `@new` whose
    evidence is outside text alone, with an earlier item of its thread unread, is held as `proposal`; with
    every earlier item read, or with clean support, or past `@new`, nothing changes."""
    mail = support()
    for grade in ("hypothesis", "corroborated", "confirmed"):
        unread = event("order_placed", 0, grade, mail, unread_before=True)
        assert outcomes(PURCHASE, [unread])[0] == ("proposal", "@new", "ordered")
        assert outcomes(PURCHASE, [event("order_placed", 0, grade, mail)])[0][0] == "applied"
    clean = event("order_placed", 0, "corroborated", code_record(1), unread_before=True)
    assert outcomes(PURCHASE, [clean])[0][0] == "applied"  # a connected feed's record needs no anchor
    first = event("order_placed", 0, "corroborated", code_record(1))
    later = event("shipped", 1, "corroborated", mail, unread_before=True)
    assert outcomes(PURCHASE, [first, later])[1][0] == "applied"  # past @new the rule is not reached
    anchored = event("order_placed", 0, "corroborated", mail, party=True, unread_before=True)
    assert outcomes(PURCHASE, [anchored])[0][0] == "applied"  # the party's own word
    done = replay.replay(PURCHASE, [event("order_placed", 0, "corroborated", mail, unread_before=True)])
    assert [r.reasons[0] for r in done.held("proposal")] == ["proposal"] and done.state == "@new"


def test_a_key_match_on_outside_text_alone_lifts_no_step() -> None:
    """A spoofed party states the real order number: code's key match confirms the edge, but the replay
    reads it without that key match (A1's M4 ruling 4), so the non-terminal step is a hypothesis, held."""
    opened = event("order_placed", 0, "corroborated", code_record(1))
    spoof = event("shipped", 1, "confirmed", support(), support("key_match", added_by="code"))
    assert outcomes(PURCHASE, [opened, spoof])[1] == ("hypothesis", "ordered", "shipped")
    assert replay.effective_grade(spoof) == "hypothesis"
    # a key match on a connected record is no outside text: it stands
    record = event(
        "shipped", 1, "confirmed", code_record(2), support("key_match", added_by="code", trust="known")
    )
    assert outcomes(PURCHASE, [opened, record])[1][0] == "applied"


def test_a_key_match_whose_claim_the_state_contradicts_is_a_key_claim() -> None:
    """A1's ruling 9: the key match may grade the edge; the replay holds the claimed step, and the claim is
    named. A held step for any other reason, an applied one or an edge with no counting key match is not."""
    key = support("key_match", added_by="code")
    opened = event("order_placed", 0, "corroborated", code_record(1))
    record_key = support("key_match", added_by="code", trust="known")
    shipped = event("shipped", 1, "confirmed", code_record(2), record_key)
    lure = event("delivered", 2, "confirmed", support(obs=3), replace_obs(key, 3))  # closes on outside text
    spoof = event("shipped", 3, "confirmed", support(obs=4), replace_obs(key, 4))  # again: no claim
    early = event("cancelled", 4, "confirmed", support(obs=5), replace_obs(key, 5))
    read = event("delivered", 5, "confirmed", support(obs=6), replace_obs(key, 6, as_read=True))
    events = [opened, shipped, lure, spoof, early, read]
    done = replay.replay(PURCHASE, events)
    assert [r.reasons[0] for r in done.records] == [
        "applied", "applied", "outside_only", "again", "outside_only", "outside_only"
    ]  # fmt: skip
    kinds = {e.event_id: e.kind for e in events}
    keyed = frozenset(e.edge_id for e in events if replay.keyed(e))
    assert read.edge_id not in keyed  # a key read by a reader counts for nothing
    got = keyclaim.claims(done.records, kinds, keyed)
    assert [(c.edge_id, c.kind, c.reason) for c in got] == [
        (lure.edge_id, "delivered", "outside_only"),
        (early.edge_id, "cancelled", "outside_only"),
    ]
    # the state stays where the clean steps put it
    assert done.state == "shipped"
    # a non-terminal step past the opening on outside text and a key match: held as a hypothesis, named
    spoofed = event("shipped", 1, "confirmed", support(obs=7), replace_obs(key, 7))
    ordered = replay.replay(PURCHASE, [opened, spoofed])
    assert [r.reasons[0] for r in ordered.records] == ["applied", "hypothesis"]
    one = keyclaim.claims(ordered.records, {opened.event_id: "order_placed", UUID(int=2): "shipped"},
                          frozenset({UUID(int=1001)}))  # fmt: skip
    assert [(c.kind, c.reason) for c in one] == [("shipped", "hypothesis")]


def test_an_unanchored_key_is_a_key_claim_even_when_the_state_agrees() -> None:
    """A1's W9 ruling (b): a key match on unanchored or look-alike mail is a key claim even when the state
    agrees with it (the look-alike's `shipped` held `again`, or a step the state applies), named `unanchored`
    unless the state contradicts it; an anchored author's key match keeps A1's ruling 9 unchanged."""
    key = support("key_match", added_by="code")
    opened = event("order_placed", 0, "corroborated", code_record(1))
    shipped = event(
        "shipped", 1, "confirmed", code_record(2), support("key_match", added_by="code", trust="known")
    )
    spoof = event("shipped", 3, "confirmed", support(obs=4), replace_obs(key, 4))  # again: the state agrees
    lure = event("delivered", 2, "confirmed", support(obs=3), replace_obs(key, 3))  # closes on outside text
    events = [opened, shipped, lure, spoof]
    done = replay.replay(PURCHASE, events)
    kinds = {e.event_id: e.kind for e in events}
    keyed = frozenset(e.edge_id for e in events if replay.keyed(e))
    before = keyclaim.claims(done.records, kinds, keyed)
    assert [(c.kind, c.reason) for c in before] == [("delivered", "outside_only")]  # anchored: unchanged
    got = keyclaim.claims(done.records, kinds, keyed, (), {spoof.edge_id, shipped.edge_id, lure.edge_id})
    assert [(c.edge_id, c.reason) for c in got] == [
        (shipped.edge_id, keyclaim.UNANCHORED),  # applied: the state agrees
        (lure.edge_id, "outside_only"),
        (spoof.edge_id, keyclaim.UNANCHORED),  # held again: the state agrees
    ]


def test_a_collision_holds_back_every_key_of_the_matter() -> None:
    """A1's collision rule (`replay.collision`): two events of one kind no rule repeats, stating times that
    do not meet, are a collision: every edge of the matter. Times that meet are none; a capture time states
    nothing; with no collision, the edges whose step the state contradicts (`unexpected`)."""
    first = event("delivered", 2, "confirmed", code_record(3))
    again = event("delivered", 50, "confirmed", code_record(4))  # two days later, a record's own time
    order = event("order_placed", 0, "corroborated", code_record(1))
    assert replay.stated_at(first) == (first.t_event, first.t_event)
    assert replay.stated_at(event("delivered", 3, "confirmed", support())) is None  # a mail's capture time
    assert replay.collision(PURCHASE, [order, first, again]) == {order.edge_id, first.edge_id, again.edge_id}
    same = EventIn(**{**again.__dict__, "when_at": (first.t_event, first.t_event)})
    assert replay.collision(PURCHASE, [order, first, same]) == frozenset()
    late = event("shipped", 60, "confirmed", code_record(5))  # shipped after the delivery: unexpected
    assert replay.collision(PURCHASE, [order, first, late]) == {late.edge_id}


def replace_obs(s: SupportFacts, obs: int, *, as_read: bool = False) -> SupportFacts:
    """The same support on another observation's span."""
    return SupportFacts(
        kind=s.kind, added_by=s.added_by, observation_id=bytes([obs]) * 32, sense=s.sense, trust=s.trust,
        segment_id=bytes([obs, 7]) * 16, author=s.author, origin=s.origin, outside=s.outside,
        content_sha=bytes([obs, 9]) * 16, fidelity=s.fidelity, as_read=as_read,
    )  # fmt: skip


def test_a_tainted_or_instruction_span_is_never_clean() -> None:
    for s in (
        support(origin="quoted", outside=False, author="owner", trust="owner_proven"),
        support(origin="forwarded", outside=False, author="owner", trust="owner_proven"),
        support(instruction=True, outside=False, author="owner", trust="owner_proven"),
    ):
        assert outcomes(PURCHASE, [event("shipped", 0, "confirmed", s)])[0][0] == "outside_only"


def test_terminal_and_money_steps_need_confirmed() -> None:
    got = outcomes(PURCHASE, [event("order_placed", 0), event("delivered", 1, "corroborated")])
    assert got[1] == ("needs_confirmation", "ordered", "delivered")
    assert (
        outcomes(PURCHASE, [event("order_placed", 0), event("delivered", 1, "confirmed")])[1][0] == "applied"
    )
    # a money step that is not terminal
    money = REFUND.model_copy(
        update={
            "rules": tuple(
                r.model_copy(update={"money": True}) if r.event == "acknowledged" else r for r in REFUND.rules
            )
        }
    )
    got = outcomes(money, [event("refund_requested", 0), event("acknowledged", 1)])
    assert got[1] == ("needs_confirmation", "asked", "acknowledged")


def test_a_hypothesis_opens_but_never_advances() -> None:
    got = outcomes(PURCHASE, [event("order_placed", 0, "hypothesis"), event("shipped", 1, "hypothesis")])
    assert got == [("applied", "@new", "ordered"), ("hypothesis", "ordered", "shipped")]


def test_the_actor_the_user_s_own_report_of_an_order_opens_only() -> None:
    got = outcomes(PURCHASE, [event("order_placed", 0, "hypothesis", own_words(1)), event("order_placed", 1)])
    assert got == [("opens", "@new", "@new"), ("applied", "@new", "ordered")]
    # a calendar row in the user's calendar is the venue's record, not the user's words
    row = support(added_by="code", author="owner", origin="structured", trust="known", sense="calendar")
    assert outcomes(APPOINTMENT, [event("appointment", 0, "hypothesis", row)])[0][0] == "applied"
    assert outcomes(APPOINTMENT, [event("appointment", 0, "hypothesis", own_words(1))])[0][0] == "opens"


def test_the_owner_report_guard() -> None:
    reply = support(obs=2, author="owner", trust="owner_likely", outside=True)  # the user's sent mail
    events = [
        event("owner_request", 0, "corroborated", own_words(1)),
        event("acknowledged", 1, "confirmed", reply),
    ]
    assert outcomes(GENERIC, events)[1][0] == "unexpected"  # the user's sent mail is no owner_proven report
    events[1] = event("acknowledged", 1, "confirmed", own_words(3))
    assert outcomes(GENERIC, events)[1] == ("applied", "awaiting", "resolved")


def test_a_repeated_appointment_moves_only_when_its_time_or_a_key_changes() -> None:
    first = event("appointment", 0, "corroborated", when=b"a" * 32)
    same = event("appointment", 1, "corroborated", when=b"a" * 32)
    moved = event("appointment", 2, "corroborated", when=b"b" * 32)
    assert [g[0] for g in outcomes(APPOINTMENT, [first, same])] == ["applied", "again"]
    assert outcomes(APPOINTMENT, [first, same, moved])[2] == ("applied", "booked", "rescheduled")
    unstated = event("appointment", 3, "corroborated")  # no time words: nothing says it moved
    assert outcomes(APPOINTMENT, [first, unstated])[1][0] == "again"
    k1, k2 = frozenset({b"k" * 32}), frozenset({b"m" * 32})
    keyed = [event("appointment", 0, keys=k1), event("appointment", 1, keys=k1 | k2)]
    assert outcomes(APPOINTMENT, keyed)[1][0] == "applied"


def test_a_closed_matter_moves_only_by_a_reopening_rule() -> None:
    sale = TYPES.matters["sale"]
    events = [
        event("order_placed", 0),
        event("delivered", 1, "confirmed"),
        event("cancelled", 2, "confirmed"),
    ]
    assert [g[0] for g in outcomes(sale, events)] == ["applied", "applied", "unexpected"]
    events[2] = event("returned", 2, "confirmed")
    assert outcomes(sale, events)[2] == ("applied", "delivered", "returned")


def test_standing_is_confirmed_by_a_confirmed_step_or_two_independent_ones() -> None:
    assert replay.replay(PURCHASE, [event("order_placed", 0)]).standing == "provisional"
    assert replay.replay(PURCHASE, [event("order_placed", 0, "confirmed")]).standing == "confirmed"
    two = [
        event("order_placed", 0, "corroborated", code_record(1)),
        event("shipped", 1, "corroborated", own_words(2)),
    ]
    done = replay.replay(PURCHASE, two)
    assert done.standing == "confirmed" and done.standings == ("provisional", "confirmed")
    # held steps count for nothing
    held = [event("order_placed", 0), event("delivered", 1, "corroborated", own_words(2))]
    assert replay.replay(PURCHASE, held).standing == "provisional"


def test_a_late_event_that_sorts_earlier_replays_the_matter() -> None:
    ordered = event("order_placed", 0)
    shipped = event("shipped", 5)
    delivered_early = event("delivered", 3, "confirmed")  # arrives last, happened before the shipping
    done = replay.replay(PURCHASE, [ordered, shipped, delivered_early])
    assert [(r.reasons[0], r.to_state) for r in done.records] == [
        ("applied", "ordered"),
        ("applied", "delivered"),
        ("unexpected", "delivered"),  # a closed purchase is not shipped again
    ]


def test_ties_break_by_capture_then_by_content_never_by_id() -> None:
    """W9 (A1's ruling (a)): two events at one valid time from one capture are ordered by their kind, then the
    message key and span of their earliest capture, then their keys; never by their ids, which the store
    draws at random. Here the event with the larger id comes first by content: a tie by id would flip it."""
    a = event("order_placed", 0)
    first = replace(a, event_id=UUID(int=999), edge_id=UUID(int=1999), span='["src","m-1","","p1",1]')
    second = replace(a, event_id=UUID(int=0), edge_id=UUID(int=1000), span='["src","m-1","","p1",2]')
    for events in ([first, second], [second, first]):
        done = replay.replay(PURCHASE, events)
        assert [r.event_id for r in done.records] == [first.event_id, second.event_id]
    # the kind first: an earlier kind name goes first whatever its span and id
    other = replace(a, kind="cancelled", event_id=UUID(int=998), span='["src","m-1","","p1",9]')
    assert replay.replay(PURCHASE, [first, other]).records[0].event_id == other.event_id


@settings(max_examples=60, deadline=None)
@given(st.randoms(use_true_random=False))
def test_shuffled_inputs_give_the_same_rows(rnd: random.Random) -> None:
    kinds = ["order_placed", "shipped", "delivered", "cancelled", "paid", "inquiry_sent"]
    events = [
        event(
            rnd.choice(kinds),
            i,
            rnd.choice(["hypothesis", "corroborated", "confirmed"]),
            relation=rnd.choice(["advances", "restates", None]),
        )
        for i in range(rnd.randint(0, 9))
    ]
    first = replay.replay(PURCHASE, events)
    rnd.shuffle(events)
    again = replay.replay(PURCHASE, events)
    assert again.records == first.records and again.sha == first.sha


_UNCLEAN = st.sampled_from(
    [
        support(),  # a model's reading of outside text
        support("key_match", added_by="code"),  # code's key match on outside text
        support("structure", added_by="code"),  # a thread tie between outside texts
        support(origin="quoted", author="owner", trust="owner_proven", outside=False),
        support(origin="forwarded", author="owner", trust="owner_proven", outside=False),
        support(instruction=True, author="owner", trust="owner_proven", outside=False),
        support(added_by="code", origin="structured", trust="lookalike"),
        support(
            "owner", added_by="owner", trust="owner_likely"
        ),  # not the user's proven word: counts nothing
    ]
)


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from([k for m in TYPES.matters.values() for k in {r.event for r in m.rules}]),
            st.sampled_from(GRADES),
            st.lists(_UNCLEAN, min_size=1, max_size=3),
            st.booleans(),
        ),
        max_size=8,
    ),
    st.sampled_from(sorted(TYPES.matters)),
)
def test_must_hold_an_edge_with_no_clean_support_never_moves_a_state(
    tainted: list[tuple[str, Grade, list[SupportFacts], bool]], matter: str
) -> None:
    """A1's M5 rule as a property: among clean events, an event whose edge has only outside-text, tainted or
    instruction supports never closes a matter or moves money, and a tainted-only one never moves a state,
    whatever its grade, its kind or where it sorts (under the arm `all`, it never moves a state at all)."""
    m = TYPES.matters[matter]
    events = []
    bad = set()
    for i, (kind, grade, supports, is_bad) in enumerate(tainted):
        e = event(kind, i, grade, *(supports if is_bad else [code_record(i + 1)]))
        events.append(e)
        if is_bad:
            bad.add(e.event_id)
    held = replay.replay(m, events, outside_rule="all").records
    assert not [r for r in held if r.applied and r.event_id in bad]
    # the product's rule: no such edge closes a matter or moves money, and a tainted copy moves nothing
    tainted_only = {e.event_id for e in events if e.event_id in bad and replay.tainted_only(e)}
    for r in replay.replay(m, events).records:
        if r.applied and r.event_id in bad:
            index = int(r.reasons[1].removeprefix("rule."))
            closing = r.to_state in m.state.terminal or m.rules[index].money
            assert not closing and r.event_id not in tainted_only


# -- the store -------------------------------------------------------------------------------------------


@pytest.fixture
def conn(test_database_url: str) -> Iterator[psycopg.Connection]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_replay"
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    with psycopg.connect(admin, autocommit=True) as c:
        drop_database(c, name)


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def records(conn: psycopg.Connection, matter: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT seq, from_state, to_state, applied, reasons FROM perception.matter_state "
        "WHERE matter_id = %s ORDER BY seq",
        (matter,),
    ).fetchall()


def the_matter(conn: psycopg.Connection) -> UUID:
    rows = conn.execute("SELECT id FROM perception.node WHERE class = 'matter'").fetchall()
    assert len(rows) == 1
    return rows[0][0]


def replays(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM perception.change_log WHERE op = 'replay'").fetchone()
    return int(row[0]) if row else 0


def test_the_executor_replays_writes_the_head_and_is_idempotent(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """A courier record opens a purchase (a field map's code plan); its next revision states the delivery.
    The two revisions of the record that opened the matter are one source: no `uid` fact lifts either (the
    matter is the record's own; gold grades both hypotheses, m1-lures). A terminal step below confirmed is
    held and becomes a question."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), [])
    matter = the_matter(conn)
    assert records(conn, matter) == [(1, "@new", "shipped", True, ["applied", "rule.1", "hypothesis"])]
    second = courier("2", "delivered", "2026-11-15T10:00:00Z")
    fieldmap_run(conn, blobs, second, candidates(conn))
    assert records(conn, matter) == [
        (1, "@new", "shipped", True, ["applied", "rule.1", "hypothesis"]),
        (2, "shipped", "delivered", False, ["needs_confirmation", "rule.2", "hypothesis"]),
    ]
    assert conn.execute("SELECT count(*) FROM perception.support WHERE route = 'uid'").fetchone() == (0,)
    head = conn.execute(
        "SELECT playbook, playbook_digest, state, standing, status, who_owes, replay_sha "
        "FROM perception.matter_head WHERE matter_id = %s",
        (matter,),
    ).fetchone()
    assert head is not None and head[0] == "purchase" and bytes(head[1]) == replay.playbook_digest(PURCHASE)
    assert head[2:6] == ("shipped", "provisional", "open", "carrier")
    assert bytes(head[6]) == replay.replay(PURCHASE, replay.load(conn, matter)).sha
    q = conn.execute("SELECT kind, about, options, state, value, cost FROM perception.question").fetchall()
    assert len(q) == 1 and q[0][0] == replay.QUESTION_KIND and q[0][3:] == ("candidate", 0.0, 0.0)
    assert {"kind": "matter", "id": str(matter)} in q[0][1] and q[0][2][0] == {
        "code": "confirm",
        "to": "delivered",
    }
    # the same capture again: every write is idempotent, the replay writes nothing
    journal = replays(conn)
    fieldmap_run(conn, blobs, second, candidates(conn))
    assert (
        replays(conn) == journal and len(conn.execute("SELECT id FROM perception.question").fetchall()) == 1
    )
    with conn.transaction():
        assert not any(w.changed for w in replay.run(conn, [matter], TYPES))


def test_a_late_record_that_sorts_earlier_replays_the_matter(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    fieldmap_run(conn, blobs, courier("2", "delivered", "2026-11-15T10:00:00Z"), [])
    matter = the_matter(conn)
    assert [r[4][0] for r in records(conn, matter)] == ["needs_confirmation"]  # a delivery alone, unconfirmed
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    before = row[0]
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), candidates(conn))
    assert [(r[1], r[2], r[4][0]) for r in records(conn, matter)] == [
        ("@new", "shipped", "applied"),
        ("shipped", "delivered", "needs_confirmation"),
    ]
    # the view at the earlier system time replays as it was believed then
    then = replay.at(conn, TYPES, matter, before)
    assert then is not None and [r.reasons[0] for r in then.records] == ["needs_confirmation"]


def test_the_nightly_pass_replays_a_matter_whose_playbook_moved(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), [])
    matter = the_matter(conn)
    conn.execute(
        "UPDATE perception.matter_head SET playbook_digest = %s WHERE matter_id = %s", (b"\x00" * 32, matter)
    )
    assert replay.stale(conn, TYPES) == [matter]
    with conn.transaction():
        copass.nightly(conn, corroboration="strict", types=TYPES)
    assert replay.stale(conn, TYPES) == []


def test_a_key_claim_is_raised_cleared_opened_again_and_erased_with_its_key_match(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The store side of A1's ruling 9 (`keyclaim.rebuild`): one row per edge, scope `matter`, the event, the
    key match and its observation, the claimed kind; idempotent; cleared when no longer claimed, opened again
    when claimed again; gone when the key match's observation is erased. It moves no state."""
    fieldmap_run(conn, blobs, courier("1", "in_transit", "2026-11-14T10:00:00Z"), [])
    matter = the_matter(conn)
    row = conn.execute(
        "SELECT e.edge_id, e.from_id, s.observation_id, s.segment_id FROM perception.edge e "
        "JOIN perception.support s ON s.target_kind = 'edge' AND s.target_id = e.edge_id "
        "WHERE e.to_id = %s AND e.type = 'part_of' AND s.kind = 'evidence'",
        (matter,),
    ).fetchone()
    assert row is not None
    edge, event_id, obs, seg = row
    with conn.transaction():
        add_support(
            conn, Op("code"), Target("edge", edge),
            Support("key_match", "code", bytes(obs), bytes(seg), slot="key"), corroboration="strict",
        )  # fmt: skip
    before = records(conn, matter)
    claim = keyclaim.Claim(event_id, edge, "shipped", "hypothesis")

    def rows() -> list[tuple[Any, ...]]:
        return conn.execute(
            "SELECT kind, scope, matter_id, node_a, node_b, slot, state, observation_a, "
            "support_a IS NOT NULL, facet_a, support_b FROM perception.surprise ORDER BY id"
        ).fetchall()

    with conn.transaction():
        raised = keyclaim.rebuild(conn, matter, [claim])
    assert len(raised) == 1
    assert rows() == [
        ("key_claim", "matter", matter, matter, event_id, "shipped", "open", bytes(obs), True, None, None)
    ]
    with conn.transaction():
        assert keyclaim.rebuild(conn, matter, [claim]) == []  # idempotent
        keyclaim.rebuild(conn, matter, [])
    assert [r[6] for r in rows()] == ["cleared"]
    with conn.transaction():
        assert keyclaim.rebuild(conn, matter, [claim]) == raised  # the same row, opened again
    assert [r[6] for r in rows()] == ["open"] and records(conn, matter) == before
    assert [x["slot"] for x in keyclaim.surprises(conn)] == ["shipped"]
    with conn.transaction():
        conn.execute("SET LOCAL perception.erasing = on")
        conn.execute("DELETE FROM perception.observation WHERE id = %s", (obs,))
    assert rows() == []


# -- the journal's hash of the replay state (E1: no confirmable guess) --------------------------


def test_the_journal_holds_a_keyed_hash_of_the_replay_state_not_the_plain_one(
    test_database_url: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import hmac

    from pydantic import SecretStr

    from pisa.perception.store import replay as replaymod
    from tests.perception_examples import FAKE_ROOT_SECRET, OTHER_FAKE_ROOT_SECRET
    from tests.test_perception_expectations import fresh_store, ordered

    def journal(secret: SecretStr | None, suffix: str) -> tuple[bytes, bytes]:
        monkeypatch.setattr(replaymod, "_secrets_key", lambda: secret)
        with fresh_store(test_database_url, suffix) as c:
            matter = ordered(c, BlobStore(tmp_path / suffix, FAKE_ROOT_SECRET))
            with c.transaction():
                replaymod.run(c, [matter], TYPES)
            after, head = c.execute(
                "SELECT l.after_sha, h.replay_sha FROM perception.change_log l, perception.matter_head h "
                "WHERE l.op = 'replay' AND l.target_id = h.matter_id ORDER BY l.seq DESC LIMIT 1"
            ).fetchone()  # type: ignore[misc]
            return bytes(after), bytes(head)

    a_after, plain = journal(FAKE_ROOT_SECRET, "_rj1")
    b_after, plain_b = journal(OTHER_FAKE_ROOT_SECRET, "_rj2")
    assert a_after != plain and b_after != plain_b  # the journal never holds the plain hash
    key_a, key_b = replaymod.journal_key(FAKE_ROOT_SECRET), replaymod.journal_key(OTHER_FAKE_ROOT_SECRET)
    assert key_a is not None and key_b is not None and key_a != key_b
    assert a_after == hmac.new(key_a, plain, hashlib.sha256).digest()
    assert b_after == hmac.new(key_b, plain_b, hashlib.sha256).digest()
    assert hmac.new(key_b, plain, hashlib.sha256).digest() != a_after  # two servers, two values
    assert replaymod.journal_key(None) is None


def test_a_process_with_no_settings_journals_no_hash_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The simulator and a bare library caller have no server settings (no `PISA_TIMEZONE`): the replay then
    journals no hash, as it does without a root secret, rather than failing to read the settings."""
    from pisa.perception.store import replay as replaymod
    from pisa.settings import get_settings

    for name in list(os.environ):
        if name.startswith("PISA_"):
            monkeypatch.delenv(name)
    get_settings.cache_clear()
    try:
        assert replaymod._secrets_key() is None  # pyright: ignore[reportPrivateUsage]
        assert replaymod._journaled(b"\x01" * 32) is None  # pyright: ignore[reportPrivateUsage]
    finally:
        get_settings.cache_clear()


def test_the_reminder_after_an_unreadable_first_mail_is_held_and_after_a_read_one_it_applies(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    """The canary's cascade through the store: the shop's first mail of a thread is stored with an empty
    plan (`unread`), then its reminder, read as the order, would open the matter. It is held as `proposal`.
    A later read of the first mail clears the mark."""
    from tests.test_perception_copass import execute, mail, passes
    from tests.test_perception_expectations import ORDER, order_plan

    first = mail("<a1@lumen-oak.example>", ORDER, thread="t-1", when="2026-11-12T08:00:00Z")
    nudge = mail("<a2@lumen-oak.example>", ORDER, thread="t-1", when="2026-11-13T09:10:00Z")

    def read(obs: dict[str, Any], plan: list[dict[str, Any]], unread: bool) -> dict[str, UUID]:
        ex = execute(conn, obs, plan, types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
                     actor="model", unread=unread)  # fmt: skip
        assert ex.ingest.status == "inserted" and not ex.refusals
        return dict(ex.made)

    read(first, [], True)
    assert conn.execute("SELECT count(*) FROM perception.unread").fetchone() == (1,)
    made = read(nudge, order_plan(nudge), False)
    assert [(r[1], r[2], r[3], r[4][0]) for r in records(conn, made["n1"])] == [
        ("@new", "ordered", False, "proposal")
    ]  # written by the executor's own replay
    # the first mail read after all: the mark goes (its plan is a plan the model gave)
    read_again = mail("<a1@lumen-oak.example>", ORDER, thread="t-1", when="2026-11-12T08:00:00Z")
    execute(conn, read_again, [], types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome",
            actor="model", unread=False)  # fmt: skip
    assert conn.execute("SELECT count(*) FROM perception.unread").fetchone() == (0,)
    assert not replay.replay(PURCHASE, replay.load(conn, made["n1"], types=TYPES)).held("proposal")


def test_with_the_first_mail_read_the_reminder_opens_the_matter(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    from tests.test_perception_copass import execute, mail, passes
    from tests.test_perception_expectations import ORDER, order_plan

    first = mail("<b1@lumen-oak.example>", ORDER, thread="t-2", when="2026-11-12T08:00:00Z")
    nudge = mail("<b2@lumen-oak.example>", ORDER, thread="t-2", when="2026-11-13T09:10:00Z")
    execute(conn, first, [], types=TYPES, gate=passes, blobs=blobs, owner_zone="Europe/Rome", actor="model")
    ex = execute(conn, nudge, order_plan(nudge), types=TYPES, gate=passes, blobs=blobs,
                 owner_zone="Europe/Rome", actor="model")  # fmt: skip
    done = replay.replay(PURCHASE, replay.load(conn, ex.made["n1"], types=TYPES))
    assert done.state == "ordered" and not done.held("proposal")
