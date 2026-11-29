"""The tier lanes on answers shaped like a real model's: the events that move a storyline replay, and what
keeps the question still keeps it.

- The user's own request or reply is the user's word: it acts even when the model offered a second kind or
  read it at medium confidence (a refund request, the user's photo).
- Stakes are the kind's: a courier's status is not money, a sale or a payment is.
- A cancellation the platform reports ("X cancelled order ...") is labelled as a report: that label backs the
  cancel. A label that disagrees still keeps the question.
- A shop's receipt in the refund's thread is placed on the refund, not held unplaced.
- A booking opens its storyline when its date does not resolve; only the date is left unset. A reschedule
  whose date does not resolve still keeps the question.
- The request in the item that opens a booking or a sale never opens a matter beside it, even when the opener
  waits apart.

Synthetic mail only (example.com)."""

from typing import Any

import pytest

from pisa.domain.playbooks import CATALOG
from pisa.domain.tiering import stakes_of
from pisa.services import storylines
from pisa.services.storylines import OwnerContext
from tests.conftest import pair_v2_key
from tests.mail_world import (
    NOW,
    EventsModel,
    add_mail,
    google_account,
    rows,
    run_intake,
    task_rows,
    with_conn,
)
from tests.test_linker_real_shapes import (
    CANCEL,
    CANCEL_TEXT,
    CARE,
    SHOP,
    SOLD,
    SOLD_TEXT,
    lanes,
    sale,
    stories,
)

ME = "ada.demo@example.com"
HELP = "support@mail.brivio-casa.example.com"
COURIER = "tracking@rapido-nord.example.com"
CLINIC = "booking@alba-dental-care.example.com"


def shaped(model: EventsModel, events: list[dict[str, Any]], lang: str = "en") -> Any:
    """A real model's answer for the item being read: one label per chunk (the one given, else the act of the
    kind quoted in it), the keys given, `refers_to` the open slot that takes the kind (`refers="open"`) or
    "new", and the model's own confidence, second kind and date words."""

    def go() -> dict[str, Any]:
        body = model.seen[-1]["body"]
        chunks = body["chunks"]
        labels = {c["id"]: "none" for c in chunks}
        out = []
        for e in events:
            flat = " ".join(e["quote"].split())
            cid = next(c["id"] for c in chunks if flat in " ".join(c["text"].replace("ˆ", " ").split()))
            labels[cid] = e.get("label") or CATALOG.kinds[e["kind"]].act
            slot = "new"
            if e.get("refers") == "open":
                slot = next(
                    (o["id"] for o in body["open"] if e["kind"] in CATALOG.playbooks[o["playbook"]].kinds),
                    "new",
                )
            out.append(
                {
                    "chunk_ids": [cid],
                    "quote": e["quote"],
                    "kind": e["kind"],
                    "playbook": e["playbook"],
                    "status": e["status"],
                    "conditional": False,
                    "refers_to": slot,
                    "when": e.get("when", ""),
                    "keys": [{"kind": k, "value": v} for k, v in e.get("keys", ())],
                    "confidence": e.get("confidence", "high"),
                    "alt_kind": e.get("alt_kind", "none"),
                    "basis": e.get("basis", ""),
                }
            )
        return {
            "lang": lang,
            "labels": [{"id": c["id"], "label": labels[c["id"]], "origin": c["origin"]} for c in chunks],
            "events": out,
            "effects": [],
        }

    return go


def lane_of(db: Any, kind: str) -> tuple[str, str]:
    got = rows(
        db, "SELECT tier, reason FROM item_event WHERE kind = %s ORDER BY created_at DESC LIMIT 1", kind
    )
    return got[0]


def trust(db: Any, address: str) -> None:
    db.execute("INSERT INTO sender_rule (address, rule) VALUES (%s, 'trusted')", (address,))


# --- 1. the user's own request or reply is the user's word -------------------------------------------------

REFUND = "Richiesta di rimborso - ordine ORD-21503"
REFUND_TEXT = (
    "Ordine ORD-21503 (bollitore): il prodotto è arrivato danneggiato.\nVorrei un rimborso completo, grazie."
)
REFUND_QUOTE = "Vorrei un rimborso completo, grazie."


def refund_request(db: Any, secrets_key: str, model: EventsModel, *, sent: bool = True, **read: Any) -> None:
    """S053: the user's own refund request, with a second kind the model offered. `sent=False`: the same mail
    arriving in the inbox with the user's address in its `From` (not from their SENT folder)."""
    add_mail(db, "r1", sender=ME, subject=REFUND, text=REFUND_TEXT, thread="t-r", owner=sent)
    if (
        not sent
    ):  # the Gmail connector's segmenter reads the author from `From` (author_of): the user's address
        db.execute(
            "UPDATE source_chunk SET author = 'owner' WHERE item_id = "
            "(SELECT id FROM source_item WHERE source_ref = 'r1')"
        )
    model.answers[REFUND] = shaped(
        model,
        [
            {
                "kind": "refund_requested",
                "quote": REFUND_QUOTE,
                "playbook": "refund_support",
                "status": "requested",
                "keys": [("order_id", "ORD-21503")],
                "alt_kind": read.get("alt_kind", "owner_request"),
                "confidence": read.get("confidence", "high"),
            }
        ],
        lang="it",
    )
    run_intake(db, secrets_key, model)


def test_the_users_own_refund_request_opens_the_refund_whatever_its_second_reading(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    refund_request(db, secrets_key, model)
    assert lanes(db) == [("refund_requested", "act", "owner_authored")]
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "asked")]


def test_the_users_own_refund_request_at_medium_confidence_still_acts(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    refund_request(db, secrets_key, model, alt_kind="none", confidence="medium")
    assert lanes(db) == [("refund_requested", "act", "owner_authored")]
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "asked")]


def test_a_forged_from_is_never_the_users_word(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """E1 OW-1: an inbound mail whose `From` is the user's address but that is not in their SENT folder is
    never the user's own words: its money step at medium confidence keeps the question, where the same text
    from the SENT folder acts (the test above)."""
    google_account(db)
    model = EventsModel()
    refund_request(db, secrets_key, model, sent=False, alt_kind="none", confidence="medium")
    got = rows(db, "SELECT tier, reason FROM item_event")
    assert got and all(tier != "act" and reason != "owner_authored" for tier, reason in got)


def test_the_refund_thread_ends_acknowledged_and_no_matter_resolves(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """S073: the request, the shop's ask for a photo, the user's photo (read at medium), the shop's receipt.
    One refund, acknowledged: the shop's ask opens no matter, so its receipt closes nothing."""
    google_account(db)
    model = EventsModel()
    refund_request(db, secrets_key, model)
    steps = [
        (
            "r2",
            HELP,
            "Re: " + REFUND,
            "Per procedere ci serve una foto dell'articolo danneggiato e dell'imballo.",
            "request_to_owner",
            "requested",
            False,
            "high",
        ),
        (
            "r3",
            ME,
            "Re: Re: " + REFUND,
            "Ecco la foto del danno, in allegato.",
            "owner_replied",
            "done",
            True,
            "medium",
        ),
        (
            "r4",
            HELP,
            "RE: " + REFUND,
            "Grazie, abbiamo ricevuto la foto.",
            "acknowledged",
            "done",
            False,
            "high",
        ),
    ]
    for n, (mid, sender, subject, text, kind, status, owner, confidence) in enumerate(steps, 1):
        add_mail(
            db, mid, sender=sender, subject=subject, text=text, thread="t-r", minutes=30 * n, owner=owner
        )
        model.answers[subject] = shaped(
            model,
            [
                {
                    "kind": kind,
                    "quote": text,
                    "playbook": "refund_support",
                    "status": status,
                    "refers": "open",
                    "confidence": confidence,
                }
            ],
            lang="it",
        )
        run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "acknowledged")]
    assert lane_of(db, "owner_replied") == ("act", "owner_authored")


# --- 4. a reply in the thread is placed on the thread's storyline -----------------------------------------


def test_the_shops_receipt_is_placed_on_the_refund_not_held(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """S056: the shop's "sorry about that" receipt, in the refund's own thread."""
    google_account(db)
    model = EventsModel()
    refund_request(db, secrets_key, model)
    add_mail(
        db,
        "r2",
        sender=HELP,
        subject="Re: " + REFUND,
        text="Ci dispiace, abbiamo ricevuto la richiesta.",
        thread="t-r",
        minutes=30,
    )
    model.answers["Re: " + REFUND] = shaped(
        model,
        [
            {
                "kind": "acknowledged",
                "quote": "Ci dispiace, abbiamo ricevuto la richiesta.",
                "playbook": "refund_support",
                "status": "done",
                "refers": "open",
            }
        ],
        lang="it",
    )
    run_intake(db, secrets_key, model)
    assert lane_of(db, "acknowledged") == ("act", "default")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "acknowledged")]


def test_a_reply_confirms_a_request_that_opened_provisional(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """A person's request read at medium opens its matter, provisional; the user's answer confirms it."""
    google_account(db)
    model = EventsModel()
    ask = "Could you send me the signed lease before Friday?"
    add_mail(db, "q1", sender="mia.ross@example.com", subject="Lease", text=ask, thread="t-q")
    model.answers["Lease"] = shaped(
        model,
        [
            {
                "kind": "request_to_owner",
                "quote": ask,
                "playbook": "matter",
                "status": "requested",
                "confidence": "medium",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    add_mail(
        db,
        "q2",
        sender=ME,
        subject="Re: Lease",
        text="Here it is, signed.",
        thread="t-q",
        minutes=20,
        owner=True,
    )
    model.answers["Re: Lease"] = shaped(
        model,
        [
            {
                "kind": "owner_replied",
                "quote": "Here it is, signed.",
                "playbook": "matter",
                "status": "done",
                "refers": "open",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    # round 4 (provisional matters): the doubtful ask opened its matter, provisional; the user's own reply in
    # the thread corroborates it, so the ask replays and the reply answers it
    assert lane_of(db, "request_to_owner") == ("act", "corroborated")
    assert lane_of(db, "owner_replied") == ("act", "owner_authored")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("matter", "answered")]
    assert rows(db, "SELECT standing FROM storyline") == [("confirmed",)]


# --- 2. stakes are the kind's -----------------------------------------------------------------------------


def test_stakes_are_the_kinds() -> None:
    for kind in ("label_created", "picked_up", "shipped", "delivered"):
        for pb in ("marketplace_sale", "purchase_delivery"):
            if kind in CATALOG.playbooks[pb].kinds:
                assert stakes_of(CATALOG, pb, kind) == "normal", (pb, kind)
    for pb, kind in (
        ("marketplace_sale", "order_placed"),
        ("marketplace_sale", "cancelled"),
        ("marketplace_sale", "returned"),
        ("purchase_delivery", "paid"),
        ("purchase_delivery", "request_to_owner"),
        ("refund_support", "refund_requested"),
        ("refund_support", "refund_granted"),
        ("refund_support", "acknowledged"),
    ):
        assert stakes_of(CATALOG, pb, kind) == "money", (pb, kind)
    assert stakes_of(CATALOG, "booking_appointment", "cancelled") == "normal"
    assert stakes_of(CATALOG, None, "delivered") == "normal"


DELIVERED = "Il pacco TRK7395554516 è stato consegnato il 7 dicembre."


def courier(db: Any, secrets_key: str, model: EventsModel, confidence: str) -> None:
    """S008: a sale, then the courier's delivery notice with the parcel's key the sale's label carried."""
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT + " Tracking TRK7395554516.")
    sale(model)
    model.answers[SOLD] = shaped(
        model,
        [
            {
                "kind": "order_placed",
                "quote": "Ben Lanza bought your espresso grinder for EUR 147.00.",
                "playbook": "marketplace_sale",
                "status": "done",
                "keys": [("order_id", "ORD-40636"), ("tracking", "TRK7395554516")],
                "label": "request",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    add_mail(db, "m2", sender=COURIER, subject="Consegna TRK7395554516", text=DELIVERED, minutes=60)
    model.answers["Consegna TRK7395554516"] = shaped(
        model,
        [
            {
                "kind": "delivered",
                "quote": DELIVERED,
                "playbook": "marketplace_sale",
                "status": "done",
                "keys": [("tracking", "TRK7395554516")],
                "refers": "open",
                "confidence": confidence,
            }
        ],
        lang="it",
    )
    run_intake(db, secrets_key, model)


def test_a_couriers_status_is_not_high_stakes(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    courier(db, secrets_key, model, "medium")
    # still a medium reading, so it waits apart: but for that, not for money
    assert lane_of(db, "delivered") == ("forse", "medium_confidence")
    assert rows(db, "SELECT why FROM forse_item") == [(["medium_confidence"],)]


def test_a_trusted_couriers_status_acts_at_medium(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    trust(db, COURIER)
    model = EventsModel()
    courier(db, secrets_key, model, "medium")
    assert lane_of(db, "delivered") == ("act", "sender_trusted")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "delivered")]


def test_a_trusted_shops_sale_at_medium_still_waits(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Kept: money on a medium reading keeps the question, whatever the sender's rule."""
    google_account(db)
    trust(db, SHOP)
    model = EventsModel()
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT)
    sale(model, confidence="medium")
    run_intake(db, secrets_key, model)
    assert lanes(db) == [("order_placed", "forse", "high_stakes")]


# --- 3. a reported cancellation is a cancellation ---------------------------------------------------------


def cancel_labelled(db: Any, secrets_key: str, label: str, confidence: str = "high") -> EventsModel:
    """S001: the sale, then the platform's "Ben Lanza cancelled order ORD-40636." under one label."""
    google_account(db)
    model = EventsModel()
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT)
    sale(model)
    run_intake(db, secrets_key, model)
    add_mail(db, "m2", sender=CARE, subject=CANCEL, text=CANCEL_TEXT, minutes=60)
    model.answers[CANCEL] = shaped(
        model,
        [
            {
                "kind": "cancelled",
                "quote": "Ben Lanza cancelled order ORD-40636.",
                "playbook": "marketplace_sale",
                "status": "done",
                "keys": [("order_id", "ORD-40636")],
                "refers": "open",
                "label": label,
                "confidence": confidence,
            }
        ],
    )
    run_intake(db, secrets_key, model)
    return model


@pytest.mark.parametrize("label", ["report_done", "inform"])
def test_a_cancellation_labelled_as_a_report_cancels_the_sale(db, secrets_key, label) -> None:  # type: ignore[no-untyped-def]
    cancel_labelled(db, secrets_key, label)
    assert lanes(db)[-1] == ("cancelled", "act", "default")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "cancelled")]


@pytest.mark.parametrize("label", ["request", "offer"])
def test_a_cancellation_whose_label_disagrees_keeps_the_question(db, secrets_key, label) -> None:  # type: ignore[no-untyped-def]
    """Kept: a label that disagrees with the cancel (asked for, offered) is a disputed cancel."""
    cancel_labelled(db, secrets_key, label)
    assert lanes(db)[-1] == ("cancelled", "forse", "act_mismatch")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "sold")]


def test_a_medium_cancellation_keeps_the_question(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Kept: a closing needs a high reading, whatever its label."""
    cancel_labelled(db, secrets_key, "report_done", confidence="medium")
    assert lanes(db)[-1][:2] == ("cancelled", "forse")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "sold")]


def test_a_refused_refund_is_not_backed_by_a_report_label() -> None:
    """The label a report gives backs the cancel only: a refusal is a refusal."""
    assert set(CATALOG.kinds["cancelled"].labels) == {"report_done", "inform"}
    assert CATALOG.kinds["refund_refused"].labels == ()


# --- 5. a booking opens with its date unresolved -----------------------------------------------------------

BOOKED = "Appointment confirmation APT-8974"
BOOKED_TEXT = (
    "Your appointment at Alba Dental Care is booked for 11 December at 15:30. Reference: APT-8974. "
    "Please arrive 10 minutes early.\n\nPlease confirm by replying to this email."
)
BOOKED_QUOTE = "Your appointment at Alba Dental Care is booked for 11 December at 15:30."
CONFIRM = "Please confirm by replying to this email."


def booking(db: Any, secrets_key: str, model: EventsModel, *, confidence: str = "high") -> None:
    """S083: the booking and its "please confirm", the date words not given (or not resolved)."""
    add_mail(db, "b1", sender=CLINIC, subject=BOOKED, text=BOOKED_TEXT, thread="t-b")
    model.answers[BOOKED] = shaped(
        model,
        [
            {
                "kind": "request_to_owner",
                "quote": CONFIRM,
                "playbook": "booking_appointment",
                "status": "requested",
            },
            {
                "kind": "appointment",
                "quote": BOOKED_QUOTE,
                "playbook": "booking_appointment",
                "status": "done",
                "keys": [("booking_ref", "APT-8974")],
                "confidence": confidence,
            },
        ],
    )
    run_intake(db, secrets_key, model)


def test_a_booking_opens_with_its_date_unresolved_and_asks_to_confirm(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    booking(db, secrets_key, model)
    assert lane_of(db, "appointment") == ("act", "default")
    (pb, state, actions), *rest = stories(db)
    assert (pb, state, rest) == ("booking_appointment", "booked", [])
    assert ("reply", "confirm", "task") in actions
    # only the date is held: unset, and the flag says why
    assert rows(db, "SELECT occurred_at, flags FROM item_event WHERE kind = 'appointment'") == [
        (None, ["date_unresolved"])
    ]


def test_a_booking_that_waits_apart_opens_no_matter_for_its_request(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """A medium booking opens, provisional (round 4): proposals only. Its own "please confirm", in the same
    mail, is no second witness: it waits on the booking, and opens nothing beside it."""
    google_account(db)
    model = EventsModel()
    booking(db, secrets_key, model, confidence="medium")
    assert lane_of(db, "appointment") == ("forse", "medium_confidence")
    assert stories(db) == [
        (
            "booking_appointment",
            "booked",
            {("do", "attend", "proposal"), ("prepare", "bring_documents", "proposal")},
        )
    ]
    assert rows(db, "SELECT standing FROM storyline") == [("provisional",)] and task_rows(db) == []
    assert rows(db, "SELECT pending FROM storyline_event WHERE kind = 'request_to_owner'") == [
        ("provisional",)
    ]


def test_a_sale_that_waits_apart_opens_no_matter_for_its_ship_request(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """S005: the sale read with a second kind waits apart; its "please ship it" opens no matter."""
    google_account(db)
    model = EventsModel()
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT.replace("\n", " "))
    model.answers[SOLD] = shaped(
        model,
        [
            {
                "kind": "order_placed",
                "quote": "Ben Lanza bought your espresso grinder for EUR 147.00.",
                "playbook": "marketplace_sale",
                "status": "done",
                "keys": [("order_id", "ORD-40636")],
                "alt_kind": "paid",
            },
            {
                "kind": "request_to_owner",
                "quote": "Please ship it within 3 days.",
                "playbook": "matter",
                "status": "requested",
            },
        ],
    )
    run_intake(db, secrets_key, model)
    assert lane_of(db, "order_placed") == ("forse", "second_reading")
    # round 4: the sale opens, provisional: "ship" is a proposal, and no matter opens beside it
    assert stories(db) == [("marketplace_sale", "sold", {("do", "ship", "proposal")})]
    assert rows(db, "SELECT standing FROM storyline") == [("provisional",)] and task_rows(db) == []


def test_a_reschedule_whose_date_does_not_resolve_keeps_the_question(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Kept: on an open booking, a move to a date that does not resolve waits apart; the booking stays."""
    google_account(db)
    model = EventsModel()
    booking(db, secrets_key, model)
    moved = "Your appointment APT-8974 has been moved to a new time."
    add_mail(
        db, "b2", sender=CLINIC, subject="Appointment APT-8974 moved", text=moved, thread="t-b2", minutes=60
    )
    model.answers["Appointment APT-8974 moved"] = shaped(
        model,
        [
            {
                "kind": "appointment",
                "quote": moved,
                "playbook": "booking_appointment",
                "status": "done",
                "keys": [("booking_ref", "APT-8974")],
                "refers": "open",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    assert lane_of(db, "appointment") == ("forse", "unresolved_date")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("booking_appointment", "booked")]


# --- a medium reading of a step moves it ------------------------------------------------------------------

STORE = "orders@lumen-shop.example.com"
BOUGHT = "Your order ORD-7720 is confirmed"
SHIPPED = "Your order ORD-7720 has shipped"
SHIPPED_TEXT = "Your order ORD-7720 has left our warehouse."
OWNER_CTX = OwnerContext(names=("ada demo", "ada.demo"), tz="Europe/Rome", italian=False)


@pytest.fixture
def auth(client, db):  # type: ignore[no-untyped-def]
    _, token, _ = pair_v2_key(db, "iPhone", "ios")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.patch("/v1/settings", headers=headers, json={"language": "en-US"}).status_code == 200
    return headers


def purchase(db: Any, secrets_key: str, model: EventsModel) -> None:
    """The user's order, confirmed by the shop: an open purchase, keyed by its order number."""
    text = "Thanks for your order ORD-7720: one desk lamp."
    add_mail(db, "p1", sender=STORE, subject=BOUGHT, text=text, thread="t-p1")
    model.answers[BOUGHT] = shaped(
        model,
        [
            {
                "kind": "order_placed",
                "quote": text,
                "playbook": "purchase_delivery",
                "status": "done",
                "keys": [("order_id", "ORD-7720")],
            }
        ],
    )
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("purchase_delivery", "ordered")]


def step(db: Any, secrets_key: str, model: EventsModel, kind: str, text: str, *, keyed: bool) -> None:
    """A later mail of the shop in a thread of its own, read at medium: with the order's key (a hard link),
    or without it, where only the model's own pick names the purchase (a soft link)."""
    subject = f"About {kind}"
    add_mail(db, f"p-{kind}", sender=STORE, subject=subject, text=text, thread=f"t-{kind}", minutes=60)
    model.answers[subject] = shaped(
        model,
        [
            {
                "kind": kind,
                "quote": text,
                "playbook": "purchase_delivery",
                "status": "requested" if kind == "request_to_owner" else "done",
                "keys": [("order_id", "ORD-7720")] if keyed else [],
                "refers": "open",
                "confidence": "medium",
                "basis": "the shop says the order left",
            }
        ],
    )
    run_intake(db, secrets_key, model)


def test_a_medium_step_on_a_hard_link_moves_and_stays_undoable(client, db, secrets_key, auth) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    purchase(db, secrets_key, model)
    step(db, secrets_key, model, "shipped", SHIPPED_TEXT, keyed=True)
    assert lane_of(db, "shipped") == ("act", "expected_step")  # round 4: the purchase waits for it
    assert [(pb, st) for pb, st, _ in stories(db)] == [("purchase_delivery", "shipped")]
    # its card shows where it came from, the basis and the confidence
    sid = rows(db, "SELECT id::text FROM storyline")[0][0]
    events = client.get(f"/v1/storylines/{sid}", headers=auth).json()["events"]
    shipped = next(e for e in events if e["kind"] == "shipped")
    evidence = shipped["evidence"]
    assert (evidence["quote"], evidence["confidence"], evidence["basis"]) == (
        SHIPPED_TEXT,
        "medium",
        "the shop says the order left",
    )
    # and the user takes it back: the state returns, and the change it made is marked undone
    assert with_conn(db, lambda c: storylines.undo_event(c, shipped["id"], NOW, OWNER_CTX))
    assert [(pb, st) for pb, st, _ in stories(db)] == [("purchase_delivery", "ordered")]
    assert rows(
        db,
        "SELECT count(*) FROM storyline_change WHERE storyline_event_id = %s AND undone_at IS NULL "
        "AND kind <> 'undone'",
        shipped["id"],
    ) == [(0,)]
    assert rows(db, "SELECT count(*) FROM storyline_change WHERE storyline_event_id = %s", shipped["id"])[0][
        0
    ]


def test_a_medium_step_with_no_link_does_not_move(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Kept: without its key or thread the shop's mail is offered no slot, so nothing links it to the purchase
    (a soft link, the model's own pick among the slots, keeps the question: `test_tiers_table`)."""
    google_account(db)
    model = EventsModel()
    purchase(db, secrets_key, model)
    step(db, secrets_key, model, "shipped", "Your desk lamp has left our warehouse.", keyed=False)
    assert lane_of(db, "shipped") == ("hold", "unplaced")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("purchase_delivery", "ordered")]


def test_a_medium_money_step_keeps_the_question(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    purchase(db, secrets_key, model)
    step(db, secrets_key, model, "request_to_owner", "Please pay the customs fee for ORD-7720.", keyed=True)
    assert lane_of(db, "request_to_owner") == ("forse", "high_stakes")


def test_a_medium_closing_on_a_hard_link_keeps_the_question(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Kept: a delivery closes a purchase, and a closing needs a high reading."""
    google_account(db)
    model = EventsModel()
    purchase(db, secrets_key, model)
    step(db, secrets_key, model, "delivered", "Your order ORD-7720 was delivered today.", keyed=True)
    assert lane_of(db, "delivered") == ("forse", "medium_confidence")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("purchase_delivery", "ordered")]
