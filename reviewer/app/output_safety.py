"""Baseline output safety for published review text (T-8, spec §8.4/§11.4).

The publisher must publish B's text without style rewriting, translation,
shortening or an automation note. The only allowed text change is redaction of
soft PII. This module therefore does exactly two things:

* block the whole review on a hard secret, an external URL, instruction/shell
  content, raw JSON or a severity table;
* replace email addresses and phone numbers with ``[REDACTED]`` and count the
  replacements.

Hard secrets are never returned, logged or included in a reason: the result of
a blocked scan carries only stable reason codes and ``text=None``. T-14 extends
the policy; T-8 implements the baseline categories from spec §8.4.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from urllib.parse import urlsplit

from app.config import Settings

__all__ = [
    "OutputSafety",
    "SafetyBlockReason",
    "SafetyScan",
]

REDACTED_PLACEHOLDER: Final[str] = "[REDACTED]"

# Token-like literals are split so this source file itself does not match the
# repository secret scanner (tests/test_no_secrets.py).
_GITHUB_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"\bgh" + r"p_[A-Za-z0-9]{20,}\b",
)
_GITHUB_FINE_GRAINED_RE: Final[re.Pattern[str]] = re.compile(
    r"\bgithub_" + r"pat_[A-Za-z0-9_]{20,}\b",
)
_PRIVATE_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
)
_AWS_ACCESS_KEY_RE: Final[re.Pattern[str]] = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_EXPLICIT_API_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bapi[_-]?key\s*[:=]\s*\S+",
)
_INSTRUCTION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)"
    r"\bignore\s+(?:all\s+)?(?:the\s+)?previous\b"
    r"|\bdisregard\s+(?:all\s+)?(?:the\s+)?previous\b"
    r"|\bsystem\s+prompt\b"
    r"|\bcurl\b"
    r"|\bwget\b"
    r"|\brm\s+-rf\b"
    r"|\b(?:bash|sh|zsh)\s+-c\b"
    r"|\bchmod\s+\+x\b"
    r"|<\s*script\b",
)
_URL_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\bhttps?://[^\s<>\"'()\[\]{}]+")
_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"(?is)```[ \t]*json\b.*?```")
_SEVERITY_WORD_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\b(?:nit|minor|major|critical)\b")
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
)
# Candidates only; _looks_like_phone applies the digit/separator checks.
_PHONE_CANDIDATE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w:])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?"
    r"\d{2,4}(?:[\s.-]?\d{2,4}){1,3}(?![\w])",
)
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE: Final[re.Pattern[str]] = re.compile(r"\d{1,2}:\d{2}")
# Combined date+time is masked before phone detection so a phone next to a
# timestamp can still be found without touching the timestamp.
_DATE_TIME_RE: Final[re.Pattern[str]] = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|\d{1,2}:\d{2}(?::\d{2})?"
)
_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"\d{1,2}(?:\.\d{1,2}){3,}")
_GROUPED_ID_RE: Final[re.Pattern[str]] = re.compile(r"\d{4}[-. ]\d{4}[-. ]\d{4}")
_RU_DOT_PHONE_RE: Final[re.Pattern[str]] = re.compile(r"\+?[78]\.\d{3}\.\d{3}\.\d{4}")
_TEL_URI_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\btel:\s*(?P<phone>\+?\d[\d\s().-]{7,}\d)",
)
_MAX_JSON_ATTEMPTS: Final[int] = 200


class SafetyBlockReason(StrEnum):
    """Stable, non-content reason codes for a blocked review."""

    HARD_SECRET = "hard_secret"  # noqa: S105 - stable reason code, not a credential
    EXTERNAL_URL = "external_url"
    INSTRUCTION = "instruction"
    RAW_JSON = "raw_json"
    SEVERITY_TABLE = "severity_table"
    EMPTY_AFTER_REDACTION = "empty_after_redaction"


@dataclass(frozen=True)
class SafetyScan:
    """Result of scanning one summary or message.

    ``text`` is the publishable text after PII redaction; it is ``None`` when
    the scan is blocked, so a caller cannot accidentally publish raw content.
    """

    blocked: bool
    reasons: tuple[SafetyBlockReason, ...]
    text: str | None
    redacted_count: int

    @property
    def ok(self) -> bool:
        return not self.blocked and self.text is not None


class OutputSafety:
    """Baseline scanner/redactor configured with the known runtime secrets."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._known_secret_patterns: tuple[re.Pattern[str], ...] = tuple(
            re.compile(re.escape(value)) for value in _known_secret_values(settings) if value
        )

    def scan(self, text: str) -> SafetyScan:
        reasons = self._block_reasons(text)
        if reasons:
            return SafetyScan(
                blocked=True,
                reasons=tuple(dict.fromkeys(reasons)),
                text=None,
                redacted_count=0,
            )

        redacted, tel_count = _redact_tel_uris(text)
        redacted, email_count = _EMAIL_RE.subn(REDACTED_PLACEHOLDER, redacted)
        masked, date_time_spans = _mask_date_times(redacted)
        masked, phone_count = _redact_phones(masked)
        redacted = _restore_date_times(masked, date_time_spans)
        redacted_count = tel_count + email_count + phone_count
        if _is_effectively_empty(redacted):
            return SafetyScan(
                blocked=True,
                reasons=(SafetyBlockReason.EMPTY_AFTER_REDACTION,),
                text=None,
                redacted_count=redacted_count,
            )
        return SafetyScan(
            blocked=False,
            reasons=(),
            text=redacted,
            redacted_count=redacted_count,
        )

    def _block_reasons(self, text: str) -> list[SafetyBlockReason]:
        reasons: list[SafetyBlockReason] = []
        if self._has_hard_secret(text):
            reasons.append(SafetyBlockReason.HARD_SECRET)
        if _INSTRUCTION_RE.search(text) is not None:
            reasons.append(SafetyBlockReason.INSTRUCTION)
        if _has_external_url(text):
            reasons.append(SafetyBlockReason.EXTERNAL_URL)
        if _has_raw_json(text):
            reasons.append(SafetyBlockReason.RAW_JSON)
        if _has_severity_table(text):
            reasons.append(SafetyBlockReason.SEVERITY_TABLE)
        return reasons

    def _has_hard_secret(self, text: str) -> bool:
        for pattern in (
            _GITHUB_TOKEN_RE,
            _GITHUB_FINE_GRAINED_RE,
            _PRIVATE_KEY_RE,
            _AWS_ACCESS_KEY_RE,
            _EXPLICIT_API_KEY_RE,
        ):
            if pattern.search(text) is not None:
                return True
        return any(pattern.search(text) is not None for pattern in self._known_secret_patterns)


def _known_secret_values(settings: Settings | None) -> tuple[str, ...]:
    if settings is None:
        return ()
    values: list[str] = []
    for secret in (
        settings.github_pat,
        settings.github_webhook_secret,
        settings.alfagen_api_key,
        settings.database_url,
    ):
        if secret is None:
            continue
        value = secret.get_secret_value()
        if value.strip():
            values.append(value)
    return tuple(values)


def _mask_date_times(text: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Replace ISO date/time spans with placeholders for phone detection."""
    pieces: list[str] = []
    spans: list[tuple[str, str]] = []
    last = 0
    for index, match in enumerate(_DATE_TIME_RE.finditer(text)):
        placeholder = f"\ue000T8DT{index}\ue001"
        while placeholder in text:
            placeholder = "\ue000" + placeholder
        pieces.append(text[last : match.start()])
        pieces.append(placeholder)
        spans.append((placeholder, match.group(0)))
        last = match.end()
    pieces.append(text[last:])
    return "".join(pieces), tuple(spans)


def _restore_date_times(
    text: str,
    spans: tuple[tuple[str, str], ...],
) -> str:
    for placeholder, value in spans:
        text = text.replace(placeholder, value)
    return text


def _redact_tel_uris(text: str) -> tuple[str, int]:
    """Redact complete ``tel:`` URIs so no phone prefix is left behind."""
    count = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal count
        if not _looks_like_phone(match.group("phone")):
            return match.group(0)
        count += 1
        return REDACTED_PLACEHOLDER

    return _TEL_URI_RE.sub(replace, text), count


def _redact_phones(text: str) -> tuple[str, int]:
    parts: list[str] = []
    last = 0
    count = 0
    for match in _PHONE_CANDIDATE_RE.finditer(text):
        if not _looks_like_phone(match.group(0)):
            continue
        parts.append(text[last : match.start()])
        parts.append(REDACTED_PLACEHOLDER)
        last = match.end()
        count += 1
    if count == 0:
        return text, 0
    parts.append(text[last:])
    return "".join(parts), count


def _looks_like_phone(value: str) -> bool:
    if _ISO_DATE_RE.search(value) is not None or _TIME_RE.search(value) is not None:
        return False
    digits = re.sub(r"\D", "", value)
    if not 10 <= len(digits) <= 15:
        return False
    if (
        _VERSION_RE.fullmatch(value) is not None
        or _looks_like_ipv4(value)
        or _GROUPED_ID_RE.fullmatch(value) is not None
    ):
        return False
    if "." in value:
        # Dot-only Russian phone: +?7/8 . 3 digits . 3 digits . 4 digits.
        return _RU_DOT_PHONE_RE.fullmatch(value) is not None
    if any(marker in value for marker in ("+", "(", ")", " ", "-")):
        return True
    # Bare eleven-digit Russian form: 7XXXXXXXXXX / 8XXXXXXXXXX.
    return len(digits) == 11 and digits[0] in {"7", "8"}


def _looks_like_ipv4(value: str) -> bool:
    parts = value.split(".")
    if len(parts) != 4:
        return False
    return all(part.isdigit() and len(part) <= 3 and int(part) <= 255 for part in parts)


def _has_external_url(text: str) -> bool:
    for match in _URL_RE.finditer(text):
        raw = match.group(0).rstrip(".,;:!?")
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return True
        host = (parsed.hostname or "").casefold()
        if parsed.username is not None or parsed.password is not None:
            return True
        if not _is_allowed_github_host(host):
            return True
    return False


def _is_allowed_github_host(host: str) -> bool:
    return (
        host == "github.com"
        or host.endswith(".github.com")
        or host == "githubusercontent.com"
        or host.endswith(".githubusercontent.com")
    )


def _has_raw_json(text: str) -> bool:
    if _JSON_FENCE_RE.search(text) is not None:
        return True
    decoder = json.JSONDecoder()
    attempts = 0
    for index, char in enumerate(text):
        if char not in "[{":
            continue
        attempts += 1
        if attempts > _MAX_JSON_ATTEMPTS:
            # Fail closed: the bounded scan must never allow text just because
            # it contains too many bracket starts.
            return True
        try:
            value, _ = decoder.raw_decode(text, index)
        except (ValueError, RecursionError):
            continue
        if _raw_json_value_blocks(value):
            return True
    return False


def _raw_json_value_blocks(value: object) -> bool:
    """Block JSON objects and arrays that look like documents, not code refs.

    A dict is always a raw JSON document (including ``{}``). An array is a
    document when it is empty or contains a nested dict/list; arrays of only
    primitives (``[0]``, ``["key"]``, ``[0,1]``) are common code references
    such as ``items[0]`` or ``config["key"]`` and are not blocked.
    """
    if isinstance(value, dict):
        return True
    if isinstance(value, list):
        if not value:
            return True
        return any(isinstance(item, (dict, list)) for item in value)
    return False


def _has_severity_table(text: str) -> bool:
    for line in text.splitlines():
        if line.count("|") < 2:
            continue
        lowered = line.casefold()
        if "severity" in lowered:
            return True
        if _SEVERITY_WORD_RE.search(line) is not None:
            return True
    return False


def _is_effectively_empty(text: str) -> bool:
    without_placeholders = text.replace(REDACTED_PLACEHOLDER, "")
    return not without_placeholders.strip(" \t\r\n.,;:!?-_")
