"""The batched calendar approval (a space's schedule into the calendar): one card for up to 12 new events, one
yes signed over all of them at create_event's own floor, each event created in order with its own key and
reported one by one, each undone on its own, and a card voided by any change to a draft. Against the fake
Google that keeps state; every title, place and time is synthetic."""

import uuid
from typing import Any

import psycopg
import pytest

from pisa.domain.errors import PisaError
from pisa.services import calendar_batch
from tests.actions_fake import ActionsGoogle, connect
from tests.assistant_env import set_settings
from tests.conftest import pair, pair_v2_key
from tests.phone_signing import decide, resume, signed_approval
from tests.test_approvals import pending, run
from tests.test_signing_policy import set_policy, stored_key

SPACE = ""  # the space of each test, made by its `google` fixture (`a_space`)
DRAFTS = [
    {"item_id": "it-1", "title": "Colazione al bar", "start": "domani alle 9", "duration_min": 45},
    {
        "item_id": "it-2",
        "title": "Museo",
        "start": "domani alle 10:30",
        "end": "12:30",
        "place": "Via Esempio 1",
    },
    {"item_id": "it-3", "title": "Concerto", "start": "domani alle 21", "duration_min": 120},
]


class Google(ActionsGoogle):
    """The fake Google, refusing the insert of the titles in `refuse` (400: nothing made), and making those in
    `lost` but answering 503; those in `down` answer 503 and aren't made; the events titled in `unreadable`
    can't be read (503)."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: set[str] = set()
        self.lost: set[str] = set()
        self.unreadable: set[str] = set()
        self.down: set[str] = set()

    def _calendar(self, method: str, path: str, body: Any, if_match: str | None = None) -> Any:
        import httpx

        down = httpx.Response(503, json={"error": {"code": 503, "message": "Backend Error"}})
        if method == "POST" and (body or {}).get("summary") in self.refuse:
            return httpx.Response(400, json={"error": {"code": 400, "message": "Bad Request"}})
        if method == "POST" and (body or {}).get("summary") in self.down:
            return down
        unread = self.events.get(path.rsplit("/events/", 1)[-1], {}).get("summary") in self.unreadable
        if method == "GET" and "/events/" in path and unread:
            return down
        answer = super()._calendar(method, path, body, if_match)
        return down if method == "POST" and (body or {}).get("summary") in self.lost else answer


# the space's schedule, with an item for each draft (the batch takes only items of the space's schedule)
SCHEDULE = {"type": "schedule", "items": [
    {"item_id": f"it-{n}", "start": f"2026-10-21T{8 + n:02d}:00", "title": f"Tappa {n}"} for n in range(1, 13)
]}  # fmt: skip


def a_space(client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A space of his with the schedule, which every test's card is for (`SPACE`)."""
    import functools
    import sys

    spaces = client.app.state.runtime.spaces
    sid = run(client, spaces.create, "Weekend", "it-IT")["space_id"]
    run(client, functools.partial(spaces.change, actor="owner"), sid, 0, [{"op": "add", "block": SCHEDULE}])
    monkeypatch.setattr(sys.modules[__name__], "SPACE", sid)
    return str(sid)


@pytest.fixture
def google(client, http_handler, db, secrets_key, monkeypatch) -> Google:  # type: ignore[no-untyped-def]
    fake = Google()
    http_handler["handler"] = fake
    set_settings(db, {"language": "it-IT"})
    connect(db, secrets_key)
    a_space(client, monkeypatch)
    return fake


APP = {"X-Pisa-Contract": "2.13"}  # the app's contract: the batched card is listed from 2.13


@pytest.fixture
def auth(db: psycopg.Connection) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair(db)[1]}"} | APP


@pytest.fixture
def reported(client: Any) -> list[tuple[str, str, str | None]]:
    """What the batch reports per event, for its space (the space's schedule block takes it)."""
    seen: list[tuple[str, str, str | None]] = []

    async def report(space_id: str, item_id: str, status: str, event_id: str | None) -> None:
        assert space_id == SPACE
        seen.append((item_id, status, event_id))

    client.app.state.runtime.calendar_batch.report = report
    return seen


def batch(client: Any) -> Any:
    return client.app.state.runtime.calendar_batch


def inserts(google: ActionsGoogle) -> list[dict[str, Any]]:
    return [body for method, path, _, body in google.writes if method == "POST" and body]


def card(client: Any, auth: dict[str, str], drafts: list[dict[str, Any]] = DRAFTS) -> dict[str, Any]:
    said = run(client, batch(client).create_events, SPACE, drafts)
    assert "NOT done" in said, said
    (approval,) = pending(client, auth)
    return approval


# --- one card, one signature --------------------------------------------------------------------------------


def test_one_card_for_n_events_with_one_signature_over_all(client, db, google, reported) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "presence")
    phone_id, token, _ = pair_v2_key(db, "iPhone", "ios")
    phone = {"Authorization": f"Bearer {token}"} | APP
    key = stored_key(db, phone_id, "face", "presence")
    approval = card(client, phone)
    assert approval["kind"] == calendar_batch.KIND
    assert approval["summary"] == "Aggiungo 3 eventi al calendario?"
    assert len(approval["details"]) == 3 and approval["details"][0].startswith(
        "«Colazione al bar»: mer 21 ott"
    )
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=phone).json()
    drafts = shown["payload"]["drafts"]
    assert [d["item_id"] for d in drafts] == ["it-1", "it-2", "it-3"] and shown["payload"][
        "space_id"
    ] == SPACE
    assert [d["body"]["summary"] for d in drafts] == ["Colazione al bar", "Museo", "Concerto"]
    assert shown["events"] == [
        {"item_id": i, "title": t, "status": None, "event_id": None, "approval_id": None}
        for i, t in (("it-1", "Colazione al bar"), ("it-2", "Museo"), ("it-3", "Concerto"))
    ]
    assert not google.writes  # nothing before the yes
    body = signed_approval(
        client, phone, key, approval["id"], "face"
    )  # one signature, over the digest of all
    done = resume(client, phone, approval["id"], body)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done" and done.json()["result"] == "Aggiunti 3 eventi al calendario."
    made = inserts(google)
    assert [b["summary"] for b in made] == ["Colazione al bar", "Museo", "Concerto"]  # in order
    assert len({b["id"] for b in made}) == 3  # each with its own idempotency key
    assert [(i, s) for i, s, _ in reported] == [("it-1", "created"), ("it-2", "created"), ("it-3", "created")]
    assert [e for _, _, e in reported] == [b["id"] for b in made]


def test_at_most_twelve_events_and_never_none(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    many = [dict(DRAFTS[0], item_id=f"it-{n}", start=f"domani alle {8 + n % 10}") for n in range(13)]
    for drafts in (many, []):
        with pytest.raises(PisaError) as err:
            run(client, batch(client).create_events, SPACE, drafts)
        assert err.value.code == "validation_failed"
    assert pending(client, auth) == []


# --- the floor ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("floor", ["presence", "biometric"])
def test_the_floor_equals_create_events_and_a_key_below_it_is_refused(client, db, google, floor) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "device", send=floor)
    _, token, _ = pair_v2_key(db, "Laptop", "cli")
    laptop = {"Authorization": f"Bearer {token}"} | APP
    one = run(client, client.app.state.runtime.actions.create_event, "Palestra", "domani alle 18", None, None,
              None, None)  # fmt: skip
    assert "NOT done" in one
    single = next(a for a in pending(client, laptop) if a["kind"] == "calendar_create")
    many = card_among(client, laptop)
    refusals = [decide(client, laptop, a["id"]) for a in (single, many)]
    assert [r.status_code for r in refusals] == [403, 403]
    assert {r.json()["error"]["required"] for r in refusals} == {floor}  # the same floor, never lower
    assert not inserts(google)


def card_among(client: Any, auth: dict[str, str]) -> dict[str, Any]:
    run(client, batch(client).create_events, SPACE, DRAFTS)
    return next(a for a in pending(client, auth) if a["kind"] == calendar_batch.KIND)


# --- a changed draft voids the card -------------------------------------------------------------------------


def test_a_changed_draft_voids_the_card(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    # a draft changed under the card (its time): the yes no longer matches, nothing runs
    db.execute(
        "UPDATE approvals SET payload = jsonb_set(payload, '{drafts,1,body,summary}', '\"Museo chiuso\"') "
        "WHERE id = %s",
        (uuid.UUID(approval["id"]),),
    )
    refused = decide(client, auth, approval["id"])
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "approval_changed"
    assert not inserts(google)


def test_a_space_s_draft_changed_after_the_card_voids_it_never_a_partial_yes(
    client, db, google, auth
) -> None:  # type: ignore[no-untyped-def]
    first = card(client, auth)
    assert run(client, batch(client).draft_changed, SPACE) == 1  # the owner moved a slot in the space
    assert pending(client, auth) == []
    voided = client.get(f"/v1/approvals/{first['id']}", headers=auth).json()
    assert voided["status"] == "expired"
    assert voided["result"] == "Gli eventi sono cambiati dopo questa scheda: non ho fatto niente."
    late = decide(client, auth, first["id"])
    assert late.status_code == 409 and not inserts(google)
    # a new card for the drafts as they are now: the old one is never answered
    moved = [DRAFTS[0], dict(DRAFTS[1], start="domani alle 11"), DRAFTS[2]]
    second = card(client, auth, moved)
    assert second["id"] != first["id"]
    run(client, batch(client).create_events, SPACE, [DRAFTS[0], DRAFTS[2]])  # changed again: replaced
    (third,) = pending(client, auth)
    assert third["id"] != second["id"] and len(third["details"]) == 2


# --- each event its own outcome -----------------------------------------------------------------------------


def test_a_partial_failure_is_reported_per_event_and_said(client, db, google, auth, reported) -> None:  # type: ignore[no-untyped-def]
    google.refuse = {"Museo"}
    approval = card(client, auth)
    done = decide(client, auth, approval["id"]).json()
    assert done["status"] == "done"
    assert done["result"] == "Aggiunti 2 eventi su 3 al calendario. Non aggiunto: «Museo»."
    assert [(i, s) for i, s, _ in reported] == [("it-1", "created"), ("it-2", "failed"), ("it-3", "created")]
    assert reported[1][2] is None
    assert [b["summary"] for b in inserts(google)] == ["Colazione al bar", "Museo", "Concerto"]
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert [(e["item_id"], e["status"]) for e in shown["events"]] == [
        ("it-1", "created"),
        ("it-2", "failed"),
        ("it-3", "created"),
    ]


def test_every_event_failing_fails_the_card_with_retry(client, db, google, auth, reported) -> None:  # type: ignore[no-untyped-def]
    google.refuse = {"Colazione al bar", "Museo", "Concerto"}
    approval = card(client, auth)
    failed = decide(client, auth, approval["id"]).json()
    assert (failed["status"], failed["failure_code"], failed["retry_available"]) == (
        "failed",
        "not_done",
        True,
    )
    google.refuse = set()
    again = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth).json()
    assert again["status"] == "done" and len([e for _, s, e in reported if s == "created"]) == 3


@pytest.mark.parametrize(
    ("refuse", "down"),
    [({"Colazione al bar", "Museo", "Concerto"}, set()), ({"Museo"}, {"Colazione al bar", "Concerto"}),
     (set(), {"Colazione al bar", "Museo", "Concerto"})],
    ids=["all-refused", "one-5xx-left", "all-5xx"],
)  # fmt: skip
def test_google_refused_them_only_when_every_failure_was_a_clear_refusal(  # type: ignore[no-untyped-def]
    client, db, google, auth, refuse, down
) -> None:
    google.refuse, google.down = refuse, down
    approval = card(client, auth)
    failed = decide(client, auth, approval["id"]).json()
    assert failed["status"] == "failed" and not [b for b in google.events.values() if b.get("summary")]
    if not down:
        assert failed["result"] == "Nessun evento aggiunto: Google li ha rifiutati."
    else:  # a 5xx with nothing read back is no refusal: not added, and he checks the calendar
        assert "rifiutat" not in failed["result"], failed["result"]
        assert failed["result"] == calendar_batch._WORDS["it-IT"]["none_unclear"], failed["result"]


def test_an_insert_whose_answer_was_lost_is_found_and_counted_created(
    client, db, google, auth, reported
) -> None:  # type: ignore[no-untyped-def]
    google.insert_answer_lost = True  # Google made it, the answer is a 503
    approval = card(client, auth)
    done = decide(client, auth, approval["id"]).json()
    assert done["status"] == "done" and [s for _, s, _ in reported] == ["created"] * 3


# --- undo, per event ----------------------------------------------------------------------------------------


def test_undo_is_per_event(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert shown["undo_until"] is None  # the card itself is undone event by event
    museum = shown["events"][1]
    assert museum["status"] == "created" and museum["approval_id"]
    own = client.get(f"/v1/approvals/{museum['approval_id']}", headers=auth).json()
    assert own["kind"] == "calendar_create" and own["status"] == "done" and own["undo_until"]
    undone = client.post(f"/v1/approvals/{museum['approval_id']}/undo", headers=auth)
    assert undone.status_code == 200, undone.text
    assert google.events[museum["event_id"]]["status"] == "cancelled"
    others = [e["event_id"] for e in shown["events"] if e["item_id"] != "it-2"]
    assert [google.events[e]["status"] for e in others] == ["confirmed", "confirmed"]
    again = client.post(f"/v1/approvals/{museum['approval_id']}/undo", headers=auth)
    assert again.status_code == 409


# --- the card's shape ---------------------------------------------------------------------------------------


def test_the_card_fixture_matches_the_api_model() -> None:
    """`protocol/fixtures/rest/create_events_card.json`: GET /v1/approvals/{id} of a card that ran, one event
    created and one failed; its `events` follow the signed `payload.drafts`, in order."""
    from pisa.api import schemas
    from pisa.domain import approval_sign
    from tests.conftest import PROTOCOL_DIR

    text = (PROTOCOL_DIR / "fixtures" / "rest" / "create_events_card.json").read_text()
    card = schemas.ApprovalDetail.model_validate_json(text)
    assert card.kind == calendar_batch.KIND and card.events is not None
    drafts = card.payload["drafts"]
    assert [e.item_id for e in card.events] == [d["item_id"] for d in drafts]
    assert [e.status for e in card.events] == ["created", "failed"]
    assert card.events[0].approval_id == drafts[0]["approval_id"] and card.events[1].event_id is None
    assert len(approval_sign.digest(card.kind, card.payload, card.recipients)) == 64


# --- an unclear create, settled, and read back by its own id ------------------------------------------------


def own_row(db: psycopg.Connection, approval_id: str) -> tuple[Any, ...]:
    row = db.execute(
        "SELECT kind, status, failure_code, undo IS NOT NULL, undo_until IS NOT NULL FROM approvals "
        "WHERE id = %s",
        (uuid.UUID(approval_id),),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_an_unclear_create_is_unclear_never_failed_and_a_later_card_reads_it_back_first(
    client, db, google, auth, reported
) -> None:  # type: ignore[no-untyped-def]
    google.lost = google.unreadable = {"Museo"}  # Google made it, answered 503, and can't be read
    approval = card(client, auth)
    done = decide(client, auth, approval["id"]).json()
    assert done["status"] == "done"
    assert done["result"] == (
        "Aggiunti 2 eventi su 3 al calendario. Non sono sicuro che «Museo» sia stato aggiunto al calendario. "
        "Controlla prima di riprovare, così non lo aggiungo due volte."
    )
    assert [(i, s) for i, s, _ in reported] == [("it-1", "created"), ("it-3", "created")]  # it-2 unchanged
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    museum = shown["events"][1]
    assert (museum["status"], museum["event_id"]) == ("unclear", None)
    own = museum["approval_id"]
    assert own == shown["payload"]["drafts"][1]["approval_id"]  # it keeps its pisa id
    assert own_row(db, own) == ("calendar_create", "failed", "outcome_unknown", False, False)
    # a later card for the same item reads the event back by that id first: Google has it, never made again
    google.lost = google.unreadable = set()
    later = card(client, auth, [DRAFTS[1]])
    (draft,) = client.get(f"/v1/approvals/{later['id']}", headers=auth).json()["payload"]["drafts"]
    assert draft["approval_id"] == own and draft["body"]["id"] == uuid.UUID(own).hex
    posted = len(inserts(google))
    assert decide(client, auth, later["id"]).json()["status"] == "done"
    assert inserts(google)[posted:] == []
    assert reported[-1] == ("it-2", "created", uuid.UUID(own).hex)
    assert own_row(db, own) == ("calendar_create", "done", None, True, True)  # with its own Undo
    shown = client.get(f"/v1/approvals/{later['id']}", headers=auth).json()
    assert [e["status"] for e in shown["events"]] == ["created"]


def test_a_card_whose_every_event_is_unclear_ends_unknown_and_is_settled(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    google.lost = google.unreadable = {"Colazione al bar", "Museo", "Concerto"}
    approval = card(client, auth)
    failed = decide(client, auth, approval["id"]).json()
    assert (failed["status"], failed["failure_code"]) == ("failed", "outcome_unknown")
    google.unreadable = set()
    settled = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth).json()
    assert settled["status"] == "done" and settled["result"] == "Aggiunti 3 eventi al calendario."
    assert len(inserts(google)) == 3  # read back, never made again


def test_a_db_failure_after_two_creates_is_settled_and_each_event_keeps_its_undo(
    client, db, google, auth, reported, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    approvals = client.app.state.runtime.approvals
    real = approvals.done_part
    calls: list[int] = []

    async def failing(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 3:  # the third event made in Google, its record lost
            raise psycopg.OperationalError("the database went away")
        await real(*args, **kwargs)

    monkeypatch.setattr(approvals, "done_part", failing)
    approval = card(client, auth)
    failed = decide(client, auth, approval["id"]).json()
    assert (failed["status"], failed["failure_code"]) == ("failed", "outcome_unknown")
    monkeypatch.setattr(approvals, "done_part", real)
    settled = client.post(f"/v1/approvals/{approval['id']}/retry", headers=auth).json()
    assert settled["status"] == "done" and settled["result"] == "Aggiunti 3 eventi al calendario."
    assert len(inserts(google)) == 3  # nothing made twice
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert [e["status"] for e in shown["events"]] == ["created"] * 3
    for event in shown["events"]:
        assert own_row(db, event["approval_id"])[1:] == ("done", None, True, True)
    concert = shown["events"][2]["approval_id"]
    assert client.post(f"/v1/approvals/{concert}/undo", headers=auth).status_code == 200


def test_done_part_again_for_the_same_event_is_a_no_op(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    own = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()["events"][0]["approval_id"]
    payload = db.execute("SELECT payload FROM approvals WHERE id = %s", (uuid.UUID(own),)).fetchone()[0]
    approvals = client.app.state.runtime.approvals
    run(client, lambda: approvals.done_part(
        uuid.UUID(approval["id"]), uuid.UUID(own), "calendar_create", "Aggiungo?", [], payload,
        result="Aggiunto.", undo={"op": "delete"}, field_provenance={},
    ))  # fmt: skip
    assert db.execute("SELECT result FROM approvals WHERE id = %s", (uuid.UUID(own),)).fetchone()[0] != (
        "Aggiunto."
    )


# --- the card's own undo, autonomy, an undone event ---------------------------------------------------------


def test_the_card_advertises_no_undo_of_its_own(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    from pisa.domain import approvals as approval_rules
    from pisa.domain.tool_table import ROWS

    (tool,) = [t for t in ROWS if t.name == "create_events"]
    assert tool.undo_minutes is None and approval_rules.UNDO_MINUTES[calendar_batch.KIND] is None
    approval = card(client, auth)
    row = db.execute("SELECT undo_minutes FROM approvals WHERE id = %s", (uuid.UUID(approval["id"]),))
    assert row.fetchone()[0] is None  # the interrupt's undoMinutes is read from it


def test_a_batch_is_one_outcome_in_the_autonomy_evidence(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    autonomy = client.app.state.runtime.autopilot.autonomy

    async def outcomes() -> Any:
        async with client.app.state.runtime.pool.connection() as conn:
            return await autonomy.outcomes(conn)

    assert len(run(client, outcomes)["calendar_create"]) == 1


def test_a_batch_counts_once_in_the_week_s_metrics(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    approval = card(client, auth)
    decide(client, auth, approval["id"])
    assert db.execute(
        "SELECT count(*) FROM approvals WHERE kind = 'calendar_create' AND status = 'done'"
    ).fetchone() == (3,)  # three events, each its own row
    autonomy = client.app.state.runtime.autopilot.autonomy
    start, end = datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)
    metrics = run(client, autonomy.metrics, start, end)
    assert [(u["type"], u["kept"], u["undone"]) for u in metrics["undo"]] == [("calendar_create", 1, 0)]
    assert metrics["rubber_stamp"]["asked"] == 1  # one yes, for the card


def test_an_undone_event_is_reported_undone(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    museum = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()["events"][1]
    assert client.post(f"/v1/approvals/{museum['approval_id']}/undo", headers=auth).status_code == 200
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert [e["status"] for e in shown["events"]] == ["created", "undone", "created"]
    assert shown["events"][1]["approval_id"] == museum["approval_id"]


# --- the space and its items --------------------------------------------------------------------------------


def test_the_space_must_exist_and_each_item_be_in_its_schedule(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    for space, drafts in (
        (str(uuid.uuid4()), DRAFTS),  # no such space
        ("not-a-space", DRAFTS),
        (SPACE, [*DRAFTS[:2], dict(DRAFTS[2], item_id="it-99")]),  # an item not in its schedule
    ):
        with pytest.raises(PisaError) as err:
            run(client, batch(client).create_events, space, drafts)
        assert err.value.code == "validation_failed", err.value
    assert pending(client, auth) == [] and not google.writes


# --- 2.13 ---------------------------------------------------------------------------------------------------


def test_the_card_is_listed_only_to_a_client_of_2_13_or_later(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    card(client, auth)
    bare = {"Authorization": auth["Authorization"]}
    for headers in (bare, bare | {"X-Pisa-Contract": "2.12"}):
        for status in ("pending", "all"):
            listed = client.get(f"/v1/approvals?status={status}", headers=headers).json()["approvals"]
            assert listed == [], (headers, status)
    assert [a["kind"] for a in pending(client, bare | {"X-Pisa-Contract": "2.14"})] == [calendar_batch.KIND]


def test_the_card_is_read_only_by_a_client_of_2_13_or_later(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    bare = {"Authorization": auth["Authorization"]}
    for headers in (bare, bare | {"X-Pisa-Contract": "2.12"}):
        read = client.get(f"/v1/approvals/{approval['id']}", headers=headers)
        assert (read.status_code, read.json()["error"]["code"]) == (404, "not_found"), headers
    read = client.get(f"/v1/approvals/{approval['id']}", headers=auth)
    assert read.status_code == 200 and read.json()["kind"] == calendar_batch.KIND


def test_the_card_is_pushed_only_to_a_device_of_2_13_or_later(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    import json

    import httpx
    from pydantic import SecretStr

    from pisa.db.pool import open_pool
    from pisa.infra.keys import KeyStore
    from pisa.services.approvals import ApprovalsService
    from pisa.services.push import PushService, set_apns_key
    from tests.conftest import dsn
    from tests.owner import owner_at
    from tests.test_push import KEY_ID, TEAM_ID, TOPIC, Apple, Live, p8, with_token

    class Contracts(Live):
        """No socket open; the contract each device last negotiated (none: never seen)."""

        def __init__(self, contracts: dict[str, str]) -> None:
            super().__init__(set())
            self.contracts = contracts

        def contract_of(self, device_id: object) -> str | None:
            return self.contracts.get(str(device_id))

    old, new, unseen = pair(db, "iPad")[0], pair(db, "iPhone")[0], pair(db, "Mac")[0]
    for n, device in enumerate((old, new, unseen)):
        with_token(db, device, f"{n + 1:x}{n + 1:x}" * 32)
    apple = Apple()

    async def go() -> None:
        pool = await open_pool(dsn(db), max_size=4)
        await pool.wait()
        keys = KeyStore(SecretStr(secrets_key))
        try:
            async with pool.connection() as conn:
                await set_apns_key(conn, keys, KEY_ID, p8()[0])
            async with httpx.AsyncClient(transport=httpx.MockTransport(apple)) as http:
                push = PushService(pool, keys, http, team_id=TEAM_ID, topic=TOPIC)
                live = Contracts({old: "2.12", new: "2.13"})
                approvals = ApprovalsService(pool, push, owner=owner_at(), live=lambda: live)
                await approvals.create(calendar_batch.KIND, "Metto 3 eventi?", ["Colazione"], {})
                await approvals.create("calendar_cancel", "Cancello «Pranzo»?", ["Avvisati: nessuno"], {})
        finally:
            await pool.close()

    asyncio.run(go())
    pushed = [(r.url.path.rsplit("/", 1)[-1], json.loads(r.content)["approval_kind"]) for r in apple.requests]
    assert [t for t, k in pushed if k == calendar_batch.KIND] == ["22" * 32]  # the 2.13 device's only
    assert len([k for _, k in pushed if k == "calendar_cancel"]) == 3  # an older card: every device's


def test_the_card_s_interrupt_goes_only_to_a_socket_of_2_13_or_later(client, db, google) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import pair_v2
    from tests.test_approvals_v2 import PAYLOAD, create, ended
    from tests.test_live_v2_socket import connect as live
    from tests.test_live_v2_socket import hello, opened

    device_id, token = pair_v2(db)
    for contract, sent in (("2.12", False), ("2.13", True)):
        with live(client, token) as ws:
            app = opened(ws, hello(device_id, contract={"versions": [contract]}))
            run(client, batch(client).create_events, SPACE, DRAFTS)  # every device's: none named
            (approval,) = [
                a for a in pending(client, {"Authorization": f"Bearer {token}"} | APP)
                if a["kind"] == calendar_batch.KIND
            ]  # fmt: skip
            # a single event's card after it, on the same socket (its own each time: never a repeat)
            plain = create(client, device_id, payload=dict(PAYLOAD, title=f"Pranzo {contract}"))
            frames = ended(app, f"pisa-approval:{plain}")
            threads = {f.get("threadId") for f in frames}
            assert (f"pisa-approval:{approval['id']}" in threads) is sent, contract


def test_the_space_extension_is_granted_only_from_2_13() -> None:
    from pisa.api.live import HelloFrame, negotiate
    from tests.test_live_v2_socket import hello

    for contract, granted in (("2.12", False), ("2.13", True)):
        frame = hello(str(uuid.uuid4()), contract={"versions": [contract]}, extensions={"pisa.space": 1})
        negotiated = negotiate(HelloFrame.model_validate(frame))
        assert not isinstance(negotiated, str)
        assert ("pisa.space" in (negotiated.extensions or {})) is granted, contract


def test_create_events_is_offered_only_to_a_turn_whose_own_device_speaks_2_13(  # type: ignore[no-untyped-def]
    client, db, google, fake_models, secrets_key
) -> None:
    from tests.conftest import pair_v2, set_key
    from tests.live_app import live
    from tests.test_live_v2_socket import connect, hello, opened

    offered: list[set[str]] = []
    listed: list[str] = []  # the catalog of the tools found by the search (in the instructions)

    async def model(messages, info):  # type: ignore[no-untyped-def]
        offered.append({t.name for t in info.function_tools})
        listed.append(info.instructions or "")
        yield "Ok."

    fake_models.default = model
    set_key(db, secrets_key)
    phone_id, phone_token = pair_v2(db)
    ipad_id, ipad_token = pair_v2(db, "iPad")
    for asking, latest in (("2.12", "2.13"), ("2.13", "2.12")):
        with live(client, ipad_token, ipad_id, contract=asking) as app:  # the iPad, on `asking`
            with connect(client, phone_token) as ws:  # his phone connects after it, on `latest`
                opened(ws, hello(phone_id, contract={"versions": [latest]}))
                app.turn("metti il weekend in calendario")  # the iPad asks
        # it acts on a space: loaded once open_space or read_space returned one, else in the catalog
        assert offered and "create_events" not in offered[-1], asking
        assert ("\ncreate_events: " in listed[-1]) is (asking == "2.13"), asking


# --- the card shows everything he approves (E1) -------------------------------------------------------------

EIGHT = [
    {"item_id": f"it-{n}", "title": f"Tappa {n}", "start": f"domani alle {7 + n}", "duration_min": 30}
    for n in range(1, 9)
]
FROM_MAIL = [("address", "dalla mail di Marco Rossi")]


def in_turn(
    client: Any, fn: Any, *args: Any, device: uuid.UUID | None = None, carried: list[Any] | None = None
) -> Any:
    """`fn` in one turn of `device`, the act carrying the outside values `carried` (what, where from)."""
    from pisa.brain.untrusted import reset_carried, set_carried
    from pisa.domain import decisions
    from pisa.services.conversation import TurnState, current_turn

    async def turn() -> Any:
        with decisions.collecting():
            current_turn.set(TurnState(uuid.uuid4(), "sì", device=device))
            token = set_carried(list(carried or []))
            try:
                return await fn(*args)
            finally:
                reset_carried(token)

    return client.portal.call(turn)


def test_the_card_keeps_its_source_lines_past_the_events(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    said = in_turn(client, batch(client).create_events, SPACE, EIGHT, carried=FROM_MAIL)
    assert "NOT done" in said, said
    (approval,) = pending(client, auth)
    details = approval["details"]
    assert len(details) == 8
    assert details[-1] == "L'indirizzo viene dalla mail di Marco Rossi"  # never dropped
    assert details[-2] == "e altri 2"  # the events it has no room for, counted
    assert [d.split("»")[0] for d in details[:6]] == [f"«Tappa {n}" for n in range(1, 7)]


def test_each_line_shows_its_place_and_a_calendar_other_than_the_main_one(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    db.execute(
        "INSERT INTO calendars (id, name, access_role) VALUES ('famiglia@group.example.com', 'Famiglia', "
        "'owner') ON CONFLICT (id) DO NOTHING"
    )
    drafts = [
        DRAFTS[0],
        DRAFTS[1],  # at Via Esempio 1
        dict(DRAFTS[2], calendar="Famiglia"),
        dict(DRAFTS[0], item_id="it-4", start="domani alle 16", calendar="Personale"),  # his main one, named
    ]
    details = card(client, auth, drafts)["details"]
    assert len(details) == 4
    assert ";" not in details[0] and ";" not in details[3]
    assert details[1].startswith("Dove: Via Esempio 1; «Museo»: ")
    assert details[2].startswith("Calendario: Famiglia; «Concerto»: ")


def test_a_long_line_keeps_its_place_and_calendar_and_cuts_its_title(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    db.execute(
        "INSERT INTO calendars (id, name, access_role) VALUES ('famiglia@group.example.com', 'Famiglia', "
        "'owner') ON CONFLICT (id) DO NOTHING"
    )
    title = " ".join(["Visita guidata"] * 12)  # 179 characters
    place = "Piazza Esempio 1, " + " ".join(["Scala B"] * 8)
    long = dict(DRAFTS[1], title=title, place=place, calendar="Famiglia")
    (line,) = card(client, auth, [long])["details"]
    assert len(line) <= 200, len(line)
    assert line.startswith(f"Dove: {place}; Calendario: Famiglia; «Visita guidata"), line
    assert "…»: " in line and line.endswith("10:30\u201312:30"), line


@pytest.mark.parametrize(
    ("drafts", "carried"), [(EIGHT, None), (DRAFTS, FROM_MAIL)], ids=["eight", "outside"]
)
def test_a_voice_yes_is_refused_past_seven_events_or_after_outside_text(  # type: ignore[no-untyped-def]
    client, db, google, auth, drafts, carried
) -> None:
    set_policy(db, "device")
    device = uuid.UUID(pair(db)[0])
    in_turn(client, batch(client).create_events, SPACE, drafts, device=device, carried=carried)
    (approval,) = pending(client, auth)
    actions = client.app.state.runtime.actions
    said = client.portal.call(actions.answer, device, "sì", "it-IT", [approval["id"]])
    assert said == calendar_batch.CARD_ONLY["it-IT"]
    assert [a["id"] for a in pending(client, auth)] == [approval["id"]] and not inserts(google)
    # seven events, no outside text: the same yes runs them
    in_turn(client, batch(client).create_events, SPACE, EIGHT[:7], device=device)
    (seven,) = pending(client, auth)
    done = client.portal.call(actions.answer, device, "sì", "it-IT", [seven["id"]])
    assert done == "Aggiunti 7 eventi al calendario.", done
    assert len(inserts(google)) == 7


def test_events_past_the_card_s_lines_are_approved_only_on_the_card(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    # the list's tap and the detail's approve reach the server alike (the same resume, no field tells them
    # apart): a card whose events don't all fit as lines is card-only, its detail view showing every event
    assert calendar_batch.SPOKEN_MAX < calendar_batch.DETAIL_LINES
    set_policy(db, "device")
    device = uuid.UUID(pair(db)[0])
    nine = [*EIGHT, dict(EIGHT[0], item_id="it-9", title="Tappa 9", start="domani alle 17")]
    in_turn(client, batch(client).create_events, SPACE, nine, device=device)
    (approval,) = pending(client, auth)
    assert len(approval["details"]) == calendar_batch.DETAIL_LINES and approval["details"][-1] == "e altri 2"
    actions = client.app.state.runtime.actions
    said = client.portal.call(actions.answer, device, "sì", "it-IT", [approval["id"]])
    assert said == calendar_batch.CARD_ONLY["it-IT"]
    refused = decide(client, auth | {"X-Pisa-Origin": "notification"}, approval["id"])
    assert refused.status_code == 401 and not inserts(google)
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert [e["item_id"] for e in shown["events"]] == [f"it-{n}" for n in range(1, 10)]


def test_a_card_full_of_source_lines_keeps_them_and_is_card_only(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    set_policy(db, "device")
    device = uuid.UUID(pair(db)[0])
    sources = [("address", f"dalla mail di Persona {n}") for n in range(1, 7)]  # room for 2 event lines
    in_turn(client, batch(client).create_events, SPACE, DRAFTS, device=device, carried=sources)
    (approval,) = pending(client, auth)
    details = approval["details"]
    assert details[2:] == [f"L'indirizzo viene dalla mail di Persona {n}" for n in range(1, 7)]
    assert details[1] == "e altri 2"  # fewer than 3 event lines: only the card's detail approves
    actions = client.app.state.runtime.actions
    said = client.portal.call(actions.answer, device, "sì", "it-IT", [approval["id"]])
    assert said == calendar_batch.CARD_ONLY["it-IT"] and not inserts(google)
    shown = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()
    assert [e["item_id"] for e in shown["events"]] == ["it-1", "it-2", "it-3"]


def test_a_notification_yes_is_refused_past_seven_events_the_card_decides(client, db, google) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import pair_v2
    from tests.test_live_v2_socket import connect as live
    from tests.test_live_v2_socket import hello, opened

    set_policy(db, "device")
    device_id, token = pair_v2(db)
    with live(client, token) as ws:  # its app speaks 2.13 (kept past its socket)
        opened(ws, hello(device_id, contract={"versions": ["2.13"]}))
    auth = {"Authorization": f"Bearer {token}"} | APP
    approval = card(client, auth, EIGHT)
    refused = decide(client, auth | {"X-Pisa-Origin": "notification"}, approval["id"])
    assert refused.status_code == 401, refused.text
    assert refused.json()["error"]["message"] == calendar_batch.CARD_ONLY["it-IT"]
    assert not inserts(google)
    tapped = decide(client, auth, approval["id"])  # the card itself, opened
    assert tapped.json()["status"] == "done" and len(inserts(google)) == 8


def test_a_tap_or_notification_yes_from_a_device_not_seen_since_the_start_is_refused(  # type: ignore[no-untyped-def]
    client, db, google, auth
) -> None:
    from pisa.services.approvals import OPEN_THE_APP

    set_policy(db, "device")
    device = uuid.UUID(
        pair(db)[0]
    )  # its app hasn't connected since the process started: its contract unknown
    approval = card(client, auth)
    approvals = client.app.state.runtime.approvals
    with pytest.raises(PisaError) as err:  # a tap on the card in a talk
        client.portal.call(
            lambda: approvals.decide(approval["id"], "approve", "tap", talk=True, device=device)
        )
    assert (err.value.code, err.value.message) == ("biometric_required", OPEN_THE_APP["it-IT"])
    refused = decide(client, auth | {"X-Pisa-Origin": "notification"}, approval["id"])
    assert refused.status_code == 401 and refused.json()["error"]["message"] == OPEN_THE_APP["it-IT"]
    assert not inserts(google) and pending(client, auth)[0]["id"] == approval["id"]
    opened = decide(client, auth, approval["id"])  # the app open: its own call says 2.13
    assert opened.json()["status"] == "done" and len(inserts(google)) == 3


def test_a_yes_from_a_device_whose_app_speaks_2_12_is_refused(client, db, google) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import pair_v2
    from tests.test_live_v2_socket import connect as live
    from tests.test_live_v2_socket import hello, opened

    device_id, token = pair_v2(db)
    with live(client, token) as ws:
        opened(ws, hello(device_id, contract={"versions": ["2.12"]}))
    old = {"Authorization": f"Bearer {token}"} | APP  # its REST call says 2.13; its app negotiated 2.12
    approval = card(client, old)
    refused = decide(client, old, approval["id"])
    assert (refused.status_code, refused.json()["error"]["code"]) == (404, "not_found")
    assert not inserts(google) and pending(client, old)[0]["id"] == approval["id"]


def test_an_unclear_event_keeps_its_id_only_for_the_same_draft(client, db, google, auth, reported) -> None:  # type: ignore[no-untyped-def]
    google.lost = google.unreadable = {"Museo"}
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    own = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()["events"][1]["approval_id"]
    google.lost = set()
    moved = dict(DRAFTS[1], start="domani alle 15", end="16:30")  # the same item, another time
    later = card(client, auth, [moved])
    (draft,) = client.get(f"/v1/approvals/{later['id']}", headers=auth).json()["payload"]["drafts"]
    assert draft["approval_id"] != own and draft["body"]["id"] != uuid.UUID(own).hex
    assert decide(client, auth, later["id"]).json()["status"] == "done"
    assert own_row(db, own) == ("calendar_create", "failed", "outcome_unknown", False, False)  # still unclear
    assert own_row(db, draft["approval_id"])[:2] == ("calendar_create", "done")


def test_a_batch_s_own_events_are_never_read_by_a_2_12_client(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    own = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()["events"][0]["approval_id"]
    bare = {"Authorization": auth["Authorization"]}
    for headers in (bare, bare | {"X-Pisa-Contract": "2.12"}):
        read = client.get(f"/v1/approvals/{own}", headers=headers)
        assert (read.status_code, read.json()["error"]["code"]) == (404, "not_found"), headers
    assert client.get(f"/v1/approvals/{own}", headers=auth).status_code == 200


def test_the_records_family_erases_the_card_and_its_events(client, db, google, auth, app_settings) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    from pisa.services import erase

    approval = card(client, auth)
    decide(client, auth, approval["id"])

    def left() -> int:
        row = db.execute(
            "SELECT count(*) FROM approvals WHERE kind = %s OR payload->>'batch' = %s",
            (calendar_batch.KIND, approval["id"]),
        ).fetchone()
        return int(row[0]) if row else 0

    assert left() == 4
    now = datetime.now(UTC)
    tomorrow = now.astimezone(ZoneInfo(app_settings.timezone)).date() + timedelta(days=1)

    async def go() -> None:
        async with await psycopg.AsyncConnection.connect(app_settings.database_url, autocommit=True) as conn:
            await erase.delete(conn, "records", tomorrow, app_settings.timezone, now)

    asyncio.run(go())
    assert left() == 0


def test_a_yes_the_model_names_to_more_than_seven_events_leaves_the_card_waiting(  # type: ignore[no-untyped-def]
    client, db, google, auth
) -> None:
    from pisa.brain.untrusted import watch_turn
    from pisa.services.conversation import TurnState, current_turn

    set_policy(db, "device")
    device = uuid.UUID(pair(db)[0])
    in_turn(client, batch(client).create_events, SPACE, EIGHT, device=device)
    (approval,) = pending(client, auth)
    actions = client.app.state.runtime.actions

    async def answer() -> str:
        state = TurnState(uuid.uuid4(), "sì")
        state.asked_before, state.asked_order = frozenset([approval["id"]]), (approval["id"],)
        state.device = device
        current_turn.set(state)
        watch_turn()
        return await actions.answer_proposal(approval["id"], True, "sì")

    said = client.portal.call(answer)
    assert "NOT done" in said, said
    assert [a["id"] for a in pending(client, auth)] == [approval["id"]] and not inserts(google)


def test_a_batch_s_own_events_are_never_listed_to_a_2_12_client(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    approval = card(client, auth)
    decide(client, auth, approval["id"])
    events = client.get(f"/v1/approvals/{approval['id']}", headers=auth).json()["events"]
    own = {e["approval_id"] for e in events}
    bare = {"Authorization": auth["Authorization"]}
    for headers in (bare, bare | {"X-Pisa-Contract": "2.12"}):
        listed = {
            a["id"] for a in client.get("/v1/approvals?status=all", headers=headers).json()["approvals"]
        }
        assert not listed & (own | {approval["id"]}), headers
    listed = {a["id"] for a in client.get("/v1/approvals?status=all", headers=auth).json()["approvals"]}
    assert own | {approval["id"]} <= listed


def test_a_rest_yes_from_a_client_below_2_13_is_refused(client, db, google, auth) -> None:  # type: ignore[no-untyped-def]
    from tests.phone_signing import resume, shown_digest

    approval = card(client, auth)
    digest = shown_digest(client, auth, approval["id"])  # what a 2.13 app showed
    bare = {"Authorization": auth["Authorization"]}
    for headers in (bare, bare | {"X-Pisa-Contract": "2.12"}):
        refused = resume(
            client, headers, approval["id"], {"decision": "approve", "auth": "tap", "digest": digest}
        )
        assert (refused.status_code, refused.json()["error"]["code"]) == (404, "not_found"), headers
    assert not inserts(google) and pending(client, auth)[0]["id"] == approval["id"]
    assert decide(client, auth, approval["id"]).json()["status"] == "done"
