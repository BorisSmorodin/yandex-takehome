from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.config import Settings, load_settings
from app.main import create_app
from fastapi.testclient import TestClient

from tests.db_helpers import DatabaseFactory, execute, fetch_all, fetch_scalar
from tests.helpers import structured_records
from tests.webhook_fixtures import (
    HEAD_SHA,
    NEW_HEAD_SHA,
    OLD_HEAD_SHA,
    PR_NUMBER,
    REPO_FULL_NAME,
    WEBHOOK_SECRET,
    make_pull_request_payload,
    webhook_headers,
)

UNREACHABLE_DSN = "postgresql+asyncpg://reviewer:test-only@127.0.0.1:1/reviewer_test"


def _settings(database_url: str, **overrides: str) -> Settings:
    env = {
        "DATABASE_URL": database_url,
        "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "ALLOWLIST_REPOS": REPO_FULL_NAME,
        **overrides,
    }
    return load_settings(env)


def _settings_without_secret(database_url: str, **overrides: str) -> Settings:
    env = {
        "DATABASE_URL": database_url,
        "ALLOWLIST_REPOS": REPO_FULL_NAME,
        **overrides,
    }
    return load_settings(env)


def _body(**overrides: Any) -> bytes:
    return json.dumps(make_pull_request_payload(**overrides), sort_keys=True).encode()


def _body_without(path: tuple[str, ...], **overrides: Any) -> bytes:
    payload = make_pull_request_payload(**overrides)
    node: Any = payload
    for key in path[:-1]:
        node = node[key]
    node.pop(path[-1])
    return json.dumps(payload, sort_keys=True).encode()


def _headers(
    body: bytes,
    *,
    delivery_id: str = "delivery-1",
    event: str = "pull_request",
    secret: str = WEBHOOK_SECRET,
) -> dict[str, str]:
    return webhook_headers(
        delivery_id=delivery_id,
        body=body,
        event=event,
        secret=secret,
    )


def _jobs(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        """
        SELECT id, dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
               event_action, delivery_id, status, available_at, last_error_code,
               finished_at, created_at
        FROM jobs
        ORDER BY created_at, dedup_key
        """,
    )


def _deliveries(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        """
        SELECT delivery_id, event, action, repo_full_name, pr_number, status,
               error_code, received_at, processed_at
        FROM webhook_deliveries
        ORDER BY received_at, delivery_id
        """,
    )


def _insert_run(
    database_url: str,
    *,
    index: int,
    status: str = "published",
    started_at: datetime | None = None,
    opencode_session_id: str | None = "session",
    opencode_exit_code: int | None = None,
    reached_b: bool = True,
) -> None:
    now = datetime.now(UTC)
    head_sha = f"{index:040x}"
    resolved_started_at = started_at if started_at is not None else (now if reached_b else None)
    execute(
        database_url,
        """
        WITH new_job AS (
            INSERT INTO jobs (
                dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
                status, available_at, finished_at
            )
            VALUES (
                :dedup_key, :repo, :pr_number, :head_sha, 'review', 'webhook',
                'done', :now, :now
            )
            RETURNING id
        )
        INSERT INTO runs (
            job_id, repo_full_name, pr_number, head_sha, status, started_at,
            finished_at, opencode_session_id, opencode_exit_code
        )
        SELECT id, :repo, :pr_number, :head_sha, :status, :started_at,
               :now, :opencode_session_id, :opencode_exit_code
        FROM new_job
        """,
        {
            "dedup_key": f"seed#{index}#{head_sha}#review",
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": head_sha,
            "now": now,
            "status": status,
            "started_at": resolved_started_at,
            "opencode_session_id": opencode_session_id,
            "opencode_exit_code": opencode_exit_code,
        },
    )


def test_opened_enqueues_job_and_returns_202(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202
    assert response.content == b""

    jobs = _jobs(database_url)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["dedup_key"] == f"{REPO_FULL_NAME}#{PR_NUMBER}#{HEAD_SHA}#review"
    assert job["repo_full_name"] == REPO_FULL_NAME
    assert job["pr_number"] == PR_NUMBER
    assert job["head_sha"] == HEAD_SHA
    assert job["purpose"] == "review"
    assert job["trigger"] == "webhook"
    assert job["event_action"] == "opened"
    assert job["delivery_id"] == "delivery-1"
    assert job["status"] == "queued"
    assert job["last_error_code"] is None
    assert job["finished_at"] is None
    assert abs((job["available_at"] - job["created_at"]).total_seconds()) < 5

    deliveries = _deliveries(database_url)
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "accepted"
    assert deliveries[0]["repo_full_name"] == REPO_FULL_NAME
    assert deliveries[0]["pr_number"] == PR_NUMBER


def test_synchronize_uses_debounce(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body(action="synchronize")

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202
    job = _jobs(database_url)[0]
    delta = (job["available_at"] - job["created_at"]).total_seconds()
    assert 30 <= delta <= 60
    assert job["event_action"] == "synchronize"


def test_ready_for_review_after_draft_enqueues_without_debounce(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    draft_body = _body(action="opened", draft=True)
    ready_body = _body(action="ready_for_review", draft=False)

    with TestClient(create_app(_settings(database_url))) as client:
        draft_response = client.post(
            "/webhooks/github",
            content=draft_body,
            headers=_headers(draft_body, delivery_id="delivery-draft"),
        )
        ready_response = client.post(
            "/webhooks/github",
            content=ready_body,
            headers=_headers(ready_body, delivery_id="delivery-ready"),
        )

    assert draft_response.status_code == 204
    assert ready_response.status_code == 202
    jobs = _jobs(database_url)
    assert len(jobs) == 1
    assert jobs[0]["event_action"] == "ready_for_review"
    assert abs((jobs[0]["available_at"] - jobs[0]["created_at"]).total_seconds()) < 5

    ignored = [row for row in _deliveries(database_url) if row["delivery_id"] == "delivery-draft"]
    assert len(ignored) == 1
    assert ignored[0]["status"] == "ignored"
    assert ignored[0]["error_code"] == "draft"


def test_duplicate_delivery_is_idempotent(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url))) as client:
        first = client.post("/webhooks/github", content=body, headers=_headers(body))
        second = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert first.status_code == 202
    assert second.status_code == 204
    assert len(_jobs(database_url)) == 1
    assert len(_deliveries(database_url)) == 1


def test_duplicate_delivery_with_different_payload_does_not_enqueue(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    first_body = _body(head_sha=OLD_HEAD_SHA)
    second_body = _body(head_sha=NEW_HEAD_SHA)

    with TestClient(create_app(_settings(database_url))) as client:
        first = client.post("/webhooks/github", content=first_body, headers=_headers(first_body))
        second = client.post(
            "/webhooks/github",
            content=second_body,
            headers=_headers(second_body),
        )

    assert first.status_code == 202
    assert second.status_code == 204
    jobs = _jobs(database_url)
    assert len(jobs) == 1
    assert jobs[0]["head_sha"] == OLD_HEAD_SHA


def test_dedup_same_head_sha_does_not_create_second_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    opened_body = _body(action="opened")
    sync_body = _body(action="synchronize")

    with TestClient(create_app(_settings(database_url))) as client:
        opened = client.post(
            "/webhooks/github",
            content=opened_body,
            headers=_headers(opened_body, delivery_id="delivery-opened"),
        )
        synchronize = client.post(
            "/webhooks/github",
            content=sync_body,
            headers=_headers(sync_body, delivery_id="delivery-sync"),
        )

    assert opened.status_code == 202
    assert synchronize.status_code == 204
    assert len(_jobs(database_url)) == 1
    ignored = [row for row in _deliveries(database_url) if row["delivery_id"] == "delivery-sync"]
    assert len(ignored) == 1
    assert ignored[0]["status"] == "ignored"
    assert ignored[0]["error_code"] == "job_exists"


def test_new_head_sha_supersedes_old_queued_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    old_body = _body(action="opened", head_sha=OLD_HEAD_SHA)
    new_body = _body(action="synchronize", head_sha=NEW_HEAD_SHA)

    with TestClient(create_app(_settings(database_url))) as client:
        old_response = client.post(
            "/webhooks/github",
            content=old_body,
            headers=_headers(old_body, delivery_id="delivery-old"),
        )
        new_response = client.post(
            "/webhooks/github",
            content=new_body,
            headers=_headers(new_body, delivery_id="delivery-new"),
        )

    assert old_response.status_code == 202
    assert new_response.status_code == 202
    jobs = _jobs(database_url)
    assert len(jobs) == 2
    old_job = next(job for job in jobs if job["head_sha"] == OLD_HEAD_SHA)
    new_job = next(job for job in jobs if job["head_sha"] == NEW_HEAD_SHA)
    assert old_job["status"] == "superseded"
    assert old_job["finished_at"] is not None
    assert new_job["status"] == "queued"


def test_daily_cap_creates_skipped_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    for index in range(5):
        _insert_run(database_url, index=index, started_at=now - timedelta(hours=1))
    body = _body(action="opened", head_sha=NEW_HEAD_SHA)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204
    job = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert job["status"] == "skipped"
    assert job["last_error_code"] == "daily_run_limit"
    assert job["finished_at"] is not None
    delivery = _deliveries(database_url)[-1]
    assert delivery["status"] == "accepted"
    assert delivery["error_code"] == "daily_run_limit"


def test_old_runs_outside_window_do_not_count(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    for index in range(5):
        _insert_run(
            database_url,
            index=index,
            started_at=now - timedelta(hours=25),
        )
    body = _body(action="opened", head_sha=NEW_HEAD_SHA)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202
    job = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert job["status"] == "queued"


@pytest.mark.parametrize("status", ["preparing", "skipped", "superseded"])
def test_runs_that_never_reached_b_do_not_consume_cap(
    postgres_database: DatabaseFactory,
    status: str,
) -> None:
    database_url = postgres_database()
    for index in range(5):
        _insert_run(
            database_url,
            index=index,
            status=status,
            reached_b=False,
            opencode_session_id=None,
        )
    body = _body(action="opened", head_sha=NEW_HEAD_SHA)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"repo_full_name": "other/repo"}, "repo_not_allowlisted"),
        ({"include_head_repo": False}, "head_repo_missing"),
        ({"head_repo_full_name": "fork/yandex-takehome"}, "fork"),
        ({"head_repo_id": 999}, "fork"),
        ({"state": "closed"}, "not_open"),
        ({"merged": True}, "merged"),
        ({"author_type": "Bot"}, "bot_author"),
        ({"author_login": "dependabot[bot]"}, "bot_author"),
    ],
)
def test_filtered_pull_requests_return_204_without_job(
    postgres_database: DatabaseFactory,
    overrides: dict[str, Any],
    reason: str,
) -> None:
    database_url = postgres_database()
    body = _body(**overrides)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "ignored"
    assert delivery["error_code"] == reason


def test_bare_allowlist_entry_is_fail_closed(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(
        create_app(_settings(database_url, ALLOWLIST_REPOS="yandex-takehome"))
    ) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204
    assert _jobs(database_url) == []
    assert _deliveries(database_url)[0]["error_code"] == "repo_not_allowlisted"


def test_duplicate_ignored_delivery_is_idempotent(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = _body(repo_full_name="other/repo")

    with TestClient(create_app(_settings(database_url))) as client:
        first = client.post("/webhooks/github", content=body, headers=_headers(body))
        second = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert first.status_code == 204
    assert second.status_code == 204
    assert _jobs(database_url) == []
    assert len(_deliveries(database_url)) == 1


def test_non_pull_request_event_returns_204_without_parsing_body(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = b"not-json"

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post(
            "/webhooks/github",
            content=body,
            headers=_headers(body, event="push"),
        )

    assert response.status_code == 204
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["event"] == "push"
    assert delivery["status"] == "ignored"
    assert delivery["error_code"] == "event_not_supported"


def test_unsupported_action_returns_204_without_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = json.dumps({"action": "edited"}).encode()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["action"] == "edited"
    assert delivery["error_code"] == "action_not_supported"


def test_malformed_json_returns_400(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = b'{"action": "opened"'

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 400
    assert response.json()["detail"] == "malformed_payload"
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "error"
    assert delivery["error_code"] == "malformed_payload"


def test_missing_required_payload_field_returns_400(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    payload = make_pull_request_payload()
    payload.pop("pull_request")
    body = json.dumps(payload).encode()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 400
    assert response.json()["detail"] == "malformed_payload"
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "error"
    assert delivery["error_code"] == "malformed_payload"


@pytest.mark.parametrize(
    "path",
    [
        ("action",),
        ("repository",),
        ("pull_request",),
        ("pull_request", "head"),
        ("pull_request", "base"),
        ("pull_request", "head", "sha"),
    ],
)
def test_structural_malformed_fields_return_400(
    postgres_database: DatabaseFactory,
    path: tuple[str, ...],
) -> None:
    database_url = postgres_database()
    body = _body_without(path)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 400
    assert response.json()["detail"] == "malformed_payload"
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "error"
    assert delivery["error_code"] == "malformed_payload"


def test_wrong_field_types_return_400(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    bad_action = make_pull_request_payload()
    bad_action["action"] = 123
    bad_repository = make_pull_request_payload()
    bad_repository["repository"] = ["not", "an", "object"]

    with TestClient(create_app(_settings(database_url))) as client:
        for index, payload in enumerate((bad_action, bad_repository)):
            body = json.dumps(payload).encode()
            response = client.post(
                "/webhooks/github",
                content=body,
                headers=_headers(body, delivery_id=f"wrong-type-{index}"),
            )
            assert response.status_code == 400
            assert response.json()["detail"] == "malformed_payload"

    assert _jobs(database_url) == []
    assert len(_deliveries(database_url)) == 2
    assert all(row["status"] == "error" for row in _deliveries(database_url))


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        (("pull_request", "state"), "not_open"),
        (("pull_request", "draft"), "state_unknown"),
        (("pull_request", "merged"), "state_unknown"),
        (("pull_request", "user"), "author_unknown"),
        (("repository", "id"), "repo_id_missing"),
        (("pull_request", "head", "repo", "id"), "repo_id_missing"),
        (("pull_request", "base", "repo", "id"), "repo_id_missing"),
        (("pull_request", "head", "repo"), "head_repo_missing"),
        (("pull_request", "base", "repo"), "base_repo_missing"),
    ],
)
def test_missing_semantic_fields_fail_closed_204(
    postgres_database: DatabaseFactory,
    path: tuple[str, ...],
    reason: str,
) -> None:
    database_url = postgres_database()
    body = _body_without(path)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "ignored"
    assert delivery["error_code"] == reason


def test_replayed_error_delivery_with_same_body_is_idempotent(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    bad_body = b'{"action": "opened"'

    with TestClient(create_app(_settings(database_url))) as client:
        first = client.post(
            "/webhooks/github",
            content=bad_body,
            headers=_headers(bad_body, delivery_id="delivery-error"),
        )
        second = client.post(
            "/webhooks/github",
            content=bad_body,
            headers=_headers(bad_body, delivery_id="delivery-error"),
        )

    assert first.status_code == 400
    assert second.status_code == 204
    assert _jobs(database_url) == []
    assert _deliveries(database_url)[0]["status"] == "error"


def test_replayed_error_delivery_with_valid_body_is_idempotent(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    bad_body = b'{"action": "opened"'
    good_body = _body()

    with TestClient(create_app(_settings(database_url))) as client:
        first = client.post(
            "/webhooks/github",
            content=bad_body,
            headers=_headers(bad_body, delivery_id="delivery-error-valid"),
        )
        second = client.post(
            "/webhooks/github",
            content=good_body,
            headers=_headers(good_body, delivery_id="delivery-error-valid"),
        )

    assert first.status_code == 400
    assert second.status_code == 204
    assert _jobs(database_url) == []
    assert _deliveries(database_url)[0]["status"] == "error"


def test_invalid_signature_is_checked_before_duplicate_lookup(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url))) as client:
        first = client.post(
            "/webhooks/github",
            content=body,
            headers=_headers(body, delivery_id="delivery-signed"),
        )
        second = client.post(
            "/webhooks/github",
            content=body,
            headers=_headers(body, delivery_id="delivery-signed", secret="wrong-secret"),
        )

    assert first.status_code == 202
    assert second.status_code == 401
    assert len(_jobs(database_url)) == 1
    assert len(_deliveries(database_url)) == 1


def test_overlong_action_is_rejected_without_storing_payload(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = json.dumps({"action": "x" * 51}).encode()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 400
    assert response.json()["detail"] == "malformed_payload"
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "error"
    assert delivery["action"] is None


def test_missing_event_header_returns_400(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()
    headers = _headers(body)
    headers.pop("X-GitHub-Event")

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 400
    assert response.json()["detail"] == "missing_x_github_event"
    assert _jobs(database_url) == []


def test_missing_delivery_header_returns_400(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()
    headers = _headers(body)
    headers.pop("X-GitHub-Delivery")

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 400
    assert response.json()["detail"] == "missing_x_github_delivery"
    assert _jobs(database_url) == []


def test_missing_signature_returns_401(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()
    headers = _headers(body)
    headers.pop("X-Hub-Signature-256")

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=headers)

    assert response.status_code == 401
    assert response.json()["detail"] == "invalid_signature"
    assert _jobs(database_url) == []


def test_invalid_signature_returns_401(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post(
            "/webhooks/github",
            content=body,
            headers=_headers(body, secret="wrong-secret"),
        )

    assert response.status_code == 401
    assert _jobs(database_url) == []


def test_invalid_signature_leaves_a_rejection_log_without_body_or_secret(
    postgres_database: DatabaseFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """AC-2: a rejected HMAC leaves an audit log entry, never body or secret."""
    database_url = postgres_database()
    sentinel = "SENTINEL-SIGNATURE-BODY-DO-NOT-LOG"
    body = _body(title=sentinel, body=sentinel)
    bad_signature = "sha256=" + "0" * 64
    caplog.set_level(logging.DEBUG, logger="app.webhook")

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post(
            "/webhooks/github",
            content=body,
            headers={**_headers(body), "X-Hub-Signature-256": bad_signature},
        )

    assert response.status_code == 401
    assert response.json()["detail"] == "invalid_signature"
    assert _jobs(database_url) == []

    # A structured rejection event exists with the stable code, either as a
    # JSON ``event`` or a ``webhook_*`` message (D-131).
    records = structured_records(caplog)
    rejected = [
        record
        for record in records
        if record["event"] == "failed"
        and (
            "webhook_rejected" in record["message"]
            or record.get("error_code") == "invalid_signature"
        )
    ]
    assert rejected, "rejected HMAC must leave an audit log entry"
    assert any(record.get("error_code") == "invalid_signature" for record in rejected)
    assert any("invalid_signature" in record["message"] for record in rejected)

    # The log never contains the raw body, the signature header, or the secret.
    assert sentinel not in caplog.text
    assert bad_signature not in caplog.text
    assert WEBHOOK_SECRET not in caplog.text


def test_signature_is_checked_before_json_parsing(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = b"not-json"

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post(
            "/webhooks/github",
            content=body,
            headers=_headers(body, secret="wrong-secret"),
        )

    assert response.status_code == 401
    assert _jobs(database_url) == []


def test_oversized_body_returns_413(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url, MAX_WEBHOOK_BYTES="64"))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 413
    assert response.json()["detail"] == "payload_too_large"
    assert _jobs(database_url) == []


def test_body_at_limit_is_accepted(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(
        create_app(_settings(database_url, MAX_WEBHOOK_BYTES=str(len(body))))
    ) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202


def test_missing_webhook_secret_returns_503(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings_without_secret(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 503
    assert response.json()["detail"] == "webhook_not_configured"
    assert _jobs(database_url) == []


def test_queue_unavailable_returns_503() -> None:
    body = _body()

    with TestClient(create_app(_settings(UNREACHABLE_DSN))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 503
    assert response.json()["detail"] == "queue_unavailable"


def test_ignored_event_survives_unreachable_database() -> None:
    body = _body(repo_full_name="other/repo")

    with TestClient(create_app(_settings(UNREACHABLE_DSN))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204


def test_processing_disabled_returns_204_without_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url, PROCESSING_ENABLED="false"))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 204
    assert _jobs(database_url) == []
    delivery = _deliveries(database_url)[0]
    assert delivery["status"] == "ignored"
    assert delivery["error_code"] == "processing_disabled"


def test_custom_webhook_path(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url, WEBHOOK_PATH="/hooks/gh"))) as client:
        response = client.post("/hooks/gh", content=body, headers=_headers(body))
        default_path = client.post(
            "/webhooks/github",
            content=body,
            headers=_headers(body, delivery_id="delivery-default"),
        )

    assert response.status_code == 202
    assert default_path.status_code == 404


def test_request_latency_is_under_ten_seconds(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = _body()

    started = time.monotonic()
    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))
    elapsed = time.monotonic() - started

    assert response.status_code == 202
    assert elapsed < 10


def test_raw_payload_is_not_logged_or_stored(
    postgres_database: DatabaseFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()
    sentinel = "SENTINEL-RAW-PAYLOAD-DO-NOT-STORE"
    body = _body(title=sentinel, body=sentinel)
    caplog.set_level(logging.INFO, logger="app.webhook")

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202
    assert sentinel not in caplog.text
    assert WEBHOOK_SECRET not in caplog.text
    assert _headers(body)["X-Hub-Signature-256"] not in caplog.text

    for table in (_jobs(database_url), _deliveries(database_url)):
        for row in table:
            assert all(sentinel not in str(value) for value in row.values())


def test_unexpected_error_returns_500(
    postgres_database: DatabaseFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = postgres_database()
    body = _body()

    async def boom(_request: Any, _settings: Settings) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.main.handle_webhook", boom)

    with TestClient(
        create_app(_settings(database_url)),
        raise_server_exceptions=False,
    ) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 500


def test_delivery_count_matches_job_count_for_simple_flow(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    body = _body()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.post("/webhooks/github", content=body, headers=_headers(body))

    assert response.status_code == 202
    assert fetch_scalar(database_url, "SELECT count(*) FROM jobs") == 1
    assert fetch_scalar(database_url, "SELECT count(*) FROM webhook_deliveries") == 1
