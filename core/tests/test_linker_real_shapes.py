"""The linker on answers shaped like a real model's, not the oracle's: a chunk holds several sentences
under one label, keys stand only on the item that carries them (or nowhere), `refers_to` names the open slot
or says "new", replies are threaded by what they answer, and a cancellation is reported as having happened. A
lone sale opens its storyline; a cancellation, read before or after the sale, cancels it; the user's reply
moves the matter it answers; a shop's replies in the refund's thread join the refund, even under a new
subject, and its receipt leaves the refund acknowledged. What keeps the question still keeps it. Synthetic
mail only (example.com)."""

from typing import Any

from pisa.domain.playbooks import CATALOG
from pisa.services import storylines
from tests.mail_world import EventsModel, add_mail, google_account, rows, run_intake, task_rows, with_conn

SHOP = "orders@mercatino-nova.example.com"
CARE = "support@mail.mercatino-nova.example.com"
PERSON = "elena.moretti@example.com"
HELP = "support@mail.harbor-lane-goods.example.com"
ME = "ada.demo@example.com"

SOLD = "You sold: espresso grinder - order ORD-40636"
SOLD_TEXT = (
    "Congratulations! Ben Lanza bought your espresso grinder for EUR 147.00.\n"
    "Order ORD-40636. Please ship it within 3 days."
)
SOLD_QUOTE = "Ben Lanza bought your espresso grinder for EUR 147.00."
CANCEL = "Order ORD-40636 cancelled"
CANCEL_TEXT = (
    "Ben Lanza cancelled order ORD-40636. You do not need to ship the item and the payment will not be "
    "captured."
)
CANCEL_QUOTE = "Ben Lanza cancelled order ORD-40636."


def shaped(model: EventsModel, events: list[dict[str, Any]]) -> Any:
    """The extraction answer a real model gives for the item being read: one label per chunk (the one given,
    else the act of the kind quoted in it), the keys given and no others, `refers_to` the open slot whose
    playbook takes the kind (`refers="open"`) or "new"."""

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
                    "when": "",
                    "keys": [{"kind": k, "value": v} for k, v in e.get("keys", ())],
                    "confidence": e.get("confidence", "high"),
                    "alt_kind": "none",
                    "basis": "",
                }
            )
        return {
            "lang": "en",
            "labels": [{"id": c["id"], "label": labels[c["id"]], "origin": c["origin"]} for c in chunks],
            "events": out,
            "effects": [],
        }

    return go


def stories(db: Any) -> list[tuple[str, str | None, set[tuple[str, str, str]]]]:
    """Each storyline: its playbook, its replayed state and the actions its plan holds."""

    async def go(conn: Any) -> list[tuple[str, str | None, set[tuple[str, str, str]]]]:
        out = []
        for (sid,) in await (
            await conn.execute("SELECT id::text FROM storyline ORDER BY created_at")
        ).fetchall():
            got = await storylines.read(conn, sid)
            assert got is not None
            out.append(
                (got.playbook, got.replay.state, {(a.kind, a.key, a.status) for a in got.plan.actions})
            )
        return out

    return with_conn(db, go)


def lanes(db: Any) -> list[tuple[str, str, str]]:
    return [
        (k, t, r) for k, t, r in rows(db, "SELECT kind, tier, reason FROM item_event ORDER BY created_at, id")
    ]


def sale(model: EventsModel, confidence: str = "high") -> None:
    # the chunk is the whole notice: one label, and the model gives it the act of "please ship it"
    model.answers[SOLD] = shaped(
        model,
        [
            {
                "kind": "order_placed",
                "quote": SOLD_QUOTE,
                "playbook": "marketplace_sale",
                "status": "done",
                "keys": [("order_id", "ORD-40636")],
                "label": "request",
                "confidence": confidence,
            }
        ],
    )


def cancel(model: EventsModel, label: str | None = None) -> None:
    # "the text says it happened": the model reports the cancellation as done
    model.answers[CANCEL] = shaped(
        model,
        [
            {
                "kind": "cancelled",
                "quote": CANCEL_QUOTE,
                "playbook": "marketplace_sale",
                "status": "done",
                "keys": [("order_id", "ORD-40636")],
                "refers": "open",
                "label": label,
            }
        ],
    )


def test_a_lone_sale_opens_its_storyline_and_its_cancellation_closes_it(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT)
    sale(model)
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "sold")]
    assert ("do", "ship", "task") in stories(db)[0][2]
    # the cancellation comes from another address of the shop, in a thread of its own: its key joins it
    add_mail(db, "m2", sender=CARE, subject=CANCEL, text=CANCEL_TEXT, minutes=60)
    cancel(model)
    run_intake(db, secrets_key, model)
    (pb, state, actions), *rest = stories(db)
    assert (pb, state, rest) == ("marketplace_sale", "cancelled", [])
    assert ("do", "ship", "task") not in actions
    assert lanes(db) == [("order_placed", "act", "default"), ("cancelled", "act", "default")]


def test_a_cancellation_read_before_its_sale_cancels_it(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    # sent after the sale, read first: no storyline yet, so the cancellation waits unseen with its key
    add_mail(db, "m2", sender=CARE, subject=CANCEL, text=CANCEL_TEXT, minutes=400)
    cancel(model)
    run_intake(db, secrets_key, model)
    assert stories(db) == []
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT)
    sale(model)
    run_intake(db, secrets_key, model)
    (pb, state, actions), *rest = stories(db)
    assert (pb, state, rest) == ("marketplace_sale", "cancelled", [])
    assert ("do", "ship", "task") not in actions


def test_the_users_reply_moves_the_matter_it_answers(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    add_mail(
        db, "m1", sender=PERSON, subject="Invoice details", thread="t-1",
        text="Please send your company name and VAT number for the invoice.",
    )  # fmt: skip
    add_mail(
        db, "m2", sender=PERSON, subject="Quote for the website", thread="t-2", minutes=10,
        text="Could you send me the quote for the website project?",
    )  # fmt: skip
    for subject, quote in (
        ("Invoice details", "Please send your company name and VAT number for the invoice."),
        ("Quote for the website", "Could you send me the quote for the website project?"),
    ):
        model.answers[subject] = shaped(
            model,
            [{"kind": "request_to_owner", "quote": quote, "playbook": "matter", "status": "requested"}],
        )
    run_intake(db, secrets_key, model)
    # the user's answer, in the first thread: no key; the chunk states facts, so the model labels it so
    add_mail(
        db, "m3", sender=ME, subject="Re: Invoice details", thread="t-1", minutes=20, owner=True,
        text="Company: Studio Demo, VAT number: IT00000000000.",
    )  # fmt: skip
    model.answers["Re: Invoice details"] = shaped(
        model,
        [
            {
                "kind": "owner_replied",
                "quote": "Company: Studio Demo, VAT number: IT00000000000.",
                "playbook": "matter",
                "status": "done",
                "refers": "open",
                "label": "inform",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    (pb1, st1, act1), (pb2, st2, act2) = stories(db)
    assert (pb1, st1, pb2, st2) == ("matter", "answered", "matter", "requested")
    assert not any(kind == "reply" and status == "task" for kind, _, status in act1)
    assert ("reply", "reply", "task") in act2


def refund_thread(db: Any, secrets_key: str, model: EventsModel, reply_subject: str) -> None:
    """The user's refund request (a fact, then the ask, in one chunk) and the shop's answer in its thread,
    which names no order and quotes nothing."""
    add_mail(
        db, "r1", sender=ME, subject="Refund request - order ORD-82606", thread="t-r", owner=True,
        text="For order ORD-82606 (travel kettle): the product arrived damaged.\n"
        "I would like a full refund, thanks.",
    )  # fmt: skip
    model.answers["Refund request - order ORD-82606"] = shaped(
        model,
        [
            {
                "kind": "refund_requested",
                "quote": "I would like a full refund, thanks.",
                "playbook": "refund_support",
                "status": "requested",
                "keys": [("order_id", "ORD-82606")],
                "label": "inform",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    add_mail(
        db, "r2", sender=HELP, subject=reply_subject, thread="t-r", minutes=30,
        text="Thanks for writing. To proceed we need a photo of the damaged item and the box.",
    )  # fmt: skip
    model.answers[reply_subject] = shaped(
        model,
        [
            {
                "kind": "request_to_owner",
                "quote": "To proceed we need a photo of the damaged item and the box.",
                "playbook": "refund_support",
                "status": "requested",
                "refers": "open",
            }
        ],
    )
    run_intake(db, secrets_key, model)


def test_the_shops_reply_joins_the_refund(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    refund_thread(db, secrets_key, model, "Re: Refund request - order ORD-82606")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "info_requested")]


def test_a_reply_under_a_new_subject_still_joins_its_thread(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    refund_thread(db, secrets_key, model, "Your case 4471: photos needed")
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "info_requested")]


def test_a_shops_receipt_leaves_the_refund_acknowledged(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """A refund request, the shop asks for a photo, the user sends it, the shop says it got it. One
    refund storyline, acknowledged: no `matter` opens beside it for the shop's ask, so nothing closes."""
    google_account(db)
    model = EventsModel()
    refund_thread(db, secrets_key, model, "Re: Refund request - order ORD-82606")
    add_mail(
        db, "r3", sender=ME, subject="Re: Refund request - order ORD-82606", thread="t-r", minutes=60,
        owner=True, text="Here is the photo of the damage, attached.",
    )  # fmt: skip
    model.answers["Re: Refund request - order ORD-82606"] = shaped(
        model,
        [
            {
                "kind": "owner_replied",
                "quote": "Here is the photo of the damage, attached.",
                "playbook": "refund_support",
                "status": "done",
                "refers": "open",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    add_mail(
        db, "r4", sender=HELP, subject="RE: Refund request - order ORD-82606", thread="t-r", minutes=90,
        text="Thanks, we have received the photo.",
    )  # fmt: skip
    model.answers["RE: Refund request - order ORD-82606"] = shaped(
        model,
        [
            {
                "kind": "acknowledged",
                "quote": "Thanks, we have received the photo.",
                "playbook": "refund_support",
                "status": "done",
                "refers": "open",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("refund_support", "acknowledged")]


# --- what keeps the question still keeps it ---------------------------------------------------------------


def test_a_medium_reading_of_a_sale_still_waits_for_the_user(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT)
    sale(model, confidence="medium")
    run_intake(db, secrets_key, model)
    # round 4: the sale opens, provisional: its question still waits for the user, "ship" is a proposal
    assert stories(db) == [("marketplace_sale", "sold", {("do", "ship", "proposal")})]
    assert rows(db, "SELECT standing FROM storyline") == [("provisional",)] and task_rows(db) == []
    assert lanes(db) == [("order_placed", "forse", "high_stakes")]


def test_a_closing_whose_label_disagrees_keeps_the_question(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    google_account(db)
    model = EventsModel()
    add_mail(db, "m1", sender=SHOP, subject=SOLD, text=SOLD_TEXT)
    sale(model)
    run_intake(db, secrets_key, model)
    add_mail(db, "m2", sender=CARE, subject=CANCEL, text=CANCEL_TEXT, minutes=60)
    cancel(model, label="offer")
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "sold")]
    assert lanes(db)[-1] == ("cancelled", "forse", "act_mismatch")


def test_a_cancellation_asked_for_is_not_one(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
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
                "quote": CANCEL_QUOTE,
                "playbook": "marketplace_sale",
                "status": "requested",
                "keys": [("order_id", "ORD-40636")],
                "refers": "open",
            }
        ],
    )
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("marketplace_sale", "sold")]
    assert lanes(db)[-1] == ("cancelled", "show", "not_asserted")
