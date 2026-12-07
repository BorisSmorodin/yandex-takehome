from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from app.config import Settings

REVIEWER_ROOT = Path(__file__).resolve().parents[1]
THIS_FILE = Path(__file__).resolve()
CONTAINERS_ENV_EXAMPLE = REVIEWER_ROOT / "containers" / ".env.example"
SECRET_ENV_NAMES = {
    "GITHUB_PAT",
    "GITHUB_WEBHOOK_SECRET",
    "DATABASE_URL",
    "PROVIDER_API_KEY",
}
EXCLUDED_DIRS = {
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    # Runtime checkout/artifact trees (RUN_ROOT). They contain copies of the
    # target repository, including this project's own docs with regex markers
    # like ``ghp_`` used by the secret scanner itself, so scanning them is both
    # meaningless and flaky: the tree exists only while a run is in flight.
    "runs",
    "artifacts",
    "dry-run-artifacts",
}
TEXT_SUFFIXES = {
    ".py",
    ".toml",
    ".md",
    ".json",
    ".jsonc",
    ".yaml",
    ".yml",
    ".txt",
    ".sh",
    ".cfg",
    ".ini",
    ".mako",
    ".sql",
    ".example",
}
TEXT_NAMES = {"Dockerfile", ".dockerignore"}
TOKEN_MARKERS = (
    "gh" + "p_",
    "github_" + "pat_",
    "s" + "k-",
    "-----BEGIN " + "PRIVATE KEY-----",
)


def _is_excluded(path: Path) -> bool:
    return bool(EXCLUDED_DIRS.intersection(path.parts))


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def _parse_env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        values[key] = value
    return values


def _is_text_source(path: Path) -> bool:
    return path.suffix in TEXT_SUFFIXES or path.name in TEXT_NAMES


def test_env_files_are_gitignored_and_untracked() -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed; .env ignore check skipped")

    repo_root_result = _git("rev-parse", "--show-toplevel", cwd=REVIEWER_ROOT)
    assert repo_root_result.returncode == 0, repo_root_result.stderr
    repo_root = Path(repo_root_result.stdout.strip())

    # A developer may create these files from README. They must stay local:
    # ignored by git and never tracked. Check the paths even if absent.
    candidates = {REVIEWER_ROOT / ".env", REVIEWER_ROOT / "containers" / ".env"}
    candidates.update(
        path for path in REVIEWER_ROOT.rglob(".env") if path.is_file() and not _is_excluded(path)
    )

    for path in sorted(candidates):
        relative = path.relative_to(repo_root)
        ignored = _git("check-ignore", "-q", "--", str(relative), cwd=repo_root)
        assert ignored.returncode == 0, f"{relative} must be gitignored"
        tracked = _git("ls-files", "--error-unmatch", "--", str(relative), cwd=repo_root)
        assert tracked.returncode != 0, f"{relative} must not be tracked by git"


def test_env_example_lists_every_setting_and_has_no_secret_values() -> None:
    values = _parse_env_values(REVIEWER_ROOT / ".env.example")

    expected_keys = {field_name.upper() for field_name in Settings.model_fields}
    assert set(values) == expected_keys
    for name in SECRET_ENV_NAMES:
        assert values[name] == ""


def test_containers_env_example_has_no_secret_values() -> None:
    values = _parse_env_values(CONTAINERS_ENV_EXAMPLE)

    assert values["POSTGRES_USER"] == "reviewer"
    assert values["POSTGRES_PASSWORD"] == ""
    assert values["POSTGRES_DB"] == "reviewer"
    assert values["ALLOWLIST_REPOS"] == "borissmorodin/yandex-takehome"


def test_no_obvious_token_markers_in_reviewer_sources() -> None:
    offenders: list[str] = []
    for path in REVIEWER_ROOT.rglob("*"):
        if not path.is_file() or path.resolve() == THIS_FILE:
            continue
        if _is_excluded(path) or path.name == "uv.lock" or not _is_text_source(path):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in TOKEN_MARKERS:
            if marker in text:
                offenders.append(f"{path.relative_to(REVIEWER_ROOT)}: {marker}")

    assert offenders == []
