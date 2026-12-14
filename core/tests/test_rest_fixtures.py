"""The REST fixtures (`protocol/fixtures/rest`) match the API models they document."""

import json

from tests.conftest import PROTOCOL_DIR


def test_the_rest_fixtures_match_the_api_models() -> None:
    """The detail sheet's fixture is what GET /v1/places/{id}/details answers (its REST model)."""
    from pisa.api import schemas

    body = json.loads((PROTOCOL_DIR / "fixtures" / "rest" / "place_details.json").read_text())
    parsed = schemas.PlaceDetails.model_validate(body)
    assert parsed.review_summary is not None and parsed.review_summary.source == "google"
    assert len(parsed.reviews) <= 5 and all(len(r.text) <= 300 for r in parsed.reviews)
    assert parsed.menu is not None and len(parsed.menu.highlights) <= 6
    # The profile with scopes, support, evidence and state; the weekly check.
    profile = schemas.Profile.model_validate_json(
        (PROTOCOL_DIR / "fixtures" / "rest" / "profile.json").read_text()
    )
    assert all(set(c.scope) == {"day", "company", "where", "time"} for c in profile.claims)
    # The user's home, and the recogniser's hints.
    assert profile.home.source == "owner" and profile.home.confirmed and profile.home.place is not None
    hints = schemas.SpeechHints.model_validate_json(
        (PROTOCOL_DIR / "fixtures" / "rest" / "speech_hints.json").read_text()
    )
    assert 0 < len(hints.hints) <= 100
    assert {c.state for c in profile.claims} <= {"candidate", "active", "asking", "retired"}
    weekly = schemas.Weekly.model_validate_json(
        (PROTOCOL_DIR / "fixtures" / "rest" / "profile_weekly.json").read_text()
    )
    assert len(weekly.items) <= 3 and {i.kind for i in weekly.items} <= {
        "confirm",
        "changed",
        "new",
        "expiring",
        "buffer",
    }


def test_the_core12_rest_fixtures_match_the_api_models() -> None:
    """Planning with intent (events with kinds, a plan with a window event moved, insert's options) and email
    precision (the quiet list, a dismiss with never)."""
    from pisa.api import schemas

    def load(name: str) -> str:
        return (PROTOCOL_DIR / "fixtures" / "rest" / name).read_text()

    events = schemas.EventsResponse.model_validate_json(load("events.json"))
    assert {e.kind for e in events.events} == {"window", "fixed"}
    assert all((e.min_stay_min is not None) == (e.kind == "window") for e in events.events)
    plan = schemas.Plan.model_validate_json(load("plan_window.json"))
    window = next(i for i in plan.items if i.kind == "event")
    assert window.event_kind == "window" and window.arrive_at is not None and window.min_stay_min
    options = schemas.PlanOptions.model_validate_json(load("plan_insert_options.json"))
    assert 1 <= len(options.options) <= 3
    inbox = schemas.InboxResponse.model_validate_json(load("inbox.json"))
    assert len(inbox.emails) <= 50
    dismissed = schemas.TaskDismissed.model_validate_json(load("task_dismissed.json"))
    assert dismissed.task.status == "dismissed" and dismissed.rule


def test_the_core13_rest_fixtures_match_the_api_models() -> None:
    """Low is quiet (the Low list: low tasks with why, and the emails that became no task) and done by being
    there (an attended event)."""
    from pisa.api import schemas

    def load(name: str) -> str:
        return (PROTOCOL_DIR / "fixtures" / "rest" / name).read_text()

    low = schemas.TasksResponse.model_validate_json(load("tasks_low.json"))
    assert low.tasks and all(t.priority == 3 for t in low.tasks) and low.emails
    assert all((t.priority_reason is None) == (t.priority_source == "owner") for t in low.tasks)
    events = schemas.EventsResponse.model_validate_json(load("events.json"))
    assert [e.attended_at is not None for e in events.events] == [True, False]


def test_the_perception_fixtures_match_the_api_models() -> None:
    """Contract 2.9: the state, pisa's questions, the quiet lines and an answer."""
    from pisa.api import schemas

    def load(name: str) -> str:
        return (PROTOCOL_DIR / "fixtures" / "rest" / name).read_text()

    state = schemas.PerceptionState.model_validate_json(load("perception_state.json"))
    assert state.enabled and state.paused is not None and state.paused.code == "budget_exceeded"
    listed = schemas.QuestionList.model_validate_json(load("questions.json"))
    assert [q.kind for q in listed.questions] == ["confirm_step", "contradiction"]
    choices = listed.questions[1].choices
    assert choices is not None and [c.code for c in choices] == ["a", "b"]
    assert all(s.ref is None or s.ref.startswith("email:") for q in listed.questions for s in q.sources)
    late = schemas.MaybeLate.model_validate_json(load("maybe_late.json"))
    assert len(late.items) <= 3 and late.items[0].event == "shipped"
    answered = schemas.QuestionAnswered.model_validate_json(load("question_answered.json"))
    assert answered.state == "answered" and answered.question == listed.questions[0].id


def test_the_contract_2_10_rest_fixtures_match_the_api_models() -> None:
    """Contract 2.10, for the app's mocks: questions with an `applied` card, the phone keys, the signed undo
    (its challenge request, the challenge and the body, the signature verifying over the canonical) and
    the perception export."""
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from pisa.api import autopilot_schemas as ap
    from pisa.api import schemas
    from pisa.domain.approval_sign import canonical_undo, undo_interrupt_id_for
    from pisa.services.approval_runs import ApprovalUndoIn

    def load(name: str) -> str:
        return (PROTOCOL_DIR / "fixtures" / "rest" / name).read_text()

    listed = schemas.QuestionList.model_validate_json(load("questions_2_10.json"))
    applied, ordinary = listed.questions
    assert applied.kind == "applied" and [r.code for r in applied.replies] == ["undo"]
    assert ordinary.kind == "confirm_step" and "undo" not in [r.code for r in ordinary.replies]
    assert listed.budget.released_today == 1  # the applied card is outside the budget

    keys = ap.PhoneKeyList.model_validate_json(load("phone_keys.json"))
    assert len(keys.keys) == 2

    export = schemas.PerceptionExport.model_validate_json(load("perception_export.json"))
    (matter,) = export.matters
    (entity,) = export.entities
    assert len(matter.events) == 1 and len(matter.events[0].sources) == 1 and len(matter.parties) == 1
    assert matter.parties[0].entity_id == entity.id and len(entity.facets) == 1

    parts = json.loads(load("approval_undo_in.json"))
    request = ap.ChallengeIn.model_validate(parts["challenge_request"])
    challenge = ap.Challenge.model_validate(parts["challenge"])
    body = ApprovalUndoIn.model_validate(parts["undo_body"])
    assert request.action == "undo" and request.approval_id is not None
    assert request.interrupt_id == undo_interrupt_id_for(request.approval_id)
    assert challenge.action == "undo" and body.nonce == challenge.nonce
    # The canonical is the pisa-undo/1 vector of test_approval_sign.py, and the signature verifies over it.
    assert challenge.canonical == canonical_undo(
        server="srv-a41d77c0e5f3a41d77c0e5",
        device="11111111-2222-4333-8444-555555555555",
        interrupt_id=request.interrupt_id or "",
        digest_hex=body.digest or "",
        policy=challenge.policy,
        floor=challenge.floor,
        nonce=challenge.nonce,
        expires_at="2026-12-05T10:05:00Z",
    )
    public = serialization.load_der_public_key(base64.b64decode(parts["signing_public_key_der_b64"]))
    assert isinstance(public, ec.EllipticCurvePublicKey)
    public.verify(base64.b64decode(body.signature), challenge.canonical.encode(), ec.ECDSA(hashes.SHA256()))


def test_the_history_fixtures_match_the_api_models_and_a_place_ref_is_a_pisa_place_id() -> None:
    """The conversation history's fixtures (`protocol/fixtures/history`) are what its routes answer; a place
    shown by reference names a pisa place (`place:<uuid>`, its `place_id` the uuid), as `show_place` sends
    it."""
    from pisa.api import schemas
    from pisa.services.places import PlacesService

    def load(name: str) -> str:
        return (PROTOCOL_DIR / "fixtures" / "history" / name).read_text()

    schemas.ConversationList.model_validate_json(load("conversations.list.json"))
    turns = schemas.ConversationTurns.model_validate_json(load("conversation.turns.json"))
    places = [o for t in turns.turns for o in t.shown if o.kind == "place"]
    assert places
    for shown in places:
        assert shown.ref is not None
        place_id = PlacesService.parse_id(shown.ref["place_id"])
        assert shown.object_id == f"place:{place_id}"


def test_no_rest_fixture_has_an_apple_place_field_or_provider() -> None:
    """Contract 2.12: no Apple field in the place schemas and no Apple provider: the fixtures show none (the
    Apple Maps link the app opens, `links.apple_maps`, stays)."""

    def apple(value: object) -> list[str]:
        if isinstance(value, dict):
            keys = [k for k in value if k.startswith("apple") and k != "apple_maps"]
            return keys + [a for v in value.values() for a in apple(v)]
        if isinstance(value, list):
            return [a for v in value for a in apple(v)]
        return ["apple"] if value == "apple" else []

    found = {
        path.name: apple(json.loads(path.read_text()))
        for path in sorted((PROTOCOL_DIR / "fixtures" / "rest").glob("*.json"))
    }
    assert {name: keys for name, keys in found.items() if keys} == {}
