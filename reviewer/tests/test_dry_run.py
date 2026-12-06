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
