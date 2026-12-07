from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from app.config import Settings, load_settings
from app.github import PullRequestInfo, ReviewComment
from app.inputs import build_comments_payload, build_pr_payload, build_task_payload

from tests.webhook_fixtures import HEAD_SHA, OLD_HEAD_SHA, PR_NUMBER, REPO_FULL_NAME

TASK_KEYS = {
    "caps",
    "dry_run",
    "event",
    "head_sha",
    "pr_number",
    "repo",
    "review_language",
    "run_id",
}
PR_KEYS = {
    "additions",
    "author",
    "base",
    "body",
    "changed_files",
    "deletions",
    "head",
    "title",
}
COMMENT_KEYS = {
    "author",
    "body",
    "created_at",
    "id",
    "in_reply_to_id",
    "line",
    "path",
    "side",
}


def _settings(**overrides: str) -> Settings:
    return load_settings(
        {
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            "GITHUB_PAT": "test-only-payload-secret",
            "GITHUB_WEBHOOK_SECRET": "webhook-secret",
            "DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:1/db",
            **overrides,
        }
    )


def _pr() -> PullRequestInfo:
    return PullRequestInfo(
        repo_full_name=REPO_FULL_NAME,
        number=PR_NUMBER,
        head_sha=HEAD_SHA,
        head_ref="feature",
        base_ref="main",
        base_sha=OLD_HEAD_SHA,
        state="open",
        draft=False,
        merged=False,
        title="Add checkout",
        body="Please review.",
        author_login="borissmorodin",
        html_url="https://github.com/borissmorodin/yandex-takehome/pull/42",
        additions=5,
        deletions=2,
        changed_files=3,
    )


def test_task_payload_has_only_the_documented_contract() -> None:
    run_id = uuid4()
    payload = build_task_payload(
        _settings(),
        run_id=run_id,
        repo_full_name=REPO_FULL_NAME.upper(),
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA.upper(),
        dry_run=False,
        pr_payload=build_pr_payload(_pr()),
    )

    assert set(payload) == TASK_KEYS
    assert payload["run_id"] == str(run_id)
    assert payload["repo"] == REPO_FULL_NAME
    assert payload["head_sha"] == HEAD_SHA
    assert payload["event"] == "COMMENT"
    assert payload["dry_run"] is False
    # auto + an English PR title/body resolves to the configured default.
    assert payload["review_language"] == "en"
    assert payload["caps"] == {
        "findings": 40,
        "inline_findings": 25,
        "summary_chars": 8000,
        "finding_message_chars": 4000,
        "finding_title_chars": 200,
    }
    serialized = str(payload).lower()
    for secret in ("test-only-payload-secret", "webhook-secret", "postgresql+asyncpg"):
        assert secret.lower() not in serialized


def test_task_payload_resolves_auto_language_from_the_pr_text() -> None:
    russian = replace(
        _pr(),
        title="Исправление обработки ошибок",
        body="Провайдер возвращает ошибку без проверки.",
    )
    payload = build_task_payload(
        _settings(REVIEW_LANGUAGE="auto", DEFAULT_REVIEW_LANGUAGE="en"),
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        dry_run=True,
        pr_payload=build_pr_payload(russian),
    )

    assert payload["review_language"] == "ru"


def test_task_payload_keeps_an_explicit_language() -> None:
    payload = build_task_payload(
        _settings(REVIEW_LANGUAGE="ru"),
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        dry_run=True,
        pr_payload=build_pr_payload(_pr()),
    )

    assert payload["review_language"] == "ru"


def test_task_payload_carries_configured_caps() -> None:
    payload = build_task_payload(
        _settings(
            MAX_SUMMARY_CHARS="100",
            MAX_FINDING_MESSAGE_CHARS="50",
            MAX_FINDING_TITLE_CHARS="10",
        ),
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        dry_run=True,
        pr_payload=build_pr_payload(_pr()),
    )

    assert payload["caps"] == {
        "findings": 40,
        "inline_findings": 25,
        "summary_chars": 100,
        "finding_message_chars": 50,
        "finding_title_chars": 10,
    }


def test_task_payload_caps_are_clamped_to_the_schema_maxima() -> None:
    # F-1: task.json must advertise exactly what C applies, i.e. the clamped
    # ReviewCaps.from_settings values — never the raw configured numbers.
    payload = build_task_payload(
        _settings(
            MAX_FINDINGS="100",
            MAX_INLINE_FINDINGS="100",
            MAX_SUMMARY_CHARS="99999",
            MAX_FINDING_MESSAGE_CHARS="99999",
            MAX_FINDING_TITLE_CHARS="99999",
        ),
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        dry_run=True,
        pr_payload=build_pr_payload(_pr()),
    )

    assert payload["caps"] == {
        "findings": 40,
        "inline_findings": 25,
        "summary_chars": 8000,
        "finding_message_chars": 4000,
        "finding_title_chars": 200,
    }


def test_task_payload_caps_carry_tightened_numbers() -> None:
    payload = build_task_payload(
        _settings(MAX_FINDINGS="5", MAX_INLINE_FINDINGS="4"),
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        dry_run=True,
        pr_payload=build_pr_payload(_pr()),
    )

    caps = payload["caps"]
    assert isinstance(caps, dict)
    assert caps["findings"] == 5
    assert caps["inline_findings"] == 4


def test_task_payload_caps_keep_the_defaults() -> None:
    payload = build_task_payload(
        _settings(),
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        dry_run=True,
        pr_payload=build_pr_payload(_pr()),
    )

    assert payload["caps"] == {
        "findings": 40,
        "inline_findings": 25,
        "summary_chars": 8000,
        "finding_message_chars": 4000,
        "finding_title_chars": 200,
    }


def test_pr_payload_has_only_the_allowed_subset() -> None:
    payload = build_pr_payload(_pr())

    assert set(payload) == PR_KEYS
    assert payload["base"] == {"ref": "main"}
    assert payload["head"] == {"ref": "feature"}
    assert payload["additions"] == 5
    assert payload["deletions"] == 2
    assert payload["changed_files"] == 3
    assert "test-only-payload-secret" not in str(payload)


def test_comments_payload_is_narrowed() -> None:
    comment = ReviewComment(
        id=7,
        author_login="reviewer",
        body="Please add a test.",
        path="src/app.py",
        line=3,
        side="RIGHT",
        created_at="2026-12-02T00:00:00Z",
        in_reply_to_id=None,
    )

    payload = build_comments_payload([comment])

    assert len(payload) == 1
    assert set(payload[0]) == COMMENT_KEYS
    assert payload[0]["id"] == 7
    assert payload[0]["path"] == "src/app.py"
