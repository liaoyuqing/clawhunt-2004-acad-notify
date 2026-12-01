"""Guard that keeps personal data out of every outgoing message.

The order forbids personal data (mobile number, id card, e-mail) inside a
subscribe message or an inbox notification, so every rendered payload passes
through :func:`assert_no_pii` before it reaches a sender.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
LANDLINE_RE = re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

#: Field names that must never travel in a message payload.
FORBIDDEN_KEY_PARTS: tuple[str, ...] = (
    "phone",
    "mobile",
    "tel",
    "cell",
    "email",
    "id_card",
    "idcard",
    "wechat",
    "wxid",
)


class PiiLeakError(ValueError):
    """Raised when a payload carries something that looks like personal data."""


def _scan_text(text: str) -> str | None:
    for name, pattern in (
        ("mobile_number", MOBILE_RE),
        ("landline_number", LANDLINE_RE),
        ("email_address", EMAIL_RE),
        ("id_card_number", ID_CARD_RE),
    ):
        if pattern.search(text):
            return name
    return None


def _walk(value: Any, path: str, hits: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if any(part in lowered for part in FORBIDDEN_KEY_PARTS):
                hits.append(path + "." + str(key) + ":forbidden_field")
            _walk(item, path + "." + str(key), hits)
    elif isinstance(value, (list, tuple, set)):
        for index, item in enumerate(value):
            _walk(item, path + "[" + str(index) + "]", hits)
    elif isinstance(value, str):
        found = _scan_text(value)
        if found is not None:
            hits.append(path + ":" + found)


def find_pii(payload: Any) -> list[str]:
    """Return the field paths that look like personal data (empty when clean)."""
    hits: list[str] = []
    _walk(payload, "", hits)
    return hits


def assert_no_pii(*payloads: Any) -> None:
    """Raise :class:`PiiLeakError` if any payload carries personal data.

    Only paths and category names are reported, never the offending value, so
    the exception itself is safe to log.
    """
    hits: list[str] = []
    for payload in payloads:
        _walk(payload, "", hits)
    if hits:
        raise PiiLeakError("payload rejected, personal data detected at: " + ", ".join(sorted(set(hits))))


def iter_strings(value: Any) -> Iterable[str]:
    """Yield every string inside a nested payload (helper for tests)."""
    if isinstance(value, dict):
        for item in value.values():
            yield from iter_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from iter_strings(item)
    elif isinstance(value, str):
        yield value
