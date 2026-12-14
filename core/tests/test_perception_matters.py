"""The matter playbooks (`catalog/matters/*/matter.toml`, spec 5.2) round-tripped against the five old
playbooks (`catalog/playbooks/*.toml`): every rule, state and terminal or money flag of the old file is in the
new one, or is one of the deliberate differences listed here (each with its reason). A difference that is not
listed, or a listed one that is gone, fails: the list is the record of what changed and why."""

from typing import Any

from pisa.catalog import load
from pisa.catalog.graph import NEW, Matter
from pisa.catalog.models import Playbook

CATALOG = load()
OLD_TO_NEW = {
    "purchase_delivery": "purchase",
    "marketplace_sale": "sale",
    "refund_support": "refund",
    "booking_appointment": "appointment",
    "matter": "matter",
}
# the old roles' names in the new playbooks (the waiting roles name the matter's roles, spec 5.2)
ROLE = {
    "purchase": {"merchant": "seller", "courier": "carrier"},
    "sale": {"courier": "carrier", "buyer": "buyer"},
    "refund": {"merchant": "seller"},
    "appointment": {"venue": "venue"},
    "matter": {"person": "waiting_on"},
}

# Every deliberate difference: (matter, what, detail) -> why.
DIFFERENCES: dict[tuple[str, str, str], str] = {
    ("purchase", "rule_actor", "order_placed @new->ordered: any -> other"): (
        "the order is the seller's to place: the user's own report of it opens the matter and moves nothing "
        "(gold: the user's opener leaves the matter at @new; the author rule of W4-2)"
    ),
    ("purchase", "rule_from", "shipped ->shipped: +@new"): (
        "a courier record alone opens a purchase whose order no item showed (gold's courier-only lives; M3's "
        "check that a courier-only life reaches gold with no model call)"
    ),
    ("purchase", "rule_from", "delivered ->delivered: +@new +at_pickup_point +delivery_refused"): (
        "as for shipped: a delivery record alone opens the purchase; a second attempt delivers a parcel "
        "the user refused at the first (A1's ruling 1, W7-1); and the carrier's own `delivered` closes a "
        "parcel that waited at a pickup point once it is collected (D-188)"
    ),
    ("purchase", "rule_from", "cancelled ->cancelled: +at_pickup_point +delivery_refused"): (
        "the shop may cancel the order after the user refused the parcel (A1's ruling 1, W7-1), or while "
        "it waits at a pickup point (D-188)"
    ),
    (
        "purchase",
        "states",
        "['cancelled', 'delivered', 'ordered', 'shipped'] -> "
        "['at_pickup_point', 'cancelled', 'delivered', 'delivery_refused', 'ordered', 'shipped']",
    ): (
        "a refused delivery is a step of real life gold holds (A1's ruling 1, the auditor's name): the "
        "purchase's own state, not terminal; so is a parcel waiting at a pickup point, which is not "
        "delivered until it is collected (D-188)"
    ),
    ("purchase", "rule_added", "at_pickup_point ->at_pickup_point"): (
        "a parcel at a pickup point waits on the owner, with the pickup deadline when the mail states one; "
        "delivering it to the point no longer closes the purchase (D-188)"
    ),
    ("purchase", "rule_added", "collected ->delivered"): (
        "collecting the parcel closes the purchase (D-188)"
    ),
    ("purchase", "rule_added", "delivery_refused ->delivery_refused"): (
        "the courier's record (or a mail) of a refused delivery moves the purchase to `delivery_refused`, "
        "from @new too, as a courier record alone may open a purchase (W7-1)"
    ),
    (
        "purchase",
        "waiting",
        "{'ordered': 'seller', 'shipped': 'carrier'} -> "
        "{'ordered': 'seller', 'shipped': 'carrier', 'delivery_refused': 'seller'}",
    ): ("after a refused delivery the shop owes the next step: a second attempt or the cancellation (W7-1)"),
    ("appointment", "rule_actor", "appointment @new->booked: any -> other"): (
        "the venue books: the user's own words about an appointment open the matter and move nothing "
        "(gold: the chat or voice opener leaves the matter at @new); a calendar row is the venue's record"
    ),
    (
        "refund",
        "states",
        "['acknowledged', 'asked', 'granted', 'info_requested', 'refused'] -> "
        "['acknowledged', 'asked', 'granted', 'info_requested', 'paid', 'refused']",
    ): (
        "a granted refund is not over: the money has to come, and `paid` is the state that closes it (D-188)"
    ),
    (
        "refund",
        "terminal",
        "{'granted': 'done', 'refused': 'cancelled'} -> {'paid': 'done', 'refused': 'cancelled'}",
    ): ("granted waits for the money; the booked payment ends the refund (D-188)"),
    (
        "refund",
        "waiting",
        "{'asked': 'seller', 'acknowledged': 'seller', 'info_requested': 'seller'} -> "
        "{'asked': 'seller', 'acknowledged': 'seller', 'info_requested': 'seller', 'granted': 'seller'}",
    ): ("a granted refund waits on the seller for the money (D-188)"),
    ("refund", "rule_added", "payment_booked ->paid"): (
        "the booked payment of a granted refund closes it (D-188)"
    ),
    ("refund", "rule_money", "refund_granted ->granted: +money"): (
        "granting a refund moves money: V14 holds it on any link below confirmed (the rule is terminal too, "
        "so the replay's outcome is unchanged; the flag names what the step is)"
    ),
}


def _diff(old: Playbook, new: Matter) -> set[tuple[str, str, str]]:
    kind = new.matter.kind
    out: set[tuple[str, str, str]] = set()
    if set(old.states) != set(new.state.all):
        out.add((kind, "states", f"{sorted(old.states)} -> {sorted(new.state.all)}"))
    if dict(old.terminal) != dict(new.state.terminal):
        out.add((kind, "terminal", f"{old.terminal} -> {new.state.terminal}"))
    for field in ("identity", "stakes", "fallback", "corroboration"):
        a = getattr(old, field)
        b = getattr(new.matter, field)
        if a != b:
            out.add((kind, field, f"{a} -> {b}"))
    rename = ROLE[kind]
    want_waiting = {s: rename.get(r, r) for s, r in old.waiting.items()}
    if want_waiting != dict(new.state.waiting):
        gone = ", ".join(sorted(set(want_waiting) - set(new.state.waiting)))
        out.add((kind, "waiting", f"{gone} -> (none)" if gone else f"{want_waiting} -> {new.state.waiting}"))
    for role in old.roles:
        if rename.get(role, role) not in new.roles:
            out.add((kind, "role", role))
    # the rules are carried over in order: the old file's i-th rule is the new one's i-th
    for i, r in enumerate(old.rules):
        got = new.rules[i] if i < len(new.rules) else None
        label = f"{r.event} {'@new' if r.from_ == (NEW,) else ''}->{r.to}"
        if got is None or (got.event, got.to) != (r.event, r.to):
            out.add((kind, "rule_missing", label))
            continue
        if set(got.from_) != set(r.from_):
            added = sorted(set(got.from_) - set(r.from_))
            lost = sorted(set(r.from_) - set(got.from_))
            moves = [*(f"+{a}" for a in added), *(f"-{x}" for x in lost)]
            out.add((kind, "rule_from", f"{r.event} ->{r.to}: " + " ".join(moves)))
        if got.actor != r.actor:
            out.add((kind, "rule_actor", f"{label}: {r.actor} -> {got.actor}"))
        if (got.reopens, got.repeatable, got.guard) != (r.reopens, r.repeatable, r.guard):
            out.add((kind, "rule_flags", label))
        if got.money:
            out.add((kind, "rule_money", f"{r.event} ->{r.to}: +money"))
    for extra in new.rules[len(old.rules) :]:
        out.add((kind, "rule_added", f"{extra.event} ->{extra.to}"))
    for start in old.start:  # every opener of the old file opens the new matter, with its debtor
        rule = next((r for r in new.rules if r.event == start.event and NEW in r.from_), None)
        if rule is None or rule.debtor != start.debtor:
            out.add((kind, "start", start.event))
    return out


def test_the_five_playbooks_round_trip_but_for_the_listed_differences() -> None:
    assert set(CATALOG.playbooks) == set(OLD_TO_NEW)
    assert set(CATALOG.graph.matters) == set(OLD_TO_NEW.values())
    found: set[tuple[str, str, str]] = set()
    for old_name, new_name in OLD_TO_NEW.items():
        found |= _diff(CATALOG.playbooks[old_name], CATALOG.graph.matters[new_name])
    assert found == set(DIFFERENCES), {
        "not listed": sorted(found - set(DIFFERENCES)),
        "listed but gone": sorted(set(DIFFERENCES) - found),
    }
    assert all(why.strip() for why in DIFFERENCES.values())


def test_every_kind_an_old_playbook_takes_in_has_an_event_kind_file() -> None:
    """The old playbooks' kinds that no rule names (a payment, a request, a reply) are kinds of the graph:
    the replay records such an event as `context`, never as a step."""
    for old in CATALOG.playbooks.values():
        assert set(old.kinds) <= set(CATALOG.graph.events), old.name


def test_every_kind_an_old_playbook_takes_in_is_a_rule_or_passive_in_the_new_one() -> None:
    """W7-1 (A1's ruling 1): every event kind an old playbook takes in is written in the new playbook, as a
    rule's event or as `passive` (taken in, never moving the state)."""
    for old_name, new_name in OLD_TO_NEW.items():
        new = CATALOG.graph.matters[new_name]
        named = {r.event for r in new.rules} | set(new.passive)
        assert set(CATALOG.playbooks[old_name].kinds) <= named, old_name


# gold's step names (sim/kinds, as the auditor confirmed them; the simulator's `owner_reports_*` are the
# catalog's `user_reports_*`, sim/pisa_sim/oracle_plan.EVENT_KIND): each in its matter, as a rule's event
# (with the state it moves to) or passive
GOLD_STEPS: dict[str, dict[str, str | None]] = {
    "purchase": {
        "inquiry_sent": None,
        "order_placed": "ordered",
        "paid": None,
        "shipped": "shipped",
        "delivered": "delivered",
        "cancelled": "cancelled",
        "delivery_refused": "delivery_refused",
        "delivery_slot_set": None,
        "delivery_slot_moved": None,
        "reference_replaced": None,
        "request_to_owner": None,
    },
    "sale": {
        "user_reports_sale": None,
        "order_placed": "sold",
        "label_created": "label",
        "ship_request": None,
        "picked_up": "handed_to_courier",
        "shipped": "handed_to_courier",
        "delivered": "delivered",
        "cancelled": "cancelled",
        "delivery_refused": None,
        "returned": "returned",
    },
    "refund": {
        "user_reports_refund": None,
        "refund_requested": "asked",
        "acknowledged": "acknowledged",
        "request_to_owner": "info_requested",
        "owner_replied": None,
        "refund_granted": "granted",
        "refund_refused": "refused",
    },
    "appointment": {
        "appointment": "booked|rescheduled",
        "attended": "completed",
        "cancelled": "cancelled",
        "request_to_owner": None,
        "owner_replied": None,
        "acknowledged": None,
    },
    "matter": {
        "request_to_owner": "requested",
        "owner_promise": "promised",
        "owner_replied": "answered",
        "acknowledged": "resolved",
        "done_for_owner": "resolved",
        "owner_request": "awaiting",
        "promise_to_owner": "awaiting",
        "offer_to_owner": "offered",
        "declined": "dropped",
    },
}
PASSIVE_EVERYWHERE = ("waiting_note", "schedule_question")


def test_gold_s_steps_are_in_the_playbooks_with_gold_s_names() -> None:
    for kind, steps in GOLD_STEPS.items():
        m = CATALOG.graph.matters[kind]
        for event, to in steps.items():
            moves = {r.to for r in m.rules if r.event == event}
            if to is None:
                assert event in m.passive and not moves, (kind, event)
            else:
                assert moves == set(to.split("|")), (kind, event, moves)
        assert set(PASSIVE_EVERYWHERE) <= set(m.passive), kind
    assert CATALOG.graph.matters["purchase"].state.terminal.get("delivery_refused") is None


def test_every_terminal_and_money_flag_is_where_the_replay_reads_it() -> None:
    """The replay reads `state.terminal` and a rule's `money` (V14); the matters that move money say so."""
    money: dict[str, Any] = {
        k: [r.event for r in m.rules if r.money] for k, m in CATALOG.graph.matters.items()
    }
    assert money == {
        "purchase": [],
        "sale": [],
        "refund": ["refund_granted"],
        "appointment": [],
        "matter": [],
    }
    for m in CATALOG.graph.matters.values():
        for rule in m.rules:
            if rule.money:
                assert m.matter.stakes == "money"
