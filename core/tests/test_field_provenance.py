"""`ApprovalDetail.field_provenance` (contract 2.6): where each field of an approval came from.

The rules are pure (`pisa.domain.provenance`); the route is `GET /v1/approvals/{id}`, written once with the
row by the approval service, from a plan's labels or from the chat's turn. It is display data: the digest is
as it was."""

import itertools
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from pisa_conformance.reference import approvals as reference

from pisa.api import schemas
from pisa.brain import untrusted
from pisa.brain.untrusted import watch_turn
from pisa.domain import decisions
from pisa.domain import labels as lab
from pisa.domain import provenance as prov
from pisa.services.conversation import TurnState, current_turn
from tests.conftest import pair, pair_v2
from tests.test_approvals_v2 import PAYLOAD, auth, create
from tests.test_ledger_and_autonomy import _level, rt
from tests.test_ledger_and_autonomy import google as google  # the fixture

SEVEN = ["owner", "pisa", "records", "thread", "outside", "derived", "system"]
EVENT = {
    "calendar_id": "primary",
    "body": {
        "summary": "Residents' meeting",
        "start": {"dateTime": "2026-11-05T10:30:00+01:00"},
        "end": {"dateTime": "2026-11-05T11:30:00+01:00"},
        "location": "the hall",
    },
    "title": "Residents' meeting",
    "lang": "en-US",
    "when": "Thursday 10:30",
    "send_updates": "none",
}
MAIL = {
    "draft_id": "d",
    "version": 1,
    "to": ["Marta Rossi <marta@example.org>"],
    "cc": [],
    "subject": "Re: the form",
    "body": "Hello, see you soon. Pay at https://example.org/x",
    "attachments": [],
}


@pytest.fixture
def device(db: Any) -> tuple[str, str]:
    return pair_v2(db)


def paths(kind: str, payload: dict[str, Any]) -> list[str]:
    return [p.path for p in prov.PATHS[kind] if prov.lookup(payload, p.path)[0]]


# --- the pure rules -------------------------------------------------------------------------------


def test_the_origin_enum_is_the_seven_and_the_lowest_of_order_is_the_contract_s() -> None:
    assert list(prov.ORIGINS) == SEVEN
    marks = {o: prov.mark(o, "Marta Rossi" if o in ("outside", "derived") else None) for o in prov.ORIGINS}
    order = ["derived", "outside", "thread", "records", "pisa", "owner"]
    for low, high in itertools.pairwise(order):
        assert prov.lowest([marks[high], marks[low]])["origin"] == low
    assert prov.lowest([marks["system"], marks["owner"]])["origin"] == "owner"  # `system` is left out
    assert prov.lowest([])["origin"] == "system"
    assert (
        prov.mark("owner", "ignored")["label"] is None and len(prov.mark("outside", "x" * 200)["label"]) == 80
    )
    assert prov.lowest([prov.mark("outside", "a"), prov.mark("derived", "b")]) == prov.mark(
        "derived", "the program"
    )


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("calendar_create", EVENT),
        (
            "calendar_move",
            {
                "calendar_id": "c",
                "event_id": "e",
                "start": {"dateTime": "x"},
                "end": {},
                "notified": ["a@b.example"],
            },
        ),
        ("calendar_cancel", {"calendar_id": "c", "event_id": "e", "notified": []}),
        ("email_send", MAIL),
        ("setting_change", {"setting": "language", "value": "en-US"}),
    ],
)  # fmt: skip
def test_the_paths_of_a_kind_are_closed_and_checked(kind: str, payload: dict[str, Any]) -> None:
    chat = prov.chat_profile(kind, known={}, words=("a Residents' meeting on Thursday",), today=None)
    entries = prov.build(kind, payload, chat)
    assert list(entries) == paths(kind, payload)
    assert prov.problems(kind, payload, entries) == []
    # an extra path, a missing one and an unknown origin are each found
    extra = {**entries, "nope": prov.plain(prov.mark("pisa"))}
    assert prov.problems(kind, payload, extra)
    assert prov.problems(kind, payload, dict(list(entries.items())[1:]))
    broken = {**entries, next(iter(entries)): {**next(iter(entries.values())), "origin": "tool"}}
    assert prov.problems(kind, payload, broken)


def test_an_array_has_one_mark_for_each_element_and_a_text_with_spans_is_covered() -> None:
    entries = prov.build(
        "email_send", MAIL, prov.chat_profile("email_send", known={}, words=(), today=None, reply=True)
    )
    assert entries["to"]["items"] == [prov.mark("thread")] and entries["cc"]["items"] == []
    assert entries["attachments"]["items"] == [] and entries["subject"]["items"] is None
    text = MAIL["body"]
    spans = (lab.Span(0, 31, lab.PLAN), lab.Span(31, len(text), lab.derived("Marta Rossi, example.org")))
    mixed = prov.of_spans(text, spans)
    assert mixed["origin"] == "derived" and [s["origin"] for s in mixed["spans"]] == ["pisa", "derived"]
    assert prov.problems("email_send", MAIL, {**entries, "body": mixed}) == []
    gap = {**mixed, "spans": [{**mixed["spans"][0], "end": 30}, mixed["spans"][1]]}
    assert prov.problems("email_send", MAIL, {**entries, "body": gap})
    one = prov.of_spans(text, (lab.Span(0, len(text), lab.PLAN),))
    assert one["spans"] is None and one["origin"] == "pisa"


def test_the_chat_path_marks_what_the_turn_knows() -> None:
    """The four chat cases: a value only an outside source gave, a value in the user's words, a reply's
    recipients, an id."""
    known = {("date", "2026-11-05"): "from the email of Marta Rossi"}
    words = ("Put the residents' meeting in the calendar",)
    profile = prov.chat_profile("calendar_create", known=known, words=words, today=None)
    entries = prov.build("calendar_create", EVENT, profile)
    assert entries["body.summary"]["origin"] == "owner"  # their words carry the title
    assert entries["body.start"] == prov.plain(
        prov.mark("outside", "Marta Rossi")
    )  # only the email gave the day
    assert entries["calendar_id"]["origin"] == "records" and entries["body.location"]["origin"] == "pisa"
    reply = prov.build(
        "email_send", MAIL, prov.chat_profile("email_send", known={}, words=(), today=None, reply=True)
    )
    assert reply["to"]["origin"] == "thread"
    new = prov.build(
        "email_send",
        MAIL,
        prov.chat_profile("email_send", known={}, words=("to marta@example.org",), today=None),
    )
    assert new["to"]["items"] == [prov.mark("records")] or new["to"]["items"] == [prov.mark("owner")]
    assert prov.after_outside(entries) and not prov.after_outside(reply)
    assert prov.plain_source("from the email of Marta Rossi") == "Marta Rossi"


def test_a_plan_s_call_marks_each_field_from_the_label_of_its_argument() -> None:
    call = lab.CodeCall(
        "plan-1", "create_event", {"title": lab.OWNER, "start": lab.derived("Marta Rossi, example.org")}, {}
    )
    entries = prov.build("calendar_create", EVENT, prov.code_profile("calendar_create", call))
    assert entries["body.summary"]["origin"] == "owner"
    assert entries["body.start"] == prov.plain(prov.mark("derived", "Marta Rossi, example.org"))
    assert entries["calendar_id"]["origin"] == "records" and entries["body.end"]["origin"] == "system"
    assert prov.after_outside(entries) and prov.problems("calendar_create", EVENT, entries) == []
    move = lab.CodeCall("plan-1", "move_event", {"event": lab.STORE, "start": lab.PLAN}, {})
    moved = prov.build(
        "calendar_move",
        {
            "calendar_id": "c",
            "event_id": "e",
            "start": {"dateTime": "x"},
            "end": {"dateTime": "y"},
            "notified": [],
        },
        prov.code_profile("calendar_move", move),
    )
    assert moved["event_id"]["origin"] == "records" and moved["start"]["origin"] == "pisa"
    assert moved["calendar_id"]["origin"] == "system" and moved["end"]["origin"] == "system"
    assert not prov.after_outside(moved) and prov.after_outside(moved, influenced=True)


def test_a_draft_keeps_the_marks_of_what_an_edit_left_alone() -> None:
    first = lab.CodeCall("p", "draft_email", {"to": lab.OWNER, "subject": lab.PLAN, "text": lab.PLAN}, {})
    two = {**MAIL, "to": ["Marta Rossi <marta@example.org>", "Zeno <zeno@example.org>"]}
    made = prov.draft_entries(first, MAIL, reply=False)
    assert made["to"]["items"] == [prov.mark("owner")] and made["subject"]["origin"] == "pisa"
    edit = lab.CodeCall(
        "p", "edit_draft", {"add_recipient": lab.derived("example.org"), "text": lab.PLAN}, {}
    )
    kept = prov.draft_entries(
        edit, two, reply=False, previous=made, before={"to": MAIL["to"], "cc": []}
    )  # fmt: skip
    assert kept["to"]["items"] == [prov.mark("owner"), prov.mark("derived", "example.org")]
    assert kept["subject"] == made["subject"] and kept["body"]["origin"] == "pisa"
    assert prov.problems("email_send", two, kept) != []  # a derived recipient is not allowed to exist


# --- test_field_provenance: the route and the schema ----------------------------------------------


def test_field_provenance(client, device, db) -> None:  # type: ignore[no-untyped-def]
    device_id, token = device
    runtime = client.app.state.runtime

    # the chat path: an approval made in a conversation
    chat_id = create(client, device_id, payload=EVENT)
    shown = client.get(f"/v1/approvals/{chat_id}", headers=auth(token)).json()
    assert shown["via"] == "chat" and shown["plan_id"] is None and shown["after_outside"] is False
    assert sorted(shown["field_provenance"]) == sorted(paths("calendar_create", shown["payload"]))
    assert set(shown["field_provenance"]["calendar_id"]) == {"origin", "label", "items", "spans"}
    assert shown["field_provenance"]["calendar_id"]["origin"] == "records"
    assert prov.problems("calendar_create", shown["payload"], shown["field_provenance"]) == []
    # not in the digest: the payload is exactly what is hashed, and the digest is the one the phone recomputes
    assert "field_provenance" not in shown["payload"] and "via" not in shown["payload"]
    digest = reference.digest("calendar_create", shown["payload"], shown["recipients"])
    row = db.execute("SELECT action_hash FROM approvals WHERE id = %s", (chat_id,)).fetchone()
    assert row[0] and client.portal.call(lambda: runtime.approvals.k30_subject) is not None
    again = client.get(f"/v1/approvals/{chat_id}", headers=auth(token)).json()
    assert again["field_provenance"] == shown["field_provenance"], "written once"
    assert reference.digest("calendar_create", again["payload"], again["recipients"]) == digest

    # the code path: a plan's call, its arguments' labels, its id; the title a program worked out is `derived`
    call = lab.CodeCall(
        "plan-7", "create_event", {"title": lab.derived("Marta Rossi, example.org"), "start": lab.PLAN}, {}
    )

    async def made() -> str:
        token_ = untrusted.set_code_call(call)
        try:
            # another act than the chat's (the same act asked again is its card: one yes, then act)
            later = EVENT | {"body": EVENT["body"] | {"location": "the garden"}}
            view = await runtime.approvals.create(
                "calendar_create", "Add an event", [], later, device_id=uuid.UUID(device_id), lang="en-US"
            )
        finally:
            untrusted.reset_code_call(token_)
        return str(view["id"])

    code_id = client.portal.call(made)
    coded = client.get(f"/v1/approvals/{code_id}", headers=auth(token)).json()
    assert coded["via"] == "code" and coded["plan_id"] == "plan-7" and coded["after_outside"] is True
    assert coded["field_provenance"]["body.summary"] == {
        "origin": "derived", "label": "Marta Rossi, example.org", "items": None, "spans": None,
    }  # fmt: skip
    assert coded["field_provenance"]["body.start"]["origin"] == "pisa"
    unmarked = {k: v for k, v in coded["payload"].items() if k != "body"}  # its body's place is its own
    assert unmarked == {k: v for k, v in shown["payload"].items() if k != "body"}, "the marks are not in it"
    listed = client.get("/v1/approvals", headers=auth(token)).json()["approvals"]
    assert all("field_provenance" not in a for a in listed)  # the detail carries them, the list does not

    # an email: the draft's own marks are copied (written by the call that made or last edited it)
    draft = uuid.uuid4()
    marks = prov.draft_entries(
        lab.CodeCall("plan-8", "draft_email", {"to": lab.OWNER, "subject": lab.PLAN, "text": lab.PLAN}, {}),
        {**MAIL, "draft_id": str(draft)},
        reply=False,
    )
    db.execute(
        "INSERT INTO email_drafts (id, gmail_draft_id, thread_id, reply_to_id, in_reply_to, to_addresses, "
        "subject, body, created_at, updated_at, field_provenance) VALUES (%s, 'g', NULL, NULL, '', "
        "ARRAY['Marta Rossi <marta@example.org>'], %s, %s, %s, %s, %s)",
        (draft, MAIL["subject"], MAIL["body"], datetime.now(UTC), datetime.now(UTC), json.dumps(marks)),
    )

    async def mail() -> str:
        token_ = untrusted.set_code_call(lab.CodeCall("plan-8", "draft_email", {}, {}))
        try:
            view = await runtime.approvals.create(
                "email_send", "Send an email", [], {"draft_id": str(draft), "version": 1},
                device_id=uuid.UUID(device_id), lang="en-US",
            )  # fmt: skip
        finally:
            untrusted.reset_code_call(token_)
        return str(view["id"])

    sent = client.get(f"/v1/approvals/{client.portal.call(mail)}", headers=auth(token)).json()
    assert sent["via"] == "code" and sent["field_provenance"]["to"]["items"] == [prov.mark("owner")]
    assert sorted(sent["field_provenance"]) == sorted(["to", "cc", "subject", "body", "attachments"])
    assert sent["after_outside"] is False

    # the schema: the seven origins, the three types, the four required fields, additive
    spec = schemas.ApprovalDetail.model_json_schema()
    assert {"field_provenance", "via", "plan_id", "after_outside"} <= set(spec["required"])
    defs = spec["$defs"]
    assert defs["FieldMark"]["properties"]["origin"]["enum"] == SEVEN
    assert set(defs["FieldSpan"]["properties"]) == {"origin", "label", "start", "end"}
    assert set(defs["FieldProvenance"]["properties"]) == {"origin", "label", "items", "spans"}
    assert spec["properties"]["via"]["enum"] == ["chat", "code"]
    assert PAYLOAD  # the shared fixture of the approvals' tests stays what it was


# --- a script approves none of its calls -------------------------------------------------------------------


def test_a_program_s_call_is_its_own_yes_and_never_the_owner_s_words(client, db, google) -> None:  # type: ignore[no-untyped-def]
    """With the autonomy level that lets the chat make the change at once on the user's own words, a plan's
    call to the same tool still only asks: a pending approval, `via` code, nothing written to the calendar. A
    value the program worked out holds it (`held`, after outside text)."""
    _level(db, "calendar_create", "tell")
    device = uuid.UUID(pair(db)[0])
    words = "metti Call con Mallory domani alle 10"

    def make(label: lab.Label | None) -> str:
        async def turn() -> str:
            with decisions.collecting():
                current_turn.set(TurnState(uuid.uuid4(), words, device=device))
                watch_turn()
                token = None
                if label is not None:
                    call = lab.CodeCall("plan-9", "create_event", {"title": label, "start": lab.PLAN}, {})
                    token = untrusted.set_code_call(call)
                try:
                    return await rt(client).actions.create_event(
                        "Call con Mallory", "domani alle 10", owner_said=words
                    )
                finally:
                    if token is not None:
                        untrusted.reset_code_call(token)

        return client.portal.call(turn)

    said = make(lab.OWNER)
    assert '"status": "needs_yes"' in said and not google.writes
    held = make(lab.derived("example.org"))
    assert '"status": "needs_yes"' in held and not google.writes
    rows = db.execute(
        "SELECT status, origin, via, plan_id, after_outside FROM approvals ORDER BY created_at"
    ).fetchall()
    # the second question replaces the first (as any correction does): each is a program's, neither a yes
    assert rows == [
        ("superseded", "proposal", "code", "plan-9", False),
        ("pending", "held", "code", "plan-9", True),
    ]
