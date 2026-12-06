from __future__ import annotations

import hmac

import pytest
from app.webhook import (
    InvalidSignatureError,
    MalformedWebhookError,
    PayloadTooLargeError,
    read_limited_body,
    verify_signature,
)
from starlette.requests import Request

from tests.db_helpers import run
from tests.webhook_fixtures import WEBHOOK_SECRET, sign_body


def _request(
    chunks: list[bytes],
    *,
    content_length: int | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))

    pending = list(chunks)

    async def receive() -> dict[str, object]:
        if pending:
            body = pending.pop(0)
            return {
                "type": "http.request",
                "body": body,
                "more_body": bool(pending),
            }
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/webhooks/github",
        "raw_path": b"/webhooks/github",
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
    }
    return Request(scope, receive)


def _read(request: Request, limit: int) -> bytes:
    async def call() -> bytes:
        return await read_limited_body(request, limit)

    result: bytes = run(call())
    return result


def test_read_body_accepts_body_at_limit() -> None:
    body = b"12345"

    assert _read(_request([body], content_length=5), 5) == body


def test_read_body_rejects_declared_oversize() -> None:
    with pytest.raises(PayloadTooLargeError):
        _read(_request([b"123456"], content_length=6), 5)


def test_read_body_rejects_chunked_oversize_without_content_length() -> None:
    with pytest.raises(PayloadTooLargeError):
        _read(_request([b"x" * 30, b"y" * 30]), 50)


def test_read_body_rejects_invalid_content_length() -> None:
    with pytest.raises(MalformedWebhookError, match="invalid_content_length"):
        _read(_request([b"{}"], content_length=-1), 10)


def test_read_body_rejects_non_numeric_content_length() -> None:
    request = _request([b"{}"])
    request.scope["headers"] = [(b"content-length", b"not-a-number")]

    with pytest.raises(MalformedWebhookError, match="invalid_content_length"):
        _read(request, 10)


def test_signature_accepts_valid_hmac() -> None:
    body = b'{"action":"opened"}'

    verify_signature(WEBHOOK_SECRET, body, sign_body(body))


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "sha1=deadbeef",
        "sha256=",
        "sha256=not-hex",
        "sha256=" + "a" * 63,
        "sha256=" + "a" * 65,
        "sha256=" + "A" * 64,
    ],
)
def test_signature_rejects_missing_or_malformed(header: str | None) -> None:
    with pytest.raises(InvalidSignatureError):
        verify_signature(WEBHOOK_SECRET, b"{}", header)


def test_signature_rejects_wrong_secret() -> None:
    body = b"{}"

    with pytest.raises(InvalidSignatureError):
        verify_signature(WEBHOOK_SECRET, body, sign_body(body, "other-secret"))


def test_signature_uses_timing_safe_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def spy(left: str, right: str) -> bool:
        calls.append((left, right))
        return hmac.compare_digest(left, right)

    monkeypatch.setattr("app.webhook.compare_digest", spy)
    body = b"{}"

    verify_signature(WEBHOOK_SECRET, body, sign_body(body))

    assert len(calls) == 1
    assert calls[0][0] == calls[0][1]


def test_signature_rejects_body_mismatch() -> None:
    signature = sign_body(b'{"action":"opened"}')

    with pytest.raises(InvalidSignatureError):
        verify_signature(WEBHOOK_SECRET, b'{"action":"synchronize"}', signature)
