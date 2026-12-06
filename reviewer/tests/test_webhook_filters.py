from __future__ import annotations

from typing import Any

import pytest
from app.webhook_payload import (
    IgnoreReason,
    WebhookPayload,
    evaluate_pull_request,
    repo_in_allowlist,
)

from tests.webhook_fixtures import REPO_FULL_NAME, make_pull_request_payload


def _payload(**overrides: Any) -> WebhookPayload:
    return WebhookPayload.model_validate(make_pull_request_payload(**overrides))


def _allowlist(*entries: str) -> frozenset[str]:
    return frozenset(entry.lower() for entry in entries)


@pytest.mark.parametrize(
    ("repo", "allowlist", "expected"),
    [
        (REPO_FULL_NAME, _allowlist(REPO_FULL_NAME), True),
        ("BorisSmorodin/Yandex-Takehome", _allowlist(REPO_FULL_NAME), True),
        ("borissmorodin/other-repo", _allowlist(REPO_FULL_NAME), False),
        (REPO_FULL_NAME, _allowlist("yandex-takehome"), False),
        ("yandex-takehome", _allowlist("yandex-takehome"), False),
        (REPO_FULL_NAME, _allowlist("other/repo", REPO_FULL_NAME), True),
        ("a/b/c", _allowlist("a/b/c"), False),
    ],
)
def test_repo_allowlist_is_exact_and_fail_closed(
    repo: str,
    allowlist: frozenset[str],
    expected: bool,
) -> None:
    assert repo_in_allowlist(repo, allowlist) is expected


def test_bare_allowlist_entry_never_matches_full_repository_name() -> None:
    """Q-T1-1: the spec default ``yandex-takehome`` must not widen the scope."""
    assert repo_in_allowlist(REPO_FULL_NAME, frozenset({"yandex-takehome"})) is False
    assert repo_in_allowlist(REPO_FULL_NAME, frozenset({"yandex-takehome/anything"})) is False


def test_same_repo_open_non_draft_human_pr_is_accepted() -> None:
    result = evaluate_pull_request(_payload(), _allowlist(REPO_FULL_NAME))

    assert result.is_accepted
    assert result.accepted is not None
    assert result.accepted.repo_full_name == REPO_FULL_NAME
    assert result.accepted.pr_number == 42
    assert result.accepted.head_sha == "a" * 40
    assert result.accepted.action.value == "opened"


def test_pat_owner_author_is_allowed_for_comment_review() -> None:
    result = evaluate_pull_request(
        _payload(author_login="borissmorodin", author_type="User"),
        _allowlist(REPO_FULL_NAME),
    )

    assert result.is_accepted


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"repo_full_name": "other/repo"}, IgnoreReason.REPO_NOT_ALLOWLISTED),
        ({"include_head_repo": False}, IgnoreReason.HEAD_REPO_MISSING),
        ({"include_base_repo": False}, IgnoreReason.BASE_REPO_MISSING),
        ({"head_repo_full_name": "fork/yandex-takehome"}, IgnoreReason.FORK),
        ({"head_repo_id": 999}, IgnoreReason.FORK),
        ({"repository_id": 999}, IgnoreReason.FORK),
        ({"repository_id": None}, IgnoreReason.REPO_ID_MISSING),
        ({"head_repo_id": None}, IgnoreReason.REPO_ID_MISSING),
        ({"base_repo_id": None}, IgnoreReason.REPO_ID_MISSING),
        ({"base_repo_full_name": "other/yandex-takehome"}, IgnoreReason.FORK),
        ({"state": "closed"}, IgnoreReason.NOT_OPEN),
        ({"merged": True}, IgnoreReason.MERGED),
        ({"include_user": False}, IgnoreReason.AUTHOR_UNKNOWN),
        ({"author_type": "Bot"}, IgnoreReason.BOT_AUTHOR),
        ({"author_login": "dependabot[bot]", "author_type": "User"}, IgnoreReason.BOT_AUTHOR),
        ({"author_login": "renovate[BOT]", "author_type": "User"}, IgnoreReason.BOT_AUTHOR),
    ],
)
def test_pull_request_filters_ignore(
    overrides: dict[str, Any],
    reason: IgnoreReason,
) -> None:
    result = evaluate_pull_request(
        _payload(**overrides),
        _allowlist(REPO_FULL_NAME),
    )

    assert not result.is_accepted
    assert result.reason is reason


def test_unsupported_action_is_fail_closed_for_direct_callers() -> None:
    result = evaluate_pull_request(
        _payload(action="edited"),
        _allowlist(REPO_FULL_NAME),
    )

    assert result.reason is IgnoreReason.ACTION_NOT_SUPPORTED


def test_missing_draft_or_merged_is_fail_closed() -> None:
    missing_draft = make_pull_request_payload()
    missing_draft["pull_request"].pop("draft")
    result = evaluate_pull_request(
        WebhookPayload.model_validate(missing_draft),
        _allowlist(REPO_FULL_NAME),
    )
    assert result.reason is IgnoreReason.STATE_UNKNOWN

    missing_merged = make_pull_request_payload()
    missing_merged["pull_request"].pop("merged")
    result = evaluate_pull_request(
        WebhookPayload.model_validate(missing_merged),
        _allowlist(REPO_FULL_NAME),
    )
    assert result.reason is IgnoreReason.STATE_UNKNOWN


def test_draft_is_ignored_except_for_ready_for_review() -> None:
    draft_opened = evaluate_pull_request(
        _payload(action="opened", draft=True),
        _allowlist(REPO_FULL_NAME),
    )
    assert draft_opened.reason is IgnoreReason.DRAFT

    ready = evaluate_pull_request(
        _payload(action="ready_for_review", draft=True),
        _allowlist(REPO_FULL_NAME),
    )
    assert ready.is_accepted

    non_draft_ready = evaluate_pull_request(
        _payload(action="ready_for_review", draft=False),
        _allowlist(REPO_FULL_NAME),
    )
    assert non_draft_ready.is_accepted


def test_repository_name_mismatch_with_base_is_ignored() -> None:
    payload = _payload()
    payload.repository.full_name = "other/yandex-takehome"

    result = evaluate_pull_request(
        payload,
        _allowlist(REPO_FULL_NAME, "other/yandex-takehome"),
    )

    assert result.reason is IgnoreReason.REPO_MISMATCH


def test_top_level_and_nested_pr_number_must_match() -> None:
    data = make_pull_request_payload()
    data["number"] = 43

    with pytest.raises(ValueError, match="numbers differ"):
        WebhookPayload.model_validate(data)


def test_missing_pr_number_is_rejected() -> None:
    data = make_pull_request_payload()
    data.pop("number")
    data["pull_request"].pop("number")

    with pytest.raises(ValueError, match="PR number is missing"):
        WebhookPayload.model_validate(data)


def test_base_sha_is_not_required_by_the_spec_subset() -> None:
    data = make_pull_request_payload()
    data["pull_request"]["base"].pop("sha")

    payload = WebhookPayload.model_validate(data)
    result = evaluate_pull_request(payload, _allowlist(REPO_FULL_NAME))

    assert result.is_accepted


def test_head_sha_must_be_40_hex() -> None:
    data = make_pull_request_payload(head_sha="not-a-sha")

    with pytest.raises(ValueError, match="String should match pattern"):
        WebhookPayload.model_validate(data)
