"""Validation for TTL policies and explicit memory expirations."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal

TTLInputField = Literal["ttl_policy", "expires_at"]
_DAY_POLICY = re.compile(r"[0-9]+d")


class TTLValidationError(ValueError):
    """A rejected TTL or expiry value with a stable surface error payload."""

    code = "invalid_ttl_input"

    def __init__(self, field: TTLInputField, detail: str) -> None:
        self.field = field
        self.detail = detail
        super().__init__(detail)

    def as_result(self) -> dict[str, str | bool]:
        """Return the stable structured error used by the CLI and MCP tool."""
        return {
            "ok": False,
            "error": self.code,
            "field": self.field,
            "detail": self.detail,
        }


def validate_ttl_policy(value: str | None) -> str:
    """Return a supported non-expiring, session, or positive day policy."""
    if value is None or value == "permanent":
        return "permanent"
    if value == "session":
        return value
    if isinstance(value, str) and _DAY_POLICY.fullmatch(value) and int(value[:-1]) > 0:
        return value
    raise TTLValidationError(
        "ttl_policy",
        "must be 'permanent', 'session', or a positive integer followed by 'd' (for example, '30d')",
    )


def validate_expires_at(value: str | None) -> str | None:
    """Validate an ISO-8601 expiry and normalize it to a UTC ``Z`` timestamp."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise TTLValidationError("expires_at", "must be a valid ISO-8601 timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TTLValidationError("expires_at", "must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
