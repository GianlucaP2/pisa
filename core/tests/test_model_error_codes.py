"""D-184 s6: a model call's failure reaches the app as one code of a closed set; the provider's own words
never do (SCAN-2 2.2, finding 7: a malformed last answer ended the turn as `provider_error` with an English
provider sentence in the app's red banner)."""

import json
from typing import Any

import httpx
import pytest
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, ModelRequestTimeout, UnexpectedModelBehavior

from pisa.api.app import error_response
from pisa.brain.models.gateway import map_provider_error
from pisa.domain.errors import MODEL_CODES, PROTOCOL_ERROR_CODES, PisaError
from pisa.services.session_messages import Error
from tests.conftest import PROTOCOL_DIR, pair, set_key
from tests.live_app import live

PROVIDER_WORDS = "OpenAI rejected the key sk-test-0000 for the model gpt-example"


class Spec:  # the provider as the mapping reads it
    name = "OpenAI"
    compatible = False
    id = "openai"


class Ref:
    model_id = "gpt-example"


def mapped(exc: Exception) -> PisaError:
    return map_provider_error(exc, Spec(), Ref(), "sk-test-0000")  # type: ignore[arg-type]


CASES: list[tuple[str, Exception]] = [
    ("model_unavailable", ModelHTTPError(503, "m", body=PROVIDER_WORDS)),
    ("model_unavailable", ModelHTTPError(401, "m", body=PROVIDER_WORDS)),
    ("model_unavailable", ModelHTTPError(404, "m", body=PROVIDER_WORDS)),
    ("model_unavailable", ModelAPIError("m", PROVIDER_WORDS)),
    ("model_timeout", httpx.ReadTimeout(PROVIDER_WORDS)),
    ("model_timeout", ModelRequestTimeout("m", 30.0)),
    ("model_refused", UnexpectedModelBehavior("Content filter triggered")),
    ("model_bad_answer", UnexpectedModelBehavior("Exceeded maximum retries (1) for output validation")),
    ("model_bad_answer", UnexpectedModelBehavior("Received empty model response")),
    ("model_bad_answer", UnexpectedModelBehavior("Model token limit (4096) exceeded")),
    ("rate_limited", ModelHTTPError(429, "m", body=PROVIDER_WORDS)),
]


@pytest.mark.parametrize(("code", "exc"), CASES)
def test_every_provider_failure_maps_to_one_closed_code(code: str, exc: Exception) -> None:
    err = mapped(exc)
    assert err.model_code == code and code in MODEL_CODES
    assert err.shown_code == code and err.shown_message == code and err.shown_action == ""


@pytest.mark.parametrize(("code", "exc"), CASES)
def test_the_frame_and_the_http_body_carry_the_code_never_the_provider_s_words(
    code: str, exc: Exception
) -> None:
    err = mapped(exc)
    frame = Error.from_error(err, reply_to="00000000-0000-4000-8000-000000000001")
    assert (frame.code, frame.message, frame.action) == (code, code, None)
    body = json.loads(bytes(error_response(err).body))["error"]
    assert (body["code"], body["message"], body["action"]) == (code, code, "")
    assert "OpenAI" not in json.dumps(body) and "sk-test" not in json.dumps(body)


def test_the_codes_are_in_the_protocol_and_each_has_its_fixture() -> None:
    schema = json.loads((PROTOCOL_DIR / "schema" / "pisa-device-protocol.v1.json").read_text())
    listed = set(schema["$defs"]["error"]["properties"]["code"]["enum"]) if "$defs" in schema else set()
    wanted = {*MODEL_CODES, "ai_consent_required"}
    assert wanted <= listed and wanted <= PROTOCOL_ERROR_CODES
    for code in (*MODEL_CODES, "ai_consent_required"):
        fixture = json.loads((PROTOCOL_DIR / "fixtures" / "valid" / f"error_turn_{code}.json").read_text())
        assert fixture["code"] == code and fixture["message"] == code
        assert code in PROTOCOL_ERROR_CODES


def test_other_provider_errors_keep_their_own_code_on_rest() -> None:
    err = PisaError("provider_error", "Open-Meteo has no forecast.", "Try again later")
    assert error_response(err).status_code == 502
    assert json.loads(bytes(error_response(err).body))["error"]["code"] == "provider_error"


def test_a_missing_consent_is_never_the_provider_s_fault() -> None:
    err = PisaError("ai_consent_required", "The AI consent no longer covers this.", "Give it again")
    assert err.model_code is None
    frame = Error.from_error(err)
    assert frame.code == "ai_consent_required" and not frame.retryable
    assert error_response(err).status_code == 409


def _ended(app: Any, turn: dict[str, Any]) -> dict[str, Any]:
    return app.run_ends(turn["runId"])[-1]["event"]


def test_a_provider_outage_ends_the_turn_as_model_unavailable(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key
) -> None:
    fake_models.default = ModelHTTPError(503, "m", body=PROVIDER_WORDS)
    set_key(db, secrets_key)
    device_id, token = pair(db)
    with live(client, token, device_id) as app:
        ended = _ended(app, app.say("ciao", lang="it-IT"))
    errors = [m for m in app.sent if m["type"] == "error"]
    assert ended["type"] == "RUN_ERROR" and ended["code"] == "model_unavailable"
    assert ended["message"] == "model_unavailable" and "OpenAI" not in json.dumps(app.sent)
    assert [e["code"] for e in errors] == ["model_unavailable"] and errors[0]["retryable"] is True


def test_a_malformed_answer_gets_one_retry_then_model_bad_answer(  # type: ignore[no-untyped-def]
    client, db, fake_models, secrets_key
) -> None:
    from tests.test_acting import Model

    # the model calls add_task without its title every time: one retry with the error, then the turn ends
    bad = Model("ciao", [("add_task", {})] * 3, steps=True)
    fake_models.default = bad
    set_key(db, secrets_key)
    device_id, token = pair(db)
    with live(client, token, device_id) as app:
        ended = _ended(app, app.say("ciao", lang="it-IT"))
    assert ended["type"] == "RUN_ERROR" and ended["code"] == "model_bad_answer", ended
    assert bad.seen == 2  # the first call and the one retry: never a third
    assert ended["message"] == "model_bad_answer"
