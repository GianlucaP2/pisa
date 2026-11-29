"""An ask the user meets by doing a step the matter already expects is discharged by that step.

A booking's "please arrive 10 minutes early" is a real ask, but no reply meets it: turning up does. The
model read it as `request_to_owner`, so the booking placed "confirm the appointment" as a task and demoted "go
to the appointment" to a proposal (the audit's rows S082, S098, S106, S158 every run; S091, S099, S100, S107,
S108, S160 now and then). Now a request event says what meets it (`fulfilled_by`, a closed set the model
fills), a playbook says which of its steps discharge an ask met by a step (`discharges`), and the engine
decides: such an ask is a note on that step, never a reply task. An explicit "please confirm by replying"
still places the reply (S083), and an ask that says nothing of how it is met is an open request, as before.

The rows are the dataset's (`tests/data/storylines.jsonl`, synthetic). The events model is the eval adapter's
fake, made to add the ask the way the real model did (lane act, medium confidence, the sentence as its quote).
"""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pisa.brain import extraction
from pisa.catalog import load
from pisa.domain import gate
from pisa.domain.playbooks import CATALOG, Ev, plan, replay
from tests.catalog_world import edit, make
from tests.conftest import _admin_url  # pyright: ignore[reportPrivateUsage]
from tests.test_storyline_standing import final, scenarios, short
from tests.test_storyline_standing import load as load_script

AT = datetime(2026, 11, 14, 20, 10, tzinfo=UTC)
WHEN = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)

# The sentence of each row the real model read as a request (the audit's predictions), by item.
ASKS = {
    "S082": {"s082-1": "Si presenti 10 minuti prima."},
    "S098": {"s098-1": "Si presenti 10 minuti prima."},
    "S106": {"s106-1": "Si presenti 10 minuti prima.", "s106-2": "Si presenti 10 minuti prima."},
    "S158": {"s158-1": "Bitte kommen Sie 10 Minuten früher."},
}


def tasks(p: Any) -> set[tuple[str, str]]:
    return {(a.kind, a.key) for a in p.actions if a.status == "task"}


def booking(*asks: Ev) -> list[Ev]:
    return [Ev("e1", "appointment", AT, when=WHEN), *asks]


# --- the engine --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ask_id", ["e0", "e2"])  # before or after the booking, at the same moment
def test_an_ask_met_by_attending_is_a_note_on_attend(ask_id: str) -> None:
    """S082, S158: the booking and "arrive early" in one mail. "Go to the appointment" stays the task, with
    the ask as its note; nothing asks for a reply."""
    ask = Ev(ask_id, "request_to_owner", AT, debtor="owner", fulfilled_by="step")
    events = booking(ask)
    p = plan(replay("booking_appointment", events), events)
    assert (p.state, p.next_action) == ("booked", "do")
    assert tasks(p) == {("do", "attend")}
    attend = next(a for a in p.actions if a.key == "attend")
    assert attend.notes == (ask_id,)
    assert ("people", "venue_waiting_on_owner") not in p.effects


def test_the_note_follows_the_appointment_when_it_moves() -> None:
    """S098: the ask on the first booking, then the appointment is moved: "go" is the task there too."""
    ask = Ev("e2", "request_to_owner", AT, debtor="owner", fulfilled_by="step")
    moved = Ev("e3", "appointment", AT.replace(day=16), when=WHEN.replace(day=4), new_key=True)
    events = [*booking(ask), moved]
    p = plan(replay("booking_appointment", events), events)
    assert (p.state, p.next_action, tasks(p)) == ("rescheduled", "do", {("do", "attend")})


def test_a_cancelled_booking_places_nothing_for_its_ask() -> None:
    """S106: the first booking, with its ask, is cancelled: no step and no reply is left."""
    ask = Ev("e2", "request_to_owner", AT, debtor="owner", fulfilled_by="step")
    off = Ev("e3", "cancelled", AT.replace(day=16), hard=True)
    events = [*booking(ask), off]
    p = plan(replay("booking_appointment", events), events)
    assert (p.state, p.next_action, p.actions) == ("cancelled", "none", ())


@pytest.mark.parametrize(("step_id", "reply_id"), [("e2", "e3"), ("e3", "e2")])
def test_an_ask_to_confirm_by_reply_stays_a_reply(step_id: str, reply_id: str) -> None:
    """S083: "Please arrive 10 minutes early. Please confirm by replying." The reply is the task, whatever
    order the two asks sort in."""
    events = booking(
        Ev(step_id, "request_to_owner", AT, debtor="owner", fulfilled_by="step"),
        Ev(reply_id, "request_to_owner", AT, debtor="owner", fulfilled_by="reply"),
    )
    p = plan(replay("booking_appointment", events), events)
    assert (p.next_action, tasks(p)) == ("reply", {("reply", "confirm")})
    confirm = next(a for a in p.actions if a.key == "confirm")
    assert confirm.evidence == reply_id


@pytest.mark.parametrize("fulfilled_by", [None, "reply", "document", "payment"])
def test_an_ask_not_met_by_a_step_is_an_open_request_as_before(fulfilled_by: str | None) -> None:
    """Nothing said of how the ask is met, or met otherwise: "confirm" is the task, as it was."""
    events = booking(Ev("e2", "request_to_owner", AT, debtor="owner", fulfilled_by=fulfilled_by))
    p = plan(replay("booking_appointment", events), events)
    assert (p.next_action, tasks(p)) == ("reply", {("reply", "confirm")})
    assert all(a.notes == () for a in p.actions)


def test_where_no_step_discharges_it_an_ask_met_by_a_step_is_an_open_request() -> None:
    """A playbook that declares no discharging step keeps the ask a request: an order's "please pay" read as
    a step still places "pay"; and the user's answer settles it."""
    order = Ev("e1", "order_placed", AT, debtor="other")
    ask = Ev("e2", "request_to_owner", AT.replace(hour=21), debtor="owner", fulfilled_by="step")
    events = [order, ask]
    p = plan(replay("purchase_delivery", events), events)
    assert tasks(p) == {("do", "pay")}
    assert next(a for a in p.actions if a.key == "pay").evidence == "e2"
    answered = [*events, Ev("e3", "owner_replied", AT.replace(hour=22), actor="owner", debtor="other")]
    assert "pay" not in {a.key for a in plan(replay("purchase_delivery", answered), answered).actions}


# --- the catalog -------------------------------------------------------------------------------------------


def test_the_booking_declares_attend_as_the_step_that_discharges_an_ask() -> None:
    pb = CATALOG.playbooks["booking_appointment"]
    assert [k for k, a in pb.actions.items() if a.discharges] == ["attend"]
    assert not any(a.discharges for n, p in CATALOG.playbooks.items() if n != "booking_appointment"
                   for a in p.actions.values())  # fmt: skip


def test_only_a_step_the_playbook_places_by_itself_may_discharge_an_ask(tmp_path: Path) -> None:
    """A step placed only because someone asked for it is no step the matter expects."""
    root = make(tmp_path)
    edit(root, "playbooks/sale.toml", 'ship = { kind = "do", task = true }',
         'ship = { kind = "do", task = true, discharges = true }')  # fmt: skip
    with pytest.raises(Exception) as err:
        load([root])
    assert "discharging_action_not_an_expected_step" in str(err.value)


# --- the contract and the gate -----------------------------------------------------------------------------


def test_the_contract_carries_a_closed_fulfilment() -> None:
    r = extraction.render(CATALOG)
    event = r.schema["properties"]["events"]["items"]
    assert event["properties"]["fulfilled_by"] == {
        "type": "string",
        "enum": ["none", "reply", "step", "document", "payment"],
    }
    assert "fulfilled_by" in event["required"]
    assert "- fulfilled_by: what meets an ask." in r.system
    assert extraction.render(CATALOG).prefix == r.prefix  # byte-stable


def _answer(**event: Any) -> dict[str, Any]:
    row = {
        "chunk_ids": ["c0"], "quote": "Bitte kommen Sie 10 Minuten früher.", "kind": "request_to_owner",
        "playbook": "booking_appointment", "status": "requested", "conditional": False, "refers_to": "new",
        "when": "", "keys": [], "confidence": "medium", "alt_kind": "none", "basis": "",
    } | event  # fmt: skip
    return {"lang": "de", "labels": [{"id": "c0", "label": "request", "origin": "new"}], "events": [row],
            "effects": []}  # fmt: skip


@pytest.mark.parametrize(("given", "read"), [({}, "none"), ({"fulfilled_by": "step"}, "step")])
def test_the_answer_may_leave_the_fulfilment_out(given: dict[str, Any], read: str) -> None:
    got = extraction.check(_answer(**given), CATALOG, ["c0"])
    assert got.events[0].fulfilled_by == read


class _Chunk:
    def __init__(self, text: str) -> None:
        self.id, self.author, self.origin, self.text = "c0", "counterpart", "new", text


@pytest.mark.parametrize(
    ("kind", "given", "kept", "counted"),
    [
        ("request_to_owner", "step", "step", 0),
        ("request_to_owner", "reply", "reply", 0),
        ("request_to_owner", "none", None, 0),
        ("request_to_owner", "attendance", None, 1),  # outside the closed set: not stated
        ("appointment", "step", None, 0),  # a kind that opens no request asks nothing
    ],
)
def test_the_gate_keeps_the_fulfilment_only_on_an_ask_and_only_from_the_closed_set(
    kind: str, given: str, kept: str | None, counted: int
) -> None:
    text = "Ihr Termin ist für den 2. Dezember gebucht. Bitte kommen Sie 10 Minuten früher."
    got = extraction.check(_answer(kind=kind, quote=text, fulfilled_by=given), CATALOG, ["c0"])
    seen = gate.Seen(owner_authored=False, sent_at=AT, tz="Europe/Berlin", sender="booking@example.com")
    out = gate.check(seen, [_Chunk(text)], {}, got)
    assert [e.fulfilled_by for e in out.events] == [kept]
    assert out.counts.get("fulfilled_by_unknown", 0) == counted


# --- the rows, through the real kernel ---------------------------------------------------------------------


def feed(
    tmp_path: Path, rows: list[dict[str, Any]], asks: dict[str, str], fulfilled_by: str | None, name: str
) -> dict[str, dict[str, Any]]:
    """The rows through the adapter's fake (the real kernel), which adds on each named item the ask the real
    model read in it: `fulfilled_by` as given, or left out (None). The predictions by scenario id."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter = load_script("storylines_adapter")

    class Asking(adapter.Fake):  # type: ignore[name-defined, misc]
        def answer(self, body: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
            got = super().answer(body, item)
            sentence = asks.get(short(item["id"]))
            chunk = next((c for c in body["chunks"] if sentence and sentence in c["text"].replace("ˆ", " ")),
                         None)  # fmt: skip
            if chunk is not None:
                event = {
                    "chunk_ids": [chunk["id"]], "quote": sentence, "kind": "request_to_owner",
                    "playbook": "booking_appointment", "status": "requested", "conditional": False,
                    "refers_to": "new", "when": "", "keys": [], "confidence": "medium", "alt_kind": "none",
                    "basis": "",
                } | ({"fulfilled_by": fulfilled_by} if fulfilled_by is not None else {})  # fmt: skip
                got["events"].insert(0, event)  # listed first: the gate reads it first, too
            return got

    adapter.Fake = Asking  # pyright: ignore[reportAttributeAccessIssue]
    source, out = tmp_path / f"{name}-in.jsonl", tmp_path / f"{name}-out.jsonl"
    source.write_text("".join(json.dumps(s) + "\n" for s in rows))
    args = argparse.Namespace(
        storylines=str(source), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False, jobs=2,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    return {p["scenario_id"]: p for p in map(json.loads, out.read_text().splitlines())}


def gold(scenario: dict[str, Any]) -> list[tuple[Any, ...]]:
    return final({"storylines": [{**s, "standing": "confirmed"} for s in scenario["labels"]["storylines"]]})


@pytest.mark.parametrize("sid", ["S082", "S098", "S106", "S158"])
def test_the_audit_rows_keep_attend_as_the_task(tmp_path: Path, sid: str) -> None:
    """S082 (it), S098 (it, moved), S106 (it, one cancelled), S158 (de): with the ask read as the real model
    read it, and met by a step, every storyline ends as the gold's: "go to the appointment" the task, no
    "confirm", and the ask is a note on "go"."""
    (row,) = scenarios(sid)
    got = feed(tmp_path, [row], ASKS[sid], "step", sid)[sid]
    assert final(got) == gold(row)
    for story in got["storylines"]:
        assert ("reply", "confirm") not in {(a["kind"], a["key"]) for a in story["actions"]}
    asked = [e for e in got["events"] if e["kind"] == "request_to_owner"]
    assert len(asked) == len(ASKS[sid])


def test_an_explicit_ask_to_reply_keeps_the_reply_task(tmp_path: Path) -> None:
    """S083: "arrive early" met by a step, listed first, and the gold's own "confirm by replying" met by a
    reply, on the same chunk: the gate keeps one ask of a kind per chunk, the reply's, and the reply is the
    task, as the gold has it."""
    (row,) = scenarios("S083")
    got = feed(tmp_path, [row], {"s083-1": "Please arrive 10 minutes early."}, "step", "S083")["S083"]
    assert final(got) == gold(row)
    (story,) = got["storylines"]
    assert story["next_action"] == "reply"
    assert len([e for e in got["events"] if e["kind"] == "request_to_owner"]) == 1


def test_an_ask_with_no_fulfilment_is_read_as_before(tmp_path: Path) -> None:
    """The same S158 ask with no `fulfilled_by` at all: what the kernel did before, "confirm" the task and
    no "go". Nothing changes where the model leaves the field out."""
    (row,) = scenarios("S158")
    got = feed(tmp_path, [row], ASKS["S158"], None, "S158n")["S158"]
    (story,) = got["storylines"]
    assert {(a["kind"], a["key"], a["status"]) for a in story["actions"]} == {("reply", "confirm", "task")}
    assert story["next_action"] == "reply"


def test_the_fake_reads_the_fulfilment_off_the_gold_storyline() -> None:
    """The gold names no fulfilment: an ask whose item backs a `do` task of its storyline is met by that step
    (S159: the booking's ask, the storyline's task "go"), any other by a reply (S083: "confirm")."""
    adapter = load_script("storylines_adapter")
    s083, s159 = scenarios("S083", "S159")
    assert adapter._fulfilled_by("request_to_owner", "<s083-1@alba-dental-care.example.com>", s083["labels"]) == "reply"  # noqa: E501  # fmt: skip
    item = "<s159-1@zahnarztpraxis-lichtental.example.com>"
    assert adapter._fulfilled_by("request_to_owner", item, s159["labels"]) == "step"
    assert adapter._fulfilled_by("appointment", item, s159["labels"]) == "none"


def test_two_asks_on_one_chunk_keep_the_one_met_by_a_reply() -> None:
    """S083 in one chunk: the gate keeps one ask of a kind per chunk; the ask met by a reply is the one kept,
    whichever the model listed first."""
    text = "Please arrive 10 minutes early. Please confirm by replying to this email."
    step = _answer(quote="Please arrive 10 minutes early.", fulfilled_by="step")["events"][0]
    reply = _answer(quote="Please confirm by replying to this email.", fulfilled_by="reply")["events"][0]
    for first, second in ((step, reply), (reply, step)):
        got = extraction.check({**_answer(), "events": [first, second]}, CATALOG, ["c0"])
        seen = gate.Seen(owner_authored=False, sent_at=AT, tz="Europe/London", sender="booking@example.com")
        out = gate.check(seen, [_Chunk(text)], {}, got)
        assert [(e.fulfilled_by, e.quote) for e in out.events] == [("reply", reply["quote"])]
        assert out.counts.get("duplicate") == 1
