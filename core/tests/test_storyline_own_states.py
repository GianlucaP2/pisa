"""A storyline takes only its own playbook's states: a matter never shows "booked", whatever event reaches it,
and a bad catalog that would let it is refused at start-up."""

import dataclasses
from datetime import timedelta
from pathlib import Path

import pytest

from pisa.catalog.models import NEW, Rule
from pisa.domain import playbooks
from pisa.domain.playbooks import CATALOG, Ev, ForeignState, own_state, replay
from tests.mail_world import EventsModel, add_mail, ev, google_account, rows, run_intake
from tests.test_playbooks import T0
from tests.test_storyline_standing import reorder, run, scenarios

SHOP = "orders@negozio-nova.example.com"
# (an offer to the user, a message of the same thread that fixes a time) in three languages
ASK = {
    "en": ("If it helps, I can drive you to the station.", "Thursday works for me, see you at 10."),
    "it": ("Se serve, posso accompagnarti alla stazione.", "Giovedì va bene per me, ci vediamo alle 10."),
    "de": ("Wenn es hilft, fahre ich Sie zum Bahnhof.", "Donnerstag passt mir, bis 10 Uhr."),
}


def _ev(i: int, kind: str, *, actor: str = "other", debtor: str = "none", **kw: object) -> Ev:
    return Ev(f"e{i}", kind, T0 + timedelta(minutes=i), actor, debtor, True, **kw)  # type: ignore[arg-type]


def _with(monkeypatch: pytest.MonkeyPatch, name: str, pb: object) -> None:
    """The catalog the kernel reads, with one playbook replaced (a catalog the loader would refuse)."""
    swapped = dataclasses.replace(CATALOG, playbooks={**CATALOG.playbooks, name: pb})
    monkeypatch.setattr(playbooks, "CATALOG", swapped)


def _states(name: str) -> frozenset[str]:
    return frozenset(CATALOG.playbooks[name].states)


@pytest.mark.parametrize("kind", sorted(CATALOG.kinds))
@pytest.mark.parametrize("actor", ["owner", "other"])
def test_any_event_leaves_every_playbook_in_its_own_states(kind: str, actor: str) -> None:
    """Every kind of the catalog, replayed on every playbook after every other kind (either author, injected
    or not, exact link or not): the state is None or one of the playbook's own `states`."""
    for name in CATALOG.playbooks:
        for first in sorted(CATALOG.kinds):
            for hard, injected in ((True, False), (False, False), (True, True)):
                events = [
                    _ev(1, first, actor="other", debtor="owner"),
                    _ev(2, kind, actor=actor, debtor="owner", injected=injected),
                ]
                events = [Ev(**{**e.__dict__, "hard": hard}) for e in events]
                got = replay(name, events).state
                assert got is None or got in _states(name), (name, first, kind, got)


def test_a_kind_the_playbook_does_not_take_fires_no_rule_there() -> None:
    """The appointment is no event of a matter: it is context there, and the matter's state is its own."""
    assert "appointment" not in playbooks.ACCEPTS["matter"]
    ask = _ev(1, "request_to_owner", debtor="owner")
    assert replay("matter", [_ev(2, "appointment"), _ev(3, "appointment", actor="owner")]).state is None
    rep = replay("matter", [ask, _ev(2, "appointment"), _ev(3, "appointment", actor="owner")])
    assert rep.state == "requested" and len(rep.steps) == 1


def test_a_booking_still_books() -> None:
    rep = replay("booking_appointment", [_ev(1, "appointment")])
    assert rep.state == "booked"
    assert replay("booking_appointment", [_ev(1, "appointment"), _ev(2, "cancelled")]).state == "cancelled"
    assert CATALOG.playbooks["booking_appointment"].states[0] == "booked"


def test_a_rule_to_a_foreign_state_fails_loudly_where_the_state_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loader refuses such a catalog; were one to get through, the replay stops instead of storing it."""
    matter = CATALOG.playbooks["matter"]
    bad = matter.model_copy(
        update={
            "rules": (
                Rule(
                    **{"event": "request_to_owner", "from": ["requested"], "to": "booked", "repeatable": True}
                ),
                *matter.rules,
            )
        }
    )
    _with(monkeypatch, "matter", bad)
    with pytest.raises(ForeignState):
        replay(
            "matter", [_ev(1, "request_to_owner", debtor="owner"), _ev(2, "request_to_owner", debtor="owner")]
        )
    with pytest.raises(ForeignState):
        own_state("matter", "booked")
    assert own_state("matter", "requested") == "requested" and own_state("matter", None) is None
    with pytest.raises(ForeignState):
        own_state("no_such_playbook", "booked")


def test_the_kinds_of_a_playbook_never_fire_in_another(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a rule that names a kind its playbook does not take in (the loader refuses it) fires nothing."""
    matter = CATALOG.playbooks["matter"]
    rule = Rule(**{"event": "appointment", "from": [NEW, "requested"], "to": "resolved"})
    _with(monkeypatch, "matter", matter.model_copy(update={"rules": (*matter.rules, rule)}))
    assert replay("matter", [_ev(1, "appointment")]).state is None


def _state_of(db, sid: str) -> str:  # type: ignore[no-untyped-def]
    (state,) = (
        r[0]["state"]
        for r in rows(
            db,
            "SELECT value FROM assertion WHERE predicate = 'state' AND subject_id = %s AND valid_to IS NULL",
            sid,
        )
    )
    return state


def _states_written(db):  # type: ignore[no-untyped-def]
    return [
        (kind, {"state": _state_of(db, sid)})
        for sid, kind in rows(db, "SELECT id::text, kind FROM storyline")
    ]


@pytest.mark.parametrize("lang", ["en", "it", "de"])
def test_a_matter_whose_thread_gets_an_appointment_stays_in_matter_states(db, secrets_key, lang) -> None:  # type: ignore[no-untyped-def]
    """A request opens a matter; a later message of its thread carries an appointment event (as quoted history
    once made one). The matter keeps its own states and takes no appointment; a booking, where one opens,
    is a storyline of its own with its own states."""
    google_account(db)
    ask, appt = ASK[lang]
    add_mail(db, "m1", sender=SHOP, subject="Form", text=ask, name="Negozio Nova", thread="t1", minutes=0)
    add_mail(
        db, "m2", sender=SHOP, subject="Re: Form", text=appt, name="Negozio Nova", thread="t1", minutes=30
    )
    model = EventsModel()
    model.say("Form", [ev("offer_to_owner", ask, debtor="owner")])
    model.say("Re: Form", [ev("appointment", appt, at="2026-03-12T10:00:00")])
    run_intake(db, secrets_key, model)
    seen = []
    for sid, kind in rows(db, "SELECT id::text, kind FROM storyline ORDER BY kind"):
        joined = {r[0] for r in rows(db, "SELECT kind FROM storyline_event WHERE storyline_id = %s", sid)}
        seen.append((kind, _state_of(db, sid), joined))
    assert {kind for kind, _, _ in seen} <= set(CATALOG.playbooks)
    for kind, state, kinds in seen:
        assert state in _states(kind), (kind, state)
        assert kinds <= playbooks.ACCEPTS[kind] | {"nothing_changed"}, (kind, kinds)
    assert [(kind, st) for kind, st, _ in seen] == [("booking_appointment", "booked"), ("matter", "offered")]
    assert {"appointment"}.isdisjoint(next(k for kind, _, k in seen if kind == "matter"))


def test_absorbing_keeps_the_absorbing_playbooks_states(tmp_path: Path) -> None:
    """The refund's replies read before its request open a provisional matter; the refund takes it over when
    its request arrives. What it ends as is a state of the refund playbook, never a matter's."""
    rows_ = scenarios("S055", "S073")
    order = {
        "S055": ("s055-2", "s055-4", "s055-3", "s055-1"),
        "S073": ("s073-4", "s073-2", "s073-3", "s073-1"),
    }
    got = run(tmp_path, [reorder(s, *order[s["id"]]) for s in rows_], name="absorb")
    for sid, prediction in got.items():
        assert len(prediction["storylines"]) == 1, sid
        assert {st["state"] for st in prediction["storylines"]} <= _states("refund_support"), sid


@pytest.mark.parametrize("lang", ["en", "it", "de"])
def test_a_booking_that_takes_over_a_matter_has_booking_states(db, secrets_key, lang) -> None:  # type: ignore[no-untyped-def]
    """A request opens a matter; the appointment that follows opens a booking, which takes the request (it
    takes that kind too) and with it the matter's place: one storyline, in the booking's states only."""
    google_account(db)
    ask = {
        "en": "Could you confirm the visit?",
        "it": "Può confermare la visita?",
        "de": "Können Sie den Besuch bestätigen?",
    }[lang]
    appt = ASK[lang][1]
    add_mail(db, "m1", sender=SHOP, subject="Visit", text=ask, name="Negozio Nova", thread="t1", minutes=0)
    add_mail(
        db, "m2", sender=SHOP, subject="Re: Visit", text=appt, name="Negozio Nova", thread="t1", minutes=30
    )
    model = EventsModel()
    model.say("Visit", [ev("request_to_owner", ask, debtor="owner")])
    model.say("Re: Visit", [ev("appointment", appt, at="2026-03-12T10:00:00")])
    run_intake(db, secrets_key, model)
    assert [(r[0], r[1]["state"]) for r in _states_written(db)] == [("booking_appointment", "booked")]
