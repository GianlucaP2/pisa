"""Contract 2.9, perception's routes (`pisa.api.perception`): state, the signed opt-in and off
(`perception_on`, class `egress`; `perception_off`, class `account`), "turn off and delete" (the one
erase), pisa's questions and the quiet "maybe late" lines (pure reads, empty while the release's gate is
closed), the signed answer and its undo (target `<id>:<reply>[:<choice>]`, so a signature for another reply
is refused) and 503 `try_again` when the loop's lock is not free. The routes sign, gate and shape; the
service behind them (`runtime.perception`, the loop's façade) is a fake here that records what it was
asked."""

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
import pytest

from pisa.domain import protocol_versions as versions
from pisa.domain.errors import PisaError
from pisa.perception.live import reply
from pisa.settings import get_perception_settings
from tests.conftest import pair_v2, pair_v2_key
from tests.phone_signing import device_headers
from tests.test_signing_policy import auth, code, own, set_policy, stored_key

QUESTION = str(uuid.UUID(int=77))
ANSWER_ID = str(uuid.UUID(int=5))


@dataclass
class State:
    """`pisa.perception.live.State`, as far as the routes read it."""

    enabled: bool = False
    started_at: datetime | None = None
    paused_code: str | None = None
    paused_since: datetime | None = None
    backfill: Any = None


CARD = {
    "id": QUESTION,
    "kind": "confirm_step",
    "text": "Purchase (since 9 Dec): is it really “Delivered”?",
    "note": None,
    "replies": [{"code": "yes", "label": "Yes"}, {"code": "no", "label": "No"}],
    "choices": None,
    "matter": {"kind": "purchase", "since": "2026-12-09"},
    "sources": [
        {
            "label": "A mail of 9 Dec from a verified sender",
            "kind": "verified_mail",
            "on": "2026-12-09",
            "ref": "email:g1",
        }
    ],
    "released_at": "2026-12-14T09:02:00Z",
    "expires_at": "2026-12-16T09:02:00Z",
}


class Fake:
    """The runtime's `perception`: what the routes asked, and what to raise."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.raises: Exception | None = None
        self.on = False

    async def close(self) -> None:  # the runtime closes its loop on shutdown
        return None

    def _do(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if self.raises is not None:
            raise self.raises

    def _state(self) -> State:
        return State(self.on, datetime(2026, 12, 14, 9, tzinfo=UTC) if self.on else None)

    async def state(self) -> State:
        self._do("state")
        return self._state()

    async def turn_on(self) -> State:
        self._do("turn_on")
        self.on = True
        return self._state()

    async def start_backfill(self, days: int) -> State:
        self._do("start_backfill", days)
        return self._state()

    async def stop_backfill(self) -> State:
        self._do("stop_backfill")
        return self._state()

    async def backfill_preview(self, days: int) -> dict[str, Any]:
        self._do("backfill_preview", days)
        return {
            "days": days,
            "mails": 4,
            "cap_eur": "0.04",
            "subject": "never shown",
            "from": "x@example.invalid",
        }

    async def turn_off(self) -> State:
        self._do("turn_off")
        self.on = False
        return self._state()

    async def questions(self, lang: str) -> dict[str, Any]:
        self._do("questions", lang)
        return {"questions": [CARD], "budget": {"per_day": 3, "released_today": 1}, "day": "2026-12-14"}

    async def maybe_late(self, lang: str) -> list[dict[str, Any]]:
        self._do("maybe_late", lang)
        return []

    async def answer(self, question: str, reply_: str, choice: str | None, answer_id: str, device: str,
                     op_id: str, lang: str) -> dict[str, Any]:  # fmt: skip
        self._do("answer", question, reply_, choice, answer_id, device, bool(op_id), lang)
        return {"question": question, "state": "answered", "undo_until": "2026-12-15T09:03:00Z"}

    async def undo(self, question: str, device: str, op_id: str, lang: str) -> dict[str, Any]:
        self._do("undo", question, device, bool(op_id), lang)
        return {"question": question, "state": "released"}


@pytest.fixture
def device(db: psycopg.Connection) -> tuple[str, str]:
    return pair_v2(db)


@pytest.fixture
def on(client: Any) -> Fake:
    """The feature on and a fake service; the cards gate closed (shadow), as released."""
    runtime = client.app.state.runtime
    runtime.enabled = frozenset({"perception"})
    runtime.perception = Fake()
    return runtime.perception  # type: ignore[no-any-return]


@pytest.fixture
def cards(client: Any, on: Fake) -> Fake:
    client.app.state.runtime.cards = (
        True  # the seam (`Runtime.cards`): only the simulator's test server sets it
    )
    return on


@pytest.fixture
def phone(db: psycopg.Connection) -> tuple[str, str, Any, str]:
    """A paired device with a Face ID key (egress asks presence by default) and its device key."""
    device_id, token, _ = pair_v2_key(db)
    return device_id, token, stored_key(db, device_id, "k-bio", "biometric"), "k-bio"


def today(client: Any) -> str:
    runtime = client.app.state.runtime
    return runtime.clock().astimezone(ZoneInfo(runtime.owner.tz)).date().isoformat()


def tomorrow(client: Any) -> str:
    """The day of "everything up to now": tomorrow in the zone pisa follows."""
    runtime = client.app.state.runtime
    return (runtime.clock().astimezone(ZoneInfo(runtime.owner.tz)).date() + timedelta(days=1)).isoformat()


def sign(client: Any, phone: tuple[str, str, Any, str], op: str, target: str) -> dict[str, str]:
    _, token, key, key_id = phone
    return device_headers(client, auth(token), key, op, target, key_id)


ROUTES = [
    ("GET", "/v1/perception", None),
    ("POST", "/v1/perception", {"enabled": True}),
    ("GET", "/v1/perception/maybe_late", None),
    ("GET", "/v1/perception/backfill-preview?days=7", None),
    ("POST", "/v1/perception/backfill", {"days": 7}),
    ("POST", "/v1/perception/backfill/stop", None),
    ("GET", "/v1/perception/matters", None),
    ("GET", "/v1/questions", None),
    ("POST", f"/v1/questions/{QUESTION}/answer", {"reply": "yes", "answer_id": ANSWER_ID}),
    ("POST", f"/v1/questions/{QUESTION}/undo", None),
]


# -- the feature and discovery
# ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_every_route_is_404_while_the_feature_is_off(
    client: Any, device: Any, method: str, path: str, body: Any
) -> None:
    _, token = device
    client.app.state.runtime.enabled = frozenset()  # the suite runs with PISA_EXPERIMENTAL=all: switch it off
    answer = client.request(method, path, json=body, headers=auth(token))
    assert answer.status_code == 404 and code(answer) == "not_found"


def test_discovery_says_2_10_and_lists_the_features_only_while_served(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ids() -> list[str]:
        return [f["id"] for f in client.get("/v1/server").json()["features"]]

    runtime = client.app.state.runtime
    runtime.enabled = frozenset()  # the suite runs with PISA_EXPERIMENTAL=all: switch it off
    doc = client.get("/v1/server").json()
    assert doc["contract"]["versions"][-8:] == ["2.9", "2.10", "2.11", "2.12", "2.13", "2.14", "2.15", "2.16"]
    assert versions.CONTRACT == "2.16"
    assert "perception" not in ids() and "perception.cards" not in ids()  # a 2.8 app's discovery, unchanged
    runtime.enabled = frozenset({"perception"})
    assert "perception" in ids() and "perception.cards" not in ids()  # shadow (D18): the routes, no cards
    runtime.cards = True
    assert {"perception", "perception.cards"} <= set(ids())
    runtime.enabled = frozenset()  # the gate open and the feature off: nothing
    assert "perception.cards" not in ids()


# -- state, on and off
# -------------------------------------------------------------------------------------------


def test_the_state_is_read_from_the_service(client: Any, device: Any, on: Fake) -> None:
    _, token = device
    got = client.get("/v1/perception", headers=auth(token))
    assert got.status_code == 200 and on.calls == [("state", ())]
    assert got.json() == {
        "enabled": False, "key_promotion": False, "since": None,
        "ready": {"model": False, "consent": True, "storage": False},
        "paused": None, "budget": {"per_day": 3, "released_today": 0},
    }  # fmt: skip


def test_turning_on_is_signed_egress_over_the_target_on(
    client: Any, db: psycopg.Connection, on: Fake, phone: Any
) -> None:
    _, token, _, _ = phone
    body = {"enabled": True}
    assert (
        code(client.post("/v1/perception", json=body, headers=auth(token))) == "biometric_required"
    )  # unsigned
    wrong = sign(client, phone, "perception_off", "on")
    assert code(client.post("/v1/perception", json=body, headers=wrong)) == "biometric_required"  # another op
    other = sign(client, phone, "perception_on", "off")
    assert (
        code(client.post("/v1/perception", json=body, headers=other)) == "biometric_required"
    )  # another target
    assert on.calls == []  # nothing was asked of the service
    done = client.post("/v1/perception", json=body, headers=sign(client, phone, "perception_on", "on"))
    assert done.status_code == 200 and done.json()["enabled"] is True
    assert [c[0] for c in on.calls] == ["turn_on"]
    assert on.calls == [("turn_on", ())]  # only the mail from now on


def test_the_past_days_read_is_its_own_signed_act_naming_the_days(
    client: Any, db: psycopg.Connection, on: Fake, phone: Any
) -> None:
    """Contract 2.12 (D-188): `POST /v1/perception/backfill {days}` is a separate signed act, op
    `perception_backfill`, target `days:<n>`, class `egress`: a signature for turning reading on, or for
    other days, is refused and nothing reaches the service; 1 to 30 days only. `POST /v1/perception` no longer
    takes the days."""
    _, token, _, _ = phone
    body = {"days": 14}
    wrong = (("perception_on", "on"), ("perception_on", "days:14"), ("perception_backfill", "days:7"),
             ("perception_backfill", "14"), ("perception_backfill", "on:14"))  # fmt: skip
    for op, target in wrong:
        refused = client.post("/v1/perception/backfill", json=body, headers=sign(client, phone, op, target))
        assert code(refused) == "biometric_required", (op, target)
    assert (
        code(client.post("/v1/perception/backfill", json=body, headers=auth(token))) == "biometric_required"
    )
    assert on.calls == []
    done = client.post(
        "/v1/perception/backfill", json=body, headers=sign(client, phone, "perception_backfill", "days:14")
    )
    assert done.status_code == 200 and on.calls == [("start_backfill", (14,))]
    for bad in ({"days": 0}, {"days": 31}, {}, {"days": "7"}):
        assert (
            code(client.post("/v1/perception/backfill", json=bad, headers=auth(token))) == "validation_failed"
        )
    old = client.post("/v1/perception", json={"enabled": True, "backfill_days": 7}, headers=auth(token))
    assert old.status_code == 400 and code(old) == "validation_failed"  # one way: the days are their own act
    assert on.calls == [("start_backfill", (14,))]


@pytest.mark.parametrize("refusal", ["backfill_not_on", "backfill_once"])
def test_the_past_days_read_is_refused_while_off_and_a_second_time(
    client: Any, on: Fake, phone: Any, refusal: str
) -> None:
    """The service's refusals pass through as they are: 404 while reading is off, 400 a second time in the
    same opt-in."""
    status, code_ = (404, "not_found") if refusal == "backfill_not_on" else (400, "validation_failed")
    on.raises = PisaError(code_, refusal, "x")
    got = client.post(
        "/v1/perception/backfill",
        json={"days": 7},
        headers=sign(client, phone, "perception_backfill", "days:7"),
    )
    assert got.status_code == status and code(got) == code_


def test_stopping_the_read_needs_the_device_and_no_signature_and_is_harmless_twice(
    client: Any, device: Any, on: Fake
) -> None:
    """`POST /v1/perception/backfill/stop` only reduces processing: the paired device, no signature; the
    answer is the state; a second stop is no error."""
    _, token = device
    assert client.post("/v1/perception/backfill/stop").status_code == 401
    on.on = True
    for _ in range(2):
        got = client.post("/v1/perception/backfill/stop", headers=auth(token))
        assert got.status_code == 200 and got.json()["enabled"] is True
    assert on.calls == [("stop_backfill", ()), ("stop_backfill", ())]


def test_the_backfill_preview_is_counts_only_and_needs_the_device_but_not_the_opt_in(
    client: Any, device: Any, on: Fake
) -> None:
    """Contract 2.12: `GET /v1/perception/backfill-preview?days=N`: the mails and the cap, nothing else, with
    perception still off (the app shows it before it signs the read, `days:<n>`); 1 to 30 days only."""
    _, token = device
    assert client.get("/v1/perception/backfill-preview?days=14").status_code in (401, 403)  # no device
    got = client.get("/v1/perception/backfill-preview?days=14", headers=auth(token))
    assert got.status_code == 200 and got.json() == {"mails": 4, "cap_eur": "0.04"}
    assert on.calls == [("backfill_preview", (14,))] and on.on is False
    for bad in ("0", "31", "x", ""):
        refused = client.get(f"/v1/perception/backfill-preview?days={bad}", headers=auth(token))
        assert refused.status_code == 400 and code(refused) == "validation_failed", bad
    assert code(client.get("/v1/perception/backfill-preview", headers=auth(token))) == "validation_failed"
    assert on.calls == [("backfill_preview", (14,))]


def test_the_state_carries_the_past_days_progress_when_there_is_one(
    client: Any, device: Any, on: Fake
) -> None:
    _, token = device
    assert "backfill" not in client.get("/v1/perception", headers=auth(token)).json()
    on.on = True
    state = on._state()  # pyright: ignore[reportPrivateUsage]
    state.backfill = SimpleNamespace(state="stopped_at_cap", read=2, total=4)
    on._state = lambda: state  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    got = client.get("/v1/perception", headers=auth(token)).json()
    assert got["backfill"] == {"state": "stopped_at_cap", "read": 2, "total": 4}
    for shown in ("stopped", "failed"):  # reading turned off mid-read; three failed fetches
        state.backfill = SimpleNamespace(state=shown, read=1, total=None)
        got = client.get("/v1/perception", headers=auth(token)).json()
        assert got["backfill"] == {"state": shown, "read": 1, "total": None}


def test_the_opt_in_asks_a_stronger_key_than_a_device_key_by_default(
    client: Any, db: psycopg.Connection, on: Fake
) -> None:
    set_policy(db, "device", egress="presence")  # as a server that asked for more than a device key
    device_id, token, key = pair_v2_key(db)  # the device's own key, `device` kind
    headers = device_headers(client, auth(token), key, "perception_on", "on", own(device_id))
    refused = client.post("/v1/perception", json={"enabled": True}, headers=headers)
    assert refused.status_code == 403 and code(refused) == "signature_kind_required" and on.calls == []
    off = device_headers(client, auth(token), key, "perception_off", "off", own(device_id))
    assert (
        client.post("/v1/perception", json={"enabled": False}, headers=off).status_code == 200
    )  # account: a device key


def test_the_service_s_refusals_reach_the_app(client: Any, on: Fake, phone: Any) -> None:
    for name in ("model_not_configured", "ai_consent_required", "perception_blob_root_missing"):
        on.raises = PisaError(name, "words", "do this")  # type: ignore[arg-type]
        got = client.post(
            "/v1/perception", json={"enabled": True}, headers=sign(client, phone, "perception_on", "on")
        )
        assert got.status_code == 409 and code(got) == name


def test_turning_off_is_signed_account_and_turn_off_and_delete_runs_the_one_erase(
    client: Any, db: psycopg.Connection, on: Fake, phone: Any
) -> None:
    runtime = client.app.state.runtime
    off = client.post(
        "/v1/perception", json={"enabled": False}, headers=sign(client, phone, "perception_off", "off")
    )
    assert (off.status_code == 200 and "erase" not in (off.json() or {})) or off.json().get("erase") is None
    on.calls.clear()
    target = f"perception:{tomorrow(client)}"
    plain = sign(client, phone, "perception_off", "off")  # the off signature does not cover the deletion
    body = {"enabled": False, "delete": True}
    assert code(client.post("/v1/perception", json=body, headers=plain)) == "biometric_required"
    assert on.calls == [] and db.execute("SELECT count(*) FROM erase_jobs").fetchone() == (0,)
    done = client.post("/v1/perception", json=body, headers=sign(client, phone, "erase", target))
    assert done.status_code == 200
    job = done.json()["erase"]
    assert job["family"] == "perception" and job["state"] in ("queued", "running", "done")
    assert on.calls[0][0] == "turn_off"  # the state change first, then the erase
    client.portal.call(runtime.erase.settled)
    assert db.execute("SELECT family, state FROM erase_jobs").fetchone() == ("perception", "done")
    again = client.post("/v1/perception", json=body, headers=sign(client, phone, "erase", target))
    assert (
        again.status_code == 200
    )  # a new signature, the same job while one runs or a new one: never an error
    assert (
        client.post("/v1/perception", json={"enabled": True, "delete": True}, headers=plain).status_code
        == 400
    )


def test_a_failed_off_erases_nothing(client: Any, db: psycopg.Connection, on: Fake, phone: Any) -> None:
    on.raises = PisaError("internal", "words", "do this")
    target = f"perception:{tomorrow(client)}"
    got = client.post(
        "/v1/perception",
        json={"enabled": False, "delete": True},
        headers=sign(client, phone, "erase", target),
    )
    assert got.status_code == 500 and db.execute("SELECT count(*) FROM erase_jobs").fetchone() == (0,)


# -- the reads
# ---------------------------------------------------------------------------------------------------


def test_while_the_gate_is_closed_both_reads_are_empty_lists_and_the_service_is_not_asked(
    client: Any, device: Any, on: Fake
) -> None:
    _, token = device
    qs = client.get("/v1/questions", headers=auth(token))
    assert (
        qs.status_code == 200
        and qs.json()["questions"] == []
        and qs.json()["budget"] == {"per_day": 3, "released_today": 0}
    )
    late = client.get("/v1/perception/maybe_late", headers=auth(token))
    assert late.status_code == 200 and late.json()["items"] == [] and len(late.json()["day"]) == 10
    assert on.calls == []


def test_the_reads_are_the_services_and_a_read_twice_is_the_same(
    client: Any, device: Any, cards: Fake
) -> None:
    _, token = device
    headers = {**auth(token), "X-Pisa-Contract": "2.10"}
    first = client.get("/v1/questions", headers={**headers, "Accept-Language": "it"})
    assert first.status_code == 200 and first.json()["questions"] == [CARD]
    assert client.get("/v1/questions", headers=headers).json() == first.json()
    late = client.get("/v1/perception/maybe_late", headers=headers).json()
    assert late == {"items": [], "day": today(client)}
    assert {c[0] for c in cards.calls} == {"questions", "maybe_late"}  # reads only: no write call exists


LINE = {
    "id": str(uuid.UUID(int=91)),
    "text": "Purchase (since 9 Dec): “Delivered” was expected by 12 Dec.",
    "matter": {"kind": "purchase", "since": "2026-12-09"},
    "event": "delivered",
    "due_on": "2026-12-12",
    "sources": [],
}


def test_only_a_client_that_speaks_2_10_or_later_gets_real_content(
    client: Any, device: Any, cards: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract 2.10: `X-Pisa-Contract` 2.10 or later gets the cards and the lines; absent, unparsable or
    older, the lists are empty exactly as 2.9 serves them (the budget's `per_day` as configured, nothing
    released today), and the service is not asked."""

    async def late(lang: str) -> list[dict[str, Any]]:
        cards._do("maybe_late", lang)
        return [LINE]

    monkeypatch.setattr(cards, "maybe_late", late)
    _, token = device
    for value in ("2.10", "2.11"):
        headers = {**auth(token), "X-Pisa-Contract": value}
        assert client.get("/v1/questions", headers=headers).json()["questions"] == [CARD]
        assert client.get("/v1/perception/maybe_late", headers=headers).json()["items"] == [LINE]
    cards.calls.clear()
    for value in (None, "2.9", "2.0", "garbage", "2.", "x" * 80):
        headers = auth(token) | ({"X-Pisa-Contract": value} if value else {})
        qs = client.get("/v1/questions", headers=headers)
        assert qs.status_code == 200, value
        assert qs.json() == {
            "questions": [], "budget": {"per_day": 3, "released_today": 0}, "day": today(client)
        }  # fmt: skip
        late_ = client.get("/v1/perception/maybe_late", headers=headers)
        assert late_.status_code == 200 and late_.json() == {"items": [], "day": today(client)}, value
    assert cards.calls == []


# -- answering
# ---------------------------------------------------------------------------------------------------


def answer(
    client: Any, phone: Any, body: dict[str, Any], signed_for: str, op: str = "perception_answer"
) -> Any:
    return client.post(
        f"/v1/questions/{QUESTION}/answer",
        json=body,
        headers=sign(client, phone, op, f"{QUESTION}:{signed_for}"),
    )


def test_an_answer_is_signed_over_the_question_and_the_reply(client: Any, cards: Fake, phone: Any) -> None:
    yes = {"reply": "yes", "answer_id": ANSWER_ID}
    # a signature for `no` with the body `yes`, one for another question, one for another op: all refused
    assert code(answer(client, phone, yes, "no")) == "biometric_required"
    headers = sign(client, phone, "perception_answer", f"{uuid.UUID(int=78)}:yes")
    assert (
        code(client.post(f"/v1/questions/{QUESTION}/answer", json=yes, headers=headers))
        == "biometric_required"
    )
    assert code(answer(client, phone, yes, "yes", op="perception_off")) == "biometric_required"
    assert (
        code(client.post(f"/v1/questions/{QUESTION}/answer", json=yes, headers=auth(phone[1])))
        == "biometric_required"
    )
    assert cards.calls == []
    done = answer(client, phone, yes, "yes")
    assert done.status_code == 200
    assert done.json() == {"question": QUESTION, "state": "answered", "undo_until": "2026-12-15T09:03:00Z"}
    name, args = cards.calls[0]
    assert name == "answer" and args[:4] == (QUESTION, "yes", None, ANSWER_ID)


def test_a_contradictions_yes_is_signed_with_its_choice(client: Any, cards: Fake, phone: Any) -> None:
    body = {"reply": "yes", "choice": "a", "answer_id": ANSWER_ID}
    assert code(answer(client, phone, body, "yes")) == "biometric_required"  # the choice is part of the text
    assert code(answer(client, phone, body, "yes:b")) == "biometric_required"
    assert answer(client, phone, body, "yes:a").status_code == 200
    assert cards.calls[0][1][2] == "a"
    stray = {"reply": "no", "choice": "a", "answer_id": ANSWER_ID}
    assert answer(client, phone, stray, "no:a").status_code == 400  # a choice goes with a yes only


def test_the_same_answer_id_twice_asks_the_service_twice_and_it_answers_the_first_result_both_times(
    client: Any, cards: Fake, phone: Any
) -> None:
    body = {"reply": "no", "answer_id": ANSWER_ID}
    first, again = answer(client, phone, body, "no"), answer(client, phone, body, "no")
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    assert [c[0] for c in cards.calls] == ["answer", "answer"]


@pytest.mark.parametrize(
    ("name", "status"),
    [("question_decided", 409), ("question_expired", 410), ("not_found", 404), ("perception_off", 404)],
)
def test_the_services_refusals_keep_their_codes_and_statuses(
    client: Any, cards: Fake, phone: Any, name: str, status: int
) -> None:
    cards.raises = PisaError(name, "words", "do this")  # type: ignore[arg-type]
    got = answer(client, phone, {"reply": "yes", "answer_id": ANSWER_ID}, "yes")
    assert (got.status_code, code(got)) == (status, name)


def test_a_busy_lock_is_503_try_again_for_an_answer_and_an_undo(client: Any, cards: Fake, phone: Any) -> None:
    cards.raises = reply.Busy()
    got = answer(client, phone, {"reply": "yes", "answer_id": ANSWER_ID}, "yes")
    assert got.status_code == 503 and code(got) == "try_again"
    undone = client.post(
        f"/v1/questions/{QUESTION}/undo", headers=sign(client, phone, "perception_answer", f"{QUESTION}:undo")
    )
    assert undone.status_code == 503 and code(undone) == "try_again"
    assert reply.LOCK_WAIT_MS == 5_000  # waited five seconds for the lock, never a request held for minutes


def test_an_undo_is_signed_over_its_own_target(client: Any, cards: Fake, phone: Any) -> None:
    url = f"/v1/questions/{QUESTION}/undo"
    assert (
        code(client.post(url, headers=sign(client, phone, "perception_answer", f"{QUESTION}:yes")))
        == "biometric_required"
    )
    assert (
        code(client.post(url, headers=sign(client, phone, "perception_answer", f"{QUESTION}:no")))
        == "biometric_required"
    )
    done = client.post(url, headers=sign(client, phone, "perception_answer", f"{QUESTION}:undo"))
    assert done.status_code == 200 and done.json() == {"question": QUESTION, "state": "released"}


def test_while_the_gate_is_closed_an_answer_is_404(client: Any, on: Fake, phone: Any) -> None:
    got = answer(client, phone, {"reply": "yes", "answer_id": ANSWER_ID}, "yes")
    assert got.status_code == 404 and on.calls == []


def test_a_malformed_answer_is_400(client: Any, cards: Fake, phone: Any) -> None:
    assert answer(client, phone, {"reply": "maybe", "answer_id": ANSWER_ID}, "maybe").status_code == 400
    assert answer(client, phone, {"reply": "yes", "answer_id": "not-a-uuid"}, "yes").status_code == 400
    assert cards.calls == []


def test_the_openapi_describes_the_six_routes_and_the_new_codes(client: Any) -> None:
    spec = client.get("/openapi.json").json()
    for method, path in (
        ("get", "/v1/perception"), ("post", "/v1/perception"), ("get", "/v1/perception/maybe_late"),
        ("get", "/v1/questions"), ("post", "/v1/questions/{question_id}/answer"),
        ("post", "/v1/questions/{question_id}/undo"),
    ):  # fmt: skip
        assert method in spec["paths"][path], (method, path)
    codes = {
        c
        for part in spec["components"]["schemas"]["ErrorBody"]["properties"]["code"]["anyOf"]
        for c in part.get("enum", [])
    }
    assert {
        "question_decided",
        "question_expired",
        "perception_off",
        "perception_blob_root_missing",
        "try_again",
    } <= codes
    assert "perception" in str(spec["components"]["schemas"]["EraseIn"]["properties"]["family"])


def test_ready_says_what_turning_it_on_still_needs(
    client: Any, db: psycopg.Connection, device: Any, on: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token = device
    ready = lambda: client.get("/v1/perception", headers=auth(token)).json()["ready"]  # noqa: E731
    assert ready() == {"model": False, "consent": True, "storage": False}
    db.execute(
        "INSERT INTO model_slots (id, model_ref) VALUES ('perception.extract', 'provider/model') "
        "ON CONFLICT (id) DO UPDATE SET model_ref = EXCLUDED.model_ref"
    )
    assert ready()["model"] is True
    assert not hasattr(client.app.state.runtime.settings, "perception_blobs")  # one home: PerceptionSettings
    monkeypatch.setenv("PISA_PERCEPTION_BLOBS", "/var/lib/pisa/blobs")
    get_perception_settings.cache_clear()
    try:
        assert ready()["storage"] is True
    finally:
        monkeypatch.delenv("PISA_PERCEPTION_BLOBS")
        get_perception_settings.cache_clear()
    assert ready()["storage"] is False
    db.execute("UPDATE devices SET ai_consent_revision = repeat('0', 32) WHERE id = %s", (device[0],))
    assert ready()["consent"] is False  # the consent does not cover the second reading as it is now


def test_the_bundles_default_folder_reaches_readiness_with_an_old_env(
    client: Any, device: Any, on: Fake, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An .env from before the variable has none: what compose hands the server is the folder the image makes,
    and with that folder there (a temp one stands in for it) readiness says storage. Doctor reads none."""
    from tests.test_deploy_perception_volume import FOLDER, compose_blobs

    handed = compose_blobs({})  # the old .env: no PISA_PERCEPTION_BLOBS in it
    assert handed == FOLDER
    stand_in = tmp_path / handed.lstrip("/")
    stand_in.mkdir(parents=True, mode=0o700)
    monkeypatch.delenv("PISA_PERCEPTION_BLOBS", raising=False)
    monkeypatch.setenv("PISA_PERCEPTION_BLOBS", str(stand_in))  # compose's value, under the stand-in's root
    get_perception_settings.cache_clear()
    try:
        assert get_perception_settings().perception_blobs.endswith(handed)
        _, token = device
        ready = client.get("/v1/perception", headers=auth(token)).json()["ready"]
        assert ready["storage"] is True and os.access(stand_in, os.W_OK)
    finally:
        get_perception_settings.cache_clear()
