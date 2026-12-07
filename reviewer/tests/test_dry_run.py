from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from app.config import Settings, load_settings
from app.dry_run import DryRunOptions, DryRunReport, create_fixture_repo, main, run_dry_run
from app.worker import ExecutionStatus

from tests.review_helpers import REPO, valid_payload

TEST_PAT = "test-only-dry-run-pat-value"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "readability"


def _settings(tmp_path: Path) -> Settings:
    return load_settings(
        {
            "ALLOWLIST_REPOS": "dry-run/local",
            "RUN_ROOT": str(tmp_path / "runs"),
            "DRY_RUN": "true",
        }
    )


def _options(tmp_path: Path, **overrides: Any) -> DryRunOptions:
    return DryRunOptions(artifact_dir=tmp_path / "artifacts", **overrides)


def _run(options: DryRunOptions, settings: Settings) -> DryRunReport:
    return asyncio.run(run_dry_run(options, settings=settings))


def test_fixture_dry_run_writes_artifact_without_github(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    report = _run(_options(tmp_path), settings)

    assert report.result.status is ExecutionStatus.SKIPPED
    assert report.result.reason == "dry_run"
    assert report.result.review_id is None
    assert report.artifact is not None
    assert report.artifact.name == "review_result.json"
    payload = json.loads(report.artifact.read_text(encoding="utf-8"))
    assert payload["dry_run"] is True
    assert payload["repo"] == "dry-run/local"
    assert payload["pr_number"] == 1
    assert len(payload["head_sha"]) == 40
    assert payload["review"]["review_complete"] is True
    assert payload["validation"]["ok"] is True
    assert payload["validation"]["kept_findings"] == 1
    assert payload["output_safety"]["blocked"] is False
    assert report.artifact.stat().st_mode & 0o777 == 0o600
    assert not report.run_dir.exists()


def test_existing_repository_and_explicit_shas(tmp_path: Path) -> None:
    fixture = asyncio.run(create_fixture_repo(tmp_path / "fixture-source"))
    settings = _settings(tmp_path)

    report = _run(
        _options(
            tmp_path,
            repo=fixture.bare_dir,
            base_sha=fixture.base_sha,
            head_sha=fixture.head_sha,
        ),
        settings,
    )

    assert report.result.status is ExecutionStatus.SKIPPED
    assert report.artifact is not None
    payload = json.loads(report.artifact.read_text(encoding="utf-8"))
    assert payload["head_sha"] == fixture.head_sha
    assert payload["review"]["head_sha"] == fixture.head_sha
    assert report.run_dir.exists() is False


def test_invalid_final_text_fails_without_artifact(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    final_text = tmp_path / "invalid.txt"
    final_text.write_text("no review block here", encoding="utf-8")

    report = _run(_options(tmp_path, final_text=final_text), settings)

    assert report.result.status is ExecutionStatus.FAILED
    assert report.result.reason == "review_json_missing"
    assert report.artifact is None
    assert report.result.repair_attempted is True


def test_secret_in_final_text_is_not_written_to_artifact(tmp_path: Path) -> None:
    settings = load_settings(
        {
            "ALLOWLIST_REPOS": "dry-run/local",
            "RUN_ROOT": str(tmp_path / "runs"),
            "DRY_RUN": "true",
            "GITHUB_PAT": TEST_PAT,
        }
    )
    payload = valid_payload()
    payload["repo"] = REPO
    payload["pr_number"] = 1
    fixture = asyncio.run(create_fixture_repo(tmp_path / "fixture-source"))
    payload["head_sha"] = fixture.head_sha
    payload["summary"] = f"Leaked credential {TEST_PAT} in summary"
    final_text = tmp_path / "secret.txt"
    final_text.write_text(
        f"BEGIN_REVIEW_JSON\n{json.dumps(payload)}\nEND_REVIEW_JSON",
        encoding="utf-8",
    )

    report = _run(
        _options(
            tmp_path,
            final_text=final_text,
            repo_name=REPO,
            repo=fixture.bare_dir,
            base_sha=fixture.base_sha,
            head_sha=fixture.head_sha,
        ),
        settings,
    )

    assert report.result.status is ExecutionStatus.SKIPPED
    assert report.artifact is not None
    artifact_text = report.artifact.read_text(encoding="utf-8")
    assert TEST_PAT not in artifact_text
    artifact = json.loads(artifact_text)
    assert artifact["output_safety"]["blocked"] is True
    assert "hard_secret" in artifact["output_safety"]["reasons"]
    assert artifact["review"]["summary"] is None


def test_keep_run_dir_preserves_fixture_checkout(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    report = _run(_options(tmp_path, keep_run_dir=True), settings)

    assert report.artifact is not None
    assert report.run_dir.is_dir()
    assert (report.run_dir / "input" / "task.json").is_file()


def test_cli_main_runs_the_fixture_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUN_ROOT", str(tmp_path / "runs"))
    artifact_dir = tmp_path / "cli-artifacts"

    exit_code = main(["--artifact-dir", str(artifact_dir)])

    assert exit_code == 0
    assert list(artifact_dir.glob("*/review_result.json"))


def test_auto_language_uses_the_synthetic_pr_text(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    report = _run(
        _options(
            tmp_path,
            keep_run_dir=True,
            pr_title="Исправление обработки ошибок",
            pr_body="Провайдер возвращает ошибку без проверки.",
        ),
        settings,
    )

    task = json.loads((report.run_dir / "input" / "task.json").read_text(encoding="utf-8"))
    pr = json.loads((report.run_dir / "input" / "pr.json").read_text(encoding="utf-8"))

    assert task["review_language"] == "ru"
    assert pr["title"].startswith("Исправление")


def test_auto_language_defaults_to_english_for_the_default_fixture(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    report = _run(_options(tmp_path, keep_run_dir=True), settings)

    task = json.loads((report.run_dir / "input" / "task.json").read_text(encoding="utf-8"))

    assert task["review_language"] == "en"


def test_configured_text_caps_reach_task_json(tmp_path: Path) -> None:
    settings = load_settings(
        {
            "ALLOWLIST_REPOS": "dry-run/local",
            "RUN_ROOT": str(tmp_path / "runs"),
            "DRY_RUN": "true",
            "MAX_SUMMARY_CHARS": "123",
            "MAX_FINDING_MESSAGE_CHARS": "45",
            "MAX_FINDING_TITLE_CHARS": "6",
        }
    )
    report = _run(_options(tmp_path, keep_run_dir=True), settings)

    task = json.loads((report.run_dir / "input" / "task.json").read_text(encoding="utf-8"))

    assert task["caps"]["summary_chars"] == 123
    assert task["caps"]["finding_message_chars"] == 45
    assert task["caps"]["finding_title_chars"] == 6


def test_configured_text_caps_reject_a_long_fixture_review(tmp_path: Path) -> None:
    settings = load_settings(
        {
            "ALLOWLIST_REPOS": "dry-run/local",
            "RUN_ROOT": str(tmp_path / "runs"),
            "DRY_RUN": "true",
            "MAX_SUMMARY_CHARS": "10",
        }
    )
    final_text = tmp_path / "long.txt"
    final_text.write_text(
        (
            "BEGIN_REVIEW_JSON\n"
            '{"schema_version": "1.0", "purpose": "review", "repo": "dry-run/local", '
            '"pr_number": 1, "head_sha": "__HEAD_SHA__", "event": "COMMENT", '
            '"summary": "This summary is definitely longer than ten characters.", '
            '"review_complete": true, "incomplete_reason": null, '
            '"suspected_injection": false, "findings": []}\n'
            "END_REVIEW_JSON\n"
        ),
        encoding="utf-8",
    )

    report = _run(_options(tmp_path, final_text=final_text), settings)

    assert report.result.status is ExecutionStatus.FAILED
    assert report.result.reason == "review_schema_invalid"
    assert report.artifact is None
    assert report.result.repair_attempted is True


@pytest.mark.parametrize(
    "fixture_name",
    ["ru_review.txt", "en_review.txt", "empty_review.txt"],
)
def test_readability_fixtures_pass_validation(tmp_path: Path, fixture_name: str) -> None:
    fixture = asyncio.run(create_fixture_repo(tmp_path / "fixture-source"))
    source = FIXTURE_DIR / fixture_name
    final_text = tmp_path / fixture_name
    final_text.write_text(
        source.read_text(encoding="utf-8").replace("__HEAD_SHA__", fixture.head_sha),
        encoding="utf-8",
    )
    settings = _settings(tmp_path)

    report = _run(
        _options(
            tmp_path,
            final_text=final_text,
            repo=fixture.bare_dir,
            base_sha=fixture.base_sha,
            head_sha=fixture.head_sha,
        ),
        settings,
    )

    assert report.result.status is ExecutionStatus.SKIPPED
    assert report.artifact is not None
    payload = json.loads(report.artifact.read_text(encoding="utf-8"))
    assert payload["validation"]["ok"] is True
    expected_findings = 0 if fixture_name == "empty_review.txt" else 1
    assert payload["validation"]["kept_findings"] == expected_findings
    assert payload["output_safety"]["blocked"] is False


def test_inline_limit_fixture_keeps_the_highest_severity_findings(tmp_path: Path) -> None:
    fixture = asyncio.run(create_fixture_repo(tmp_path / "fixture-source"))
    source = FIXTURE_DIR / "inline_limit.txt"
    final_text = tmp_path / "inline_limit.txt"
    final_text.write_text(
        source.read_text(encoding="utf-8").replace("__HEAD_SHA__", fixture.head_sha),
        encoding="utf-8",
    )
    settings = load_settings(
        {
            "ALLOWLIST_REPOS": "dry-run/local",
            "RUN_ROOT": str(tmp_path / "runs"),
            "DRY_RUN": "true",
            "MAX_FINDINGS": "3",
            "MAX_INLINE_FINDINGS": "2",
        }
    )

    report = _run(
        _options(
            tmp_path,
            final_text=final_text,
            repo=fixture.bare_dir,
            base_sha=fixture.base_sha,
            head_sha=fixture.head_sha,
        ),
        settings,
    )

    assert report.artifact is not None
    payload = json.loads(report.artifact.read_text(encoding="utf-8"))
    validation = payload["validation"]
    assert validation["received_findings"] == 3
    assert validation["kept_findings"] == 2
    assert validation["dropped_by_inline_cap"] == 1
    assert payload["review"]["incomplete_reason"] == "inline_limit"
    assert [finding["severity"] for finding in payload["review"]["findings"]] == [
        "major",
        "minor",
    ]


def test_many_findings_fixture_is_truncated_by_the_inline_cap(tmp_path: Path) -> None:
    fixture = asyncio.run(create_fixture_repo(tmp_path / "fixture-source"))
    source = FIXTURE_DIR / "many_findings.txt"
    final_text = tmp_path / "many_findings.txt"
    final_text.write_text(
        source.read_text(encoding="utf-8").replace("__HEAD_SHA__", fixture.head_sha),
        encoding="utf-8",
    )
    settings = load_settings(
        {
            "ALLOWLIST_REPOS": "dry-run/local",
            "RUN_ROOT": str(tmp_path / "runs"),
            "DRY_RUN": "true",
            "MAX_FINDINGS": "4",
            "MAX_INLINE_FINDINGS": "2",
        }
    )

    report = _run(
        _options(
            tmp_path,
            final_text=final_text,
            repo=fixture.bare_dir,
            base_sha=fixture.base_sha,
            head_sha=fixture.head_sha,
        ),
        settings,
    )

    assert report.artifact is not None
    payload = json.loads(report.artifact.read_text(encoding="utf-8"))
    validation = payload["validation"]
    assert validation["received_findings"] == 5
    assert validation["kept_findings"] == 2
    assert validation["dropped_by_findings_cap"] == 1
    assert validation["dropped_by_inline_cap"] == 2
    assert payload["review"]["incomplete_reason"] == "findings_truncated"
    assert payload["review"]["review_complete"] is False
