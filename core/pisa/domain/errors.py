"""Error codes shared by the live session (`/v2/live`'s runs) and the REST API.

Every error names the real cause (`message`) and what to do about it (`action`).
"""

from typing import Any, Literal, get_args

ProtocolErrorCode = Literal[
    "auth_failed",
    "invalid_message",
    "model_not_configured",
    "provider_key_missing",
    "provider_error",
    # D-184 s6: what a model call's failure is to the app, a closed set it has the words for (the
    # provider's own text never leaves the server: `PisaError.model_code`)
    "model_unavailable",
    "model_timeout",
    "model_bad_answer",
    "model_refused",
    # a run, a talk or a call the user's AI consent does not cover (never blamed on the provider)
    "ai_consent_required",
    "budget_exceeded",
    "rate_limited",
    "internal",
    "approval_expired",
    "approval_decided",
    "biometric_required",
    # a Google model or Gemini Live on a key the owner hasn't said is paid (domain/google_tier.py)
    "google_ai_tier_not_paid",
    # contract 2.15: also on the socket, an ask about a drawing or a space's block that is no longer there
    "not_found",
]
RestOnlyErrorCode = Literal[
    "pairing_code_invalid",
    "model_incompatible",
    "model_capability_missing",
    "validation_failed",
    "connector_not_configured",
    "connector_auth_failed",
    "connector_not_connected",
    "push_not_configured",
    "location_unknown",
    "place_provider_not_configured",
    "places_cap_reached",
    "place_provider_error",
    "last_device",
    "plan_changed",
    "check_in_answered",
    "options_expired",
    "google_permission_missing",
    "undo_expired",
    "talk_economy",
    "talker_unavailable",
    "connector_off",
    "voice_consent_missing",
    "voice_cohort_missing",
    # contract 2: what the phone was shown is no longer what would run (CONTRACT-2 §6.4); nothing ran
    "approval_changed",
    # contract 2's privacy revision (CONTRACT-2 §4.3-§4.5): a session token past its hour, a device the server
    # revoked, and a run or consent the user's AI consent does not cover
    "session_expired",
    "device_revoked",
    # a key still serves some feature slots (`slots` names them): give a replacement, or move them first
    "provider_in_use",
    # what another device owns (its conversation): only that device acts on it
    "other_device",
    # contract 2.6: PISA_SECRETS_KEY is not set, so a route that seals a secret (a key, a Google client, a
    # model server's key) can't store it
    "secrets_key_missing",
    # contract 2.6: `DELETE /v1/notices/{id}` for a notice that already reached the user
    "notice_delivered",
    # contract 2.6: `POST /v1/forse/{id}/answer` for an item answered already (`action` and `at` say how)
    "forse_decided",
    # contract 2.8: the key that signed is below the kind the signing policy asks (`required` names it)
    "signature_kind_required",
    # contract 2.8: the signing policy changed after the challenge was issued: ask for a new one
    "policy_changed",
    # contract 2.8: a lowering of the signing policy already waits its 24 hours (one at a time)
    "policy_pending",
    # contract 2.8: revoking this device would remove the last key at or above `presence` while the minimum
    # asks more than a device key
    "last_strong_key",
    # contract 2.9 (perception): a question answered under another answer id, or one that expired; the opt-in
    # is off; the server has no folder for pisa's copies of attachments; the lock the answer needs was not
    # free in five seconds (503, nothing was done)
    "question_decided",
    "question_expired",
    "perception_off",
    "perception_blob_root_missing",
    "try_again",
    # contract 2.10: `POST /v1/phone/keys` with a key id this server holds already; a route of 2.10 whose
    # server side is not released yet (501)
    "phone_key_taken",
    "not_implemented",
    # spaces: a change made on a revision that is no longer the space's (`revision` names the current one); a
    # place id this turn did not find, or not a Google place's
    "space_conflict",
    "space_place_unknown",
    # the night's change he changed since (deleted, edited or retired the claim): its undo changes nothing
    "change_superseded",
]
ErrorCode = ProtocolErrorCode | RestOnlyErrorCode

PROTOCOL_ERROR_CODES: frozenset[str] = frozenset(get_args(ProtocolErrorCode))

_HTTP_STATUS: dict[str, int] = {
    "auth_failed": 401,
    "invalid_message": 400,
    "model_not_configured": 409,
    "provider_key_missing": 409,
    "google_ai_tier_not_paid": 409,
    "provider_error": 502,
    "model_unavailable": 502,
    "model_timeout": 504,
    "model_bad_answer": 502,
    "model_refused": 422,
    "budget_exceeded": 402,
    "rate_limited": 429,
    "internal": 500,
    "pairing_code_invalid": 400,
    "not_found": 404,
    "model_incompatible": 400,
    # the slot's model, on the user's own server, lacks what the use needs (probed, or set by hand)
    "model_capability_missing": 409,
    "validation_failed": 400,
    "connector_not_configured": 409,
    "connector_auth_failed": 502,
    "connector_not_connected": 409,
    "push_not_configured": 409,
    "location_unknown": 409,
    "place_provider_not_configured": 409,
    "places_cap_reached": 402,
    "place_provider_error": 502,
    "last_device": 409,
    "plan_changed": 409,
    "check_in_answered": 409,
    "options_expired": 404,
    "approval_expired": 409,
    "approval_decided": 409,
    "approval_changed": 409,
    "biometric_required": 403,
    "google_permission_missing": 409,
    "undo_expired": 409,
    # the day is in economy (the setting, or the budget guard): the app takes today's path
    "talk_economy": 409,
    "talker_unavailable": 502,  # the talker's provider refused or is unreachable: the app takes economy
    # an enrolment needs their consent first, and the public cohort built once
    "voice_consent_missing": 409,
    "voice_cohort_missing": 409,
    "connector_off": 409,  # a source switched off in Settings: no sync, no call, no data taken
    "session_expired": 401,
    "device_revoked": 401,
    "ai_consent_required": 409,
    "provider_in_use": 409,
    "other_device": 403,
    "secrets_key_missing": 409,
    "notice_delivered": 409,
    "forse_decided": 409,
    "signature_kind_required": 403,
    "policy_changed": 409,
    "policy_pending": 409,
    "last_strong_key": 409,
    "question_decided": 409,
    "question_expired": 410,
    "perception_off": 404,
    "perception_blob_root_missing": 409,
    "try_again": 503,
    "phone_key_taken": 409,
    "not_implemented": 501,
    "space_conflict": 409,
    "space_place_unknown": 400,
    "change_superseded": 409,
}

# Contract 2's approval resume (`POST /v1/approvals/{id}/resume`, protocol/v2/openapi-v2-delta.json) answers a
# refusal made before anything ran with the table's status, except two: an expired approval is gone (410)
# and a missing signature is unauthorised (401). Other codes keep their own status there.
RESUME_REFUSAL_STATUS: dict[str, int] = {
    code: _HTTP_STATUS[code] for code in ("not_found", "approval_decided", "approval_changed")
} | {"approval_expired": 410, "biometric_required": 401}

_RETRYABLE = frozenset(
    {
        "provider_error", "model_unavailable", "model_timeout", "model_bad_answer",
        "rate_limited", "internal", "place_provider_error", "try_again",
    }
)  # fmt: skip
# the codes a model call's failure shows the app (`PisaError.model_code`): the app has their words
MODEL_CODES = ("model_unavailable", "model_timeout", "model_bad_answer", "model_refused", "rate_limited")


class PisaError(Exception):
    """A failure with a machine code, the real cause in plain words, and the action to take."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        action: str = "",
        *,
        detail: str = "",
        extra: dict[str, Any] | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.message = message
        self.action = action
        self.detail = detail  # a machine word for logs (never content): "token_limit", "empty"…
        # machine fields the error body carries for the app ("economy_reason", "provider", "slots")
        self.extra = extra or {}
        self._status = status  # an error that keeps its own HTTP status
        # set only by a model call's failure (`pisa.brain.models.gateway`): the one of `MODEL_CODES` the
        # app shows for it, with no word of the provider's
        self.model_code: str | None = None

    @property
    def http_status(self) -> int:
        return self._status or _HTTP_STATUS[self.shown_code]

    @property
    def shown_code(self) -> str:
        """The code the app sees: a model call's failure shows its `model_code`, never `provider_error`."""
        return self.model_code or self.code

    @property
    def shown_message(self) -> str:
        """What the app is told: a model call's failure is its code only (the app localises it)."""
        return self.model_code or self.message

    @property
    def shown_action(self) -> str:
        return "" if self.model_code else self.action

    @property
    def retryable(self) -> bool:
        return self.shown_code in _RETRYABLE

    @property
    def protocol_code(self) -> ProtocolErrorCode:
        """The code the live session sends (REST-only codes have no equivalent there: `internal`)."""
        code = self.shown_code
        return code if code in PROTOCOL_ERROR_CODES else "internal"  # type: ignore[return-value]

    def __repr__(self) -> str:
        return f"PisaError({self.code!r}, {self.message!r})"
