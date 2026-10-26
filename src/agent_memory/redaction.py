"""Secret redaction before any content is persisted to the on-disk store.

The redaction order matters: provider-specific prefixes (e.g. ``sk-ant-``,
``github_pat_``) must run before generic catch-alls (``sk-``) so the generic
pattern cannot consume the prefix portion of the longer key. The
``secret-named`` assignment rule is conservative — its value must match an
expected alphabet and be at least 16 characters — so we do not destroy
ordinary prose that merely contains words like "password" or "token".

Redactions swap the matched value for the literal token ``[REDACTED]`` while
leaving the surrounding context (key name, separator, quotes) intact so the
stored text remains readable and grep-able. JSON Web Tokens and URL-embedded
basic-auth credentials (``https://user:password@host``) are redacted as well.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["redact_secrets", "contains_secret", "redact_structure"]


# PEM private key blocks (multi-line, bounded by BEGIN/END markers).
_PEM_PRIVATE_KEY: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)

# Bearer <token>. The word "Bearer" itself is preserved to keep authentication
# framing clear; only the token value is nulled.
_BEARER_TOKEN: Final[re.Pattern[str]] = re.compile(r"(?i)\b(Bearer)(\s+)([A-Za-z0-9_\-=+./]{16,})")

# JSON Web Tokens: header.payload.signature, each segment base64url. The
# header and (for JSON claims) the payload both begin with "eyJ".
_JWT: Final[re.Pattern[str]] = re.compile(
    r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"
)

# Credentials embedded in a URL (``https://user:password@host``). The user
# name and host are preserved; only the password is nulled.
_BASIC_AUTH_URL: Final[re.Pattern[str]] = re.compile(r"(https?://[^/\s:@]+:)([^@\s/]{4,})(@)")

# Provider-specific prefixes. Order: more specific (longer prefix) before generic.
_ANTHROPIC_KEY: Final[re.Pattern[str]] = re.compile(r"\bsk-ant-[A-Za-z0-9\-]{16,}\b")
# OpenAI keys: bare ``sk-...`` plus ``sk-proj-``/``sk-live-``/``sk-test-``
# project-scoped keys, whose bodies may contain hyphens and underscores.
_OPENAI_KEY: Final[re.Pattern[str]] = re.compile(
    r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"
)

_GITHUB_PAT_FINE: Final[re.Pattern[str]] = re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b")
_GITHUB_PAT_LEGACY: Final[re.Pattern[str]] = re.compile(r"\bghp_[A-Za-z0-9]{16,}\b")
_GITHUB_OAUTH: Final[re.Pattern[str]] = re.compile(r"\bgho_[A-Za-z0-9]{16,}\b")

_SLACK_TOKEN: Final[re.Pattern[str]] = re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")

_AWS_ACCESS_KEY: Final[re.Pattern[str]] = re.compile(r"\bAKIA[0-9A-Z]{16}\b")

# High-entropy assignments for secret-named keys.
#   group(1) = key name     (api_key|secret|password|token|client_secret)
#   group(2) = separator    (" = " / ": " etc.)
#   group(3) = opening quote (optional)
#   group(4) = value
#   group(5) = closing quote (optional)
_SECRET_NAMED_ASSIGNMENT: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|token|client[_-]?secret)"
    r"(\s*[:=]\s*)"
    r"([\"']?)([A-Za-z0-9_\-/+=]{16,})([\"']?)"
)


def _replace_assignment(match: re.Match[str]) -> str:
    """Substitute the value of a ``key=value`` pair with ``[REDACTED]`` while
    keeping the key, separator, and any surrounding quotes intact so the
    resulting text remains readable and unambiguous.
    """
    return f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED]{match.group(5)}"


def _replace_bearer(match: re.Match[str]) -> str:
    """Replace only the token portion of a ``Bearer <token>`` sequence."""
    return f"{match.group(1)}{match.group(2)}[REDACTED]"


def redact_secrets(text: str) -> str:
    """Return ``text`` with any recognised secret values replaced by ``[REDACTED]``.

    The function is idempotent — calling it on an already-redacted string is
    a no-op — and is deliberately cheap (regex passes only) so it can be used
    inline during transcript capture and memory ingestion.
    """
    if not text:
        return text
    # Order: structural blocks first, then provider prefixes from most
    # specific to least specific, then the assignment-by-name fallback.
    text = _PEM_PRIVATE_KEY.sub("[REDACTED]", text)
    text = _JWT.sub("[REDACTED]", text)
    text = _BASIC_AUTH_URL.sub(r"\1[REDACTED]\3", text)
    text = _BEARER_TOKEN.sub(_replace_bearer, text)
    text = _ANTHROPIC_KEY.sub("[REDACTED]", text)
    text = _GITHUB_PAT_FINE.sub("[REDACTED]", text)
    text = _GITHUB_PAT_LEGACY.sub("[REDACTED]", text)
    text = _GITHUB_OAUTH.sub("[REDACTED]", text)
    text = _SLACK_TOKEN.sub("[REDACTED]", text)
    text = _AWS_ACCESS_KEY.sub("[REDACTED]", text)
    text = _SECRET_NAMED_ASSIGNMENT.sub(_replace_assignment, text)
    text = _OPENAI_KEY.sub("[REDACTED]", text)
    return text


def contains_secret(text: str) -> bool:
    """Return ``True`` when ``text`` would be modified by :func:`redact_secrets`."""
    return redact_secrets(text) != text


def redact_structure(value: object) -> object:
    """Recursively redact every string inside a JSON-like structure.

    Frontmatter carries nested provenance, trigger payloads, and security
    metadata in addition to the human-readable summary/body. Redacting the
    whole structure — not just the top-level strings — keeps seeded secrets
    out of ``extra_provenance``, triggers, skill scripts, and finding records.
    Non-string scalars are returned unchanged.
    """
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_structure(item) for item in value]
    if isinstance(value, dict):
        return {redact_secrets(str(key)): redact_structure(item) for key, item in value.items()}
    return value
