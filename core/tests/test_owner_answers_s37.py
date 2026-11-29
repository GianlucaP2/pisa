"""Release audit §37 (v0.1.6, storylines on a real model): the owner's own replies were never his answer.

Of 28 messages the owner wrote in reply, the model called none `owner_replied`: 13 got no event, 8
`acknowledged` (two closed a request he had only answered: false_close), 6 `appointment` (a booking with an
"attend" task out of his "that day works"), 1 `refund_requested`. The request stayed open with its reply task
(invented_work 27). Code knows who wrote the message and that it answers someone: the gate says so, whatever
the model read. Also: a shop's "thanks for writing" in the message that asks for a photo is no
acknowledgement, and a sale's "ship it in 3 days" opens no conversation beside the sale.

Scripted model only, synthetic data.
"""

from pisa.domain import gate
from tests import gate_world
from tests.mail_world import OWNER, EventsModel, add_mail, ev, google_account, rows, run_intake, task_rows
from tests.test_storylines import MARKET, SOLD, SOLD_EVENT, SOLD_TEXT, story

ANSWER = "Friday at 10 is fine for me."


def _kinds(found: gate.Understood) -> list[str]:
    return [e.kind for e in found.events]


def _validate(events: list[gate.EventOut], text: str, *, owner: bool, replying: bool) -> gate.Understood:
    author = "owner" if owner else "counterpart"
    return gate_world.check(
        [gate_world.Chunk("c0", text, author=author)], events, owner=owner, replying=replying
    )


def test_an_owner_s_acknowledgement_is_evidence_and_his_reply_is_added() -> None:
    """The v0.1.6 gate turned his `acknowledged` into `owner_replied` by rule. Now the kind stays what the
    model said (the engine lets an owner's `acknowledged` close only on chat, guard `owner_report`), and code
    adds the reply fact it knows: he wrote back in a thread someone else wrote in."""
    said = [gate_world.event("acknowledged", ANSWER)]
    found = _validate(said, ANSWER, owner=True, replying=True)
    assert _kinds(found) == ["acknowledged", "owner_replied"]
    assert (
        found.events[0].actor == "owner" and found.events[1].debtor == "other" and found.events[1].quote == ""
    )
    # in a message he starts, nothing is added: no one has asked him anything
    assert _kinds(_validate(said, ANSWER, owner=True, replying=False)) == ["acknowledged"]


def test_a_time_the_owner_accepts_in_a_reply_is_his_answer_not_a_booking() -> None:
    raw = [gate_world.event("appointment", ANSWER, playbook="booking_appointment", when="Friday at 10")]
    found = _validate(raw, ANSWER, owner=True, replying=True)
    # an `appointment` is the other side's kind (author counterpart): his words cannot back it
    assert _kinds(found) == ["owner_replied"] and found.dropped == [("appointment", "wrong_author")]
    assert found.events[0].playbook is None and found.events[0].occurred_at is None
    # a message he starts does not book either: only the other side's words book
    assert _kinds(_validate(raw, ANSWER, owner=True, replying=False)) == []


def test_an_owner_s_reply_with_no_answer_read_is_still_his_answer() -> None:
    """The reply fact (V017-DESIGN 2.10 `_owner_answer`): code knows he wrote back, whatever the model read.
    Whether it is a promise is the model's word (an `owner_promise` event); the v0.1.6 word list for it
    (`_PROMISE`) is gone, guarded by the eval's `owner_promise` rows and row 1 of 9.2."""
    text = "The signed contract is attached.\nBest, Ada"
    found = _validate([], text, owner=True, replying=True)
    assert _kinds(found) == ["owner_replied"] and found.events[0].quote == ""
    promise = gate_world.event("owner_promise", "I will send you the figures by Friday.")
    said = "I will send you the figures by Friday.\nAda"
    found = _validate([promise], said, owner=True, replying=True)
    assert _kinds(found) == ["owner_promise"]  # his promise stays a promise: what he owes stays his
    # two answers are one: the same sentence twice is one event, and a promise is already an answer
    twice = [gate_world.event("owner_replied", ANSWER), gate_world.event("owner_replied", ANSWER)]
    assert _kinds(_validate(twice, ANSWER, owner=True, replying=True)) == ["owner_replied"]
    # not a reply (nobody else wrote in the thread), nothing read: nothing made up
    assert _kinds(_validate([], text, owner=True, replying=False)) == []
    # a message someone else wrote: no answer of the owner is ever added
    assert _kinds(_validate([], text, owner=False, replying=True)) == []
    # and an owner-only kind never rests on the other side's words
    forged = _validate([gate_world.event("owner_replied", ANSWER)], ANSWER, owner=False, replying=False)
    assert forged.events == [] and forged.dropped == [("owner_replied", "wrong_author")]


def test_a_thanks_for_writing_in_a_message_that_asks_is_no_acknowledgement() -> None:
    text = "Thanks for getting in touch. To proceed we need a photo of the damaged item."
    chunks = [gate_world.Chunk("c0", "Thanks for getting in touch."), gate_world.Chunk("c1", text[29:])]
    raw = [
        gate_world.event("acknowledged", "Thanks for getting in touch."),
        gate_world.event("request_to_owner", "To proceed we need a photo of the damaged item.", ids=("c1",)),
    ]
    found = gate_world.check(chunks, raw)
    assert _kinds(found) == ["request_to_owner"] and found.dropped == [("acknowledged", "settles_and_asks")]
    # alone, the other side's acknowledgement stays
    raw = [gate_world.event("acknowledged", "Received, all sorted.")]
    assert _kinds(_validate(raw, "Received, all sorted.", owner=False, replying=False)) == ["acknowledged"]
    # a request of another storyline does not cancel it: they are not about one thing
    slots = {"o1": gate.Slot("11111111-1111-1111-1111-111111111111", "matter")}
    other = [
        gate_world.event("acknowledged", "Thanks for getting in touch."),
        gate_world.event(
            "request_to_owner", "To proceed we need a photo of the damaged item.", ids=("c1",), refers="o1"
        ),
    ]  # fmt: skip
    assert _kinds(gate_world.check(chunks, other, slots=slots)) == ["acknowledged", "request_to_owner"]


def test_an_answered_request_is_no_task_and_no_booking(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    ask = "Which day works for the visit: Thursday or Friday?"
    add_mail(
        db, "c1", sender="anna.berti@example.com", subject="Visit", minutes=0, name="Anna Berti", text=ask
    )
    add_mail(
        db, "c2", sender=OWNER, subject="Re: Visit", thread="t-c1", minutes=60, owner=True, name="Ada Demo",
        text=ANSWER, quoted=f"> {ask}",
    )  # fmt: skip
    model = EventsModel()
    model.say("Visit", [ev("request_to_owner", ask, debtor="owner", playbook="matter")])
    # the model reads his answer as a booking
    model.say("Re: Visit", [ev("appointment", ANSWER, actor="owner", playbook="booking_appointment")])
    run_intake(db, secrets_key, model)
    assert rows(db, "SELECT kind FROM item_event ORDER BY kind") == [
        ("owner_replied",),
        ("request_to_owner",),
    ]
    assert rows(db, "SELECT kind FROM storyline") == [("matter",)]
    assert story(db)[:2] == ("matter", "waiting")
    assert [t for t in task_rows(db) if t[1] == "open"] == []


def test_a_sale_s_ship_it_opens_no_conversation(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    add_mail(db, "s1", sender=MARKET, subject=SOLD, minutes=0, name="Mercatino Nova", text=SOLD_TEXT)
    model = EventsModel()
    model.say(SOLD, [SOLD_EVENT, ev("request_to_owner", "Please ship it within 3 days.", debtor="owner")])
    run_intake(db, secrets_key, model)
    assert rows(db, "SELECT kind FROM storyline") == [("marketplace_sale",)]
