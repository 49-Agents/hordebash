"""Safe fleet error codes and the common fleet exception."""
from __future__ import annotations

NOT_BOUND = "not_bound"
FORBIDDEN = "forbidden"
START_DISABLED = "start_disabled"
MODEL_UNAVAILABLE = "model_unavailable"
WAITING_FOR_USAGE = "waiting_for_usage"
RELEASE_REQUIRED = "release_required"
STALE_RELEASE = "stale_release"
INCOMPLETE_RESULT = "incomplete_result"
CLAIM_EXPIRED = "claim_expired"
IDEMPOTENCY_CONFLICT = "idempotency_conflict"
CONTINUITY_ERROR = "continuity_error"
CLOSED = "closed"
INVALID_ARGUMENT = "invalid_argument"
INVALID_SETTINGS = "invalid_settings"

ALL_CODES = frozenset({
    NOT_BOUND,
    FORBIDDEN,
    START_DISABLED,
    MODEL_UNAVAILABLE,
    WAITING_FOR_USAGE,
    RELEASE_REQUIRED,
    STALE_RELEASE,
    INCOMPLETE_RESULT,
    CLAIM_EXPIRED,
    IDEMPOTENCY_CONFLICT,
    CONTINUITY_ERROR,
    CLOSED,
    INVALID_ARGUMENT,
    INVALID_SETTINGS,
})


class FleetError(Exception):
    """A safe, caller-facing fleet error."""

    def __init__(self, code: str, message: str, retry_after: str | None = None,
                 details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.details = details

    def to_dict(self) -> dict:
        result = {"code": self.code, "message": self.message}
        if self.retry_after is not None:
            result["retry_after"] = self.retry_after
        if self.details is not None:
            result["details"] = self.details
        return result
