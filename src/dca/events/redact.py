"""Redaction for audit payloads.

The rule is intentionally conservative: a value is removed when its *key*
looks like a credential, and a few common inline credential forms in free text
are masked.  This is not a general-purpose DLP system and is documented as a
best-effort safeguard (``SECURITY.md`` §9).
"""

from __future__ import annotations

import re
from typing import Any

_SENSITIVE_SEGMENTS = {
    "APIKEY",
    "AUTHORIZATION",
    "COOKIE",
    "CREDENTIAL",
    "CREDENTIALS",
    "KEY",
    "PASSWD",
    "PASSWORD",
    "SECRET",
    "SECRETS",
    "TOKEN",
}

_SEGMENT_RE = re.compile(r"[^A-Za-z0-9]+")
_INLINE_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?key|secret|token|password|passwd)\b"
    r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_REDACTED = "***"


def _key_is_sensitive(key: str) -> bool:
    parts = {part.upper() for part in _SEGMENT_RE.split(key) if part}
    return bool(parts & _SENSITIVE_SEGMENTS)


def redact_text(text: str) -> str:
    """Mask common inline credential forms in free text."""

    text = _BEARER_RE.sub("Bearer ***", text)
    text = _OPENAI_KEY_RE.sub(_REDACTED, text)
    text = _INLINE_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    return text


def redact(value: Any, *, key: str | None = None) -> Any:
    """Return a recursively redacted copy of ``value``."""

    if key is not None and _key_is_sensitive(key):
        return _REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, set):
        return [redact(item) for item in sorted(value, key=repr)]
    return value
