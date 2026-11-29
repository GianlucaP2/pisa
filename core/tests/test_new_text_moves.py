"""Only the cited item's own new text moves a storyline's state. An event cited on history (a forward; a quote
never passes the gate) opens nothing, not even a provisional storyline, and never replays: it may still
corroborate another item's event, or be shown.

Shaped like §49's rows (the text is invented, synthetic mail only): "Thanks, got it." above a forwarded
"Thursday works for me." booked a matter's visit (S111, en; S132, it), and the model's own demotion of such a
chunk did not stop it.
"""

from typing import Any

import pytest

from pisa.catalog.acts import ACT_STATUS
from pisa.domain.playbooks import CATALOG
from tests.mail_world import EventsModel, add_mail, google_account, rows, run_intake
from tests.test_linker_real_shapes import stories
from tests.test_tier_lanes_real_shapes import ME, shaped

ASKER = "mia.ross@example.com"
COLLEAGUE = "leo.vance@example.net"

# (language, the new text, the forwarded reply under it)
FORWARDS = [
    ("en", "Thanks, got it.", "Thursday works for me."),  # S111
    (
        "it",
        "Grazie. Ancora un dato: puo mandarmi anche un numero di telefono?",
        "Giovedi va bene per me.",
    ),  # S132
    ("de", "Perfekt, danke.", "Donnerstag passt mir gut."),
]


def booking(quote: str, confidence: str = "medium") -> dict[str, Any]:
    return {
        "kind": "appointment",
        "quote": quote,
        "playbook": "booking_appointment",
        "status": ACT_STATUS[CATALOG.kinds["appointment"].act],
        "confidence": confidence,
    }


def standing(db: Any) -> list[str]:
    return [st for (st,) in rows(db, "SELECT standing FROM storyline ORDER BY created_at")]


@pytest.mark.parametrize(("lang", "new", "old"), FORWARDS)
def test_an_event_on_forwarded_words_opens_no_storyline(
    db, secrets_key, lang: str, new: str, old: str
) -> None:  # type: ignore[no-untyped-def]
    """The visit read (at medium) from the forwarded reply: before, it opened a booking, provisional, in state
    booked. Now it waits apart and nothing moves."""
    google_account(db)
    model = EventsModel()
    add_mail(db, "f1", sender=ASKER, subject="Fwd: Site visit", text=new, forwarded=old)
    model.answers["Fwd: Site visit"] = shaped(model, [booking(old)], lang=lang)
    run_intake(db, secrets_key, model)
    assert stories(db) == []
    assert rows(db, "SELECT kind, origin FROM item_event") == [("appointment", "forwarded")]
    assert rows(db, "SELECT count(*) FROM forse_item") == [(1,)]


def test_the_models_own_demotion_opens_no_storyline_either(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """S116's other path: the history came as new text, and the model said it was forwarded. The demotion
    holds: the event is forwarded words, and opens nothing."""
    google_account(db)
    model = EventsModel()
    add_mail(
        db, "f1", sender=ASKER, subject="RE: Sopralluogo", text="Grazie, ricevuto.\n\nGiovedì va bene per me."
    )
    answer = shaped(model, [booking("Giovedì va bene per me.")], lang="it")

    def demoted() -> dict[str, Any]:
        got = answer()
        for label in got["labels"]:
            if label["id"] in got["events"][0]["chunk_ids"]:
                label["origin"] = "forwarded"
        return got

    model.answers["RE: Sopralluogo"] = demoted
    run_intake(db, secrets_key, model)
    assert stories(db) == []
    assert rows(db, "SELECT origin FROM item_event") == [("forwarded",)]


def test_the_same_reading_on_new_text_still_opens_its_storyline(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Guard: the item's own new words, read at medium, open the booking as before (provisional, booked)."""
    google_account(db)
    model = EventsModel()
    said = "Thursday at 10 works, see you then."
    add_mail(db, "f1", sender=ASKER, subject="Site visit", text=said, forwarded="Which day works for you?")
    model.answers["Site visit"] = shaped(model, [booking(said)])
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("booking_appointment", "booked")]
    assert standing(db) == ["provisional"]


def test_a_new_text_step_still_moves_the_state(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Guard: a reply's own new words move its matter, whatever the forwarded history under them says."""
    google_account(db)
    model = EventsModel()
    ask = "Could you send me the signed lease before Friday?"
    add_mail(db, "q1", sender=ASKER, subject="Lease", text=ask, thread="t-q")
    model.answers["Lease"] = shaped(
        model, [{"kind": "request_to_owner", "quote": ask, "playbook": "matter", "status": "requested"}]
    )
    run_intake(db, secrets_key, model)
    add_mail(db, "q2", sender=ME, subject="Re: Lease", text="Here it is, signed.", thread="t-q", minutes=20,
             owner=True)  # fmt: skip
    model.answers["Re: Lease"] = shaped(
        model,
        [{"kind": "owner_replied", "quote": "Here it is, signed.", "playbook": "matter", "status": "done",
          "refers": "open"}],
    )  # fmt: skip
    run_intake(db, secrets_key, model)
    add_mail(db, "q3", sender=ASKER, subject="Re: Lease", text="Got it, thank you!", thread="t-q", minutes=30,
             forwarded="Here it is, signed.")  # fmt: skip
    model.answers["Re: Lease"] = shaped(
        model,
        [{"kind": "acknowledged", "quote": "Got it, thank you!", "playbook": "matter", "status": "done",
          "refers": "open"}],
    )  # fmt: skip
    run_intake(db, secrets_key, model)
    assert [(pb, st) for pb, st, _ in stories(db)] == [("matter", "resolved")]


def test_a_forwarded_item_still_corroborates(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    """Guard: a doubtful ask opens its matter, provisional. A colleague forwards the same ask in the thread:
    the forwarded event moves nothing itself, but it is a second, independent sign, so the matter is
    confirmed and the ask replays."""
    google_account(db)
    model = EventsModel()
    ask = "Could you send me the signed lease before Friday?"
    add_mail(db, "q1", sender=ASKER, subject="Lease", text=ask, thread="t-q")
    model.answers["Lease"] = shaped(
        model,
        [{"kind": "request_to_owner", "quote": ask, "playbook": "matter", "status": "requested",
          "confidence": "medium"}],
    )  # fmt: skip
    run_intake(db, secrets_key, model)
    assert standing(db) == ["provisional"]
    add_mail(db, "q2", sender=COLLEAGUE, subject="Fwd: Lease", text="See Mia's note below.", thread="t-q",
             minutes=30, forwarded=ask)  # fmt: skip
    model.answers["Fwd: Lease"] = shaped(
        model,
        [{"kind": "request_to_owner", "quote": ask, "playbook": "matter", "status": "requested",
          "refers": "open"}],
    )  # fmt: skip
    run_intake(db, secrets_key, model)
    assert standing(db) == ["confirmed"]
    assert [(pb, st) for pb, st, _ in stories(db)] == [("matter", "requested")]
    lanes = rows(db, "SELECT origin, tier, reason FROM item_event ORDER BY created_at")
    assert lanes[0] == ("new", "act", "corroborated")
    assert lanes[1][0] == "forwarded" and lanes[1][1] != "act"
