from __future__ import annotations

import os
from pathlib import Path

import pytest
from app.config import load_settings
from pydantic import ValidationError

from tests.helpers import clear_settings_env

EXPECTED_DEFAULTS: dict[str, object] = {
    "processing_enabled": True,
    "dry_run": False,
    "allowlist_repos": frozenset({"yandex-takehome"}),
    "github_api_base_url": "https://api.github.com",
    "github_pat": None,
    "github_webhook_secret": None,
    "webhook_path": "/webhooks/github",
    "max_webhook_bytes": 26_214_400,
    "database_url": None,
    "sqlite_path": None,
    "poll_interval_seconds": 60,
    "poll_jitter_seconds": 10,
    "poll_bootstrap_window_minutes": 15,
    "poll_max_prs_per_repo": 100,
    "debounce_seconds": 45,
    "max_runs_per_pr_per_day": 5,
    "run_timeout_seconds": 3600,
    "b_timeout_seconds": 3300,
    "checkout_timeout_seconds": 120,
    "publication_timeout_seconds": 60,
    "max_transient_retries": 2,
    "max_repair_attempts": 1,
    "worker_concurrency": 1,
    "run_root": Path("/var/lib/reviewer/runs"),
    "run_root_host_path": None,
    "lease_seconds": 900,
    "heartbeat_seconds": 30,
    "sweeper_interval_seconds": 300,
    "max_findings": 40,
    "max_inline_findings": 25,
    "max_summary_chars": 8000,
    "max_finding_message_chars": 4000,
    "max_finding_title_chars": 200,
    "review_language": "auto",
    "default_review_language": "en",
    "block_external_urls": True,
    "secret_scan_enabled": True,
    "opencode_version": "2.4.2",
    "opencode_image": "reviewer-b:2.4.2",
    "opencode_config_dir": Path("/opt/reviewer/config"),
    "reviewer_config_host_path": None,
    "b_ca_cert_host_path": None,
    "b_ca_cert_container_path": None,
    "provider_name": "alfagen",
    "provider_base_url": None,
    "provider_api_key": None,
    "provider_model": "VIP-EVC-DeepSeek-V4.1-Flash",
    "b_provider_network": "reviewer-provider",
    "b_cpu_limit": 2.0,
    "b_memory_limit": "2g",
    "b_pids_limit": 256,
    "b_tmpfs_size": "512m",
    "log_retention_days": 30,
    "db_retention_days": 30,
    "delivery_retention_days": 7,
    "debug_artifact_retention_hours": 24,
    "log_format": "json",
    "metrics_port": 9100,
}


@pytest.mark.parametrize(("field_name", "expected"), sorted(EXPECTED_DEFAULTS.items()))
def test_defaults_match_spec(field_name: str, expected: object) -> None:
    settings = load_settings()
    assert getattr(settings, field_name) == expected


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCESSING_ENABLED", "false")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("ALLOWLIST_REPOS", "Owner/Repo, Other/Repo")
    monkeypatch.setenv("MAX_FINDINGS", "7")
    monkeypatch.setenv("MAX_INLINE_FINDINGS", "5")
    monkeypatch.setenv("GITHUB_API_BASE_URL", "https://github.example/api/")
    monkeypatch.setenv("GITHUB_PAT", "test-github-token")
    monkeypatch.setenv("REVIEW_LANGUAGE", "ru")
    monkeypatch.setenv("RUN_ROOT", "/var/lib/reviewer/runs-test")

    settings = load_settings()

    assert settings.processing_enabled is False
    assert settings.dry_run is True
    assert settings.allowlist_repos == frozenset({"owner/repo", "other/repo"})
    assert settings.max_findings == 7
    assert settings.max_inline_findings == 5
    assert settings.github_api_base_url == "https://github.example/api"
    assert settings.github_pat is not None
    assert settings.github_pat.get_secret_value() == "test-github-token"
    assert settings.review_language == "ru"
    assert settings.run_root == Path("/var/lib/reviewer/runs-test")


def test_explicit_mapping_ignores_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWLIST_REPOS", "evil/repo")
    monkeypatch.setenv("GITHUB_PAT", "test-env-token")
    monkeypatch.setenv("MAX_FINDINGS", "9")
    monkeypatch.setenv("MAX_INLINE_FINDINGS", "5")

    settings = load_settings({"DRY_RUN": "true"})

    assert settings.dry_run is True
    assert settings.allowlist_repos == frozenset({"yandex-takehome"})
    assert settings.github_pat is None
    assert settings.max_findings == 40
    assert settings.max_inline_findings == 25


def test_explicit_mapping_ignores_lowercase_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("allowlist_repos", "evil/repo")
    monkeypatch.setenv("github_pat", "test-env-token")

    settings = load_settings({"DRY_RUN": "true"})

    assert settings.allowlist_repos == frozenset({"yandex-takehome"})
    assert settings.github_pat is None


def test_clear_settings_env_removes_case_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("allowlist_repos", "evil/repo")
    monkeypatch.setenv("ALLOWLIST_REPOS", "evil/repo")
    monkeypatch.setenv("github_pat", "test-env-token")

    clear_settings_env(monkeypatch)

    assert "allowlist_repos" not in os.environ
    assert "ALLOWLIST_REPOS" not in os.environ
    assert "github_pat" not in os.environ
    assert load_settings().allowlist_repos == frozenset({"yandex-takehome"})
    assert load_settings().github_pat is None


def test_explicit_mapping_is_case_insensitive() -> None:
    settings = load_settings({"max_findings": "3", "max_inline_findings": "2"})

    assert settings.max_findings == 3


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("yandex-takehome", frozenset({"yandex-takehome"})),
        ("Owner/Repo", frozenset({"owner/repo"})),
        (" Owner/Repo , other/repo ", frozenset({"owner/repo", "other/repo"})),
        ("OWNER/REPO,owner/repo", frozenset({"owner/repo"})),
        ("org/repo-1,org/repo_2", frozenset({"org/repo-1", "org/repo_2"})),
    ],
)
def test_allowlist_parsing(raw: str, expected: frozenset[str]) -> None:
    settings = load_settings({"ALLOWLIST_REPOS": raw})

    assert settings.allowlist_repos == expected


def test_bare_allowlist_entry_is_not_owner_qualified() -> None:
    """T-3 must compare exact lower-case ``repo_full_name`` and fail closed."""
    settings = load_settings()

    assert settings.allowlist_repos == frozenset({"yandex-takehome"})
    assert "owner/yandex-takehome" not in settings.allowlist_repos


@pytest.mark.parametrize(
    "var_name",
    [
        "GITHUB_PAT",
        "GITHUB_WEBHOOK_SECRET",
        "DATABASE_URL",
        "PROVIDER_API_KEY",
        "PROVIDER_BASE_URL",
        "SQLITE_PATH",
    ],
)
def test_blank_optional_values_are_unset(var_name: str) -> None:
    settings = load_settings({var_name: "   "})

    assert getattr(settings, var_name.lower()) is None


def test_dotenv_file_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "ALLOWLIST_REPOS=evil/repo\nGITHUB_PAT=test-env-token\n",
        encoding="utf-8",
    )

    settings = load_settings()

    assert settings.allowlist_repos == frozenset({"yandex-takehome"})
    assert settings.github_pat is None


def test_secrets_are_masked_in_repr_and_json() -> None:
    secret_values = {
        "GITHUB_PAT": "test-github-token",
        "GITHUB_WEBHOOK_SECRET": "test-webhook-secret",
        "DATABASE_URL": "postgresql://reviewer:test-db-password@db:5432/reviewer",
        "PROVIDER_API_KEY": "test-provider-key",
    }
    settings = load_settings(secret_values)

    rendered = repr(settings) + str(settings) + settings.model_dump_json()
    for value in secret_values.values():
        assert value not in rendered


@pytest.mark.parametrize(
    ("var_name", "value", "expected"),
    [
        ("DEBOUNCE_SECONDS", "30", 30),
        ("DEBOUNCE_SECONDS", "60", 60),
        ("MAX_RUNS_PER_PR_PER_DAY", "3", 3),
        ("MAX_RUNS_PER_PR_PER_DAY", "5", 5),
        ("POLL_JITTER_SECONDS", "0", 0),
        ("POLL_JITTER_SECONDS", "10", 10),
    ],
)
def test_documented_ranges_accept_boundaries(var_name: str, value: str, expected: int) -> None:
    settings = load_settings({var_name: value})

    assert getattr(settings, var_name.lower()) == expected


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"MAX_FINDINGS": "0"}, "greater than or equal to 1"),
        ({"MAX_FINDINGS": "many"}, "valid integer"),
        ({"PROCESSING_ENABLED": "maybe"}, "valid boolean"),
        ({"REVIEW_LANGUAGE": "de"}, "Input should be 'auto', 'ru' or 'en'"),
        ({"DEFAULT_REVIEW_LANGUAGE": "auto"}, "Input should be 'en' or 'ru'"),
        ({"ALLOWLIST_REPOS": ""}, "at least one"),
        ({"ALLOWLIST_REPOS": "   "}, "at least one"),
        ({"ALLOWLIST_REPOS": "*"}, "invalid entries"),
        ({"ALLOWLIST_REPOS": "owner/name/extra"}, "invalid entries"),
        ({"ALLOWLIST_REPOS": "owner name/repo"}, "invalid entries"),
        ({"ALLOWLIST_REPOS": "owner/*"}, "invalid entries"),
        ({"GITHUB_API_BASE_URL": "ftp://api.github.com"}, "absolute http"),
        ({"GITHUB_API_BASE_URL": "not-a-url"}, "absolute http"),
        ({"WEBHOOK_PATH": "hooks/github"}, "absolute non-root path"),
        ({"WEBHOOK_PATH": "/"}, "absolute non-root path"),
        ({"B_MEMORY_LIMIT": "2 GiB"}, "size limits"),
        ({"B_TMPFS_SIZE": "big"}, "size limits"),
        ({"B_CPU_LIMIT": "0"}, "greater than 0"),
        ({"B_PIDS_LIMIT": "0"}, "greater than or equal to 1"),
        ({"MAX_WEBHOOK_BYTES": "0"}, "greater than or equal to 1"),
        ({"DEBOUNCE_SECONDS": "29"}, "greater than or equal to 30"),
        ({"DEBOUNCE_SECONDS": "61"}, "less than or equal to 60"),
        ({"MAX_RUNS_PER_PR_PER_DAY": "2"}, "greater than or equal to 3"),
        ({"MAX_RUNS_PER_PR_PER_DAY": "6"}, "less than or equal to 5"),
        ({"POLL_JITTER_SECONDS": "11"}, "less than or equal to 10"),
        ({"B_TIMEOUT_SECONDS": "3600"}, "lower than RUN_TIMEOUT_SECONDS"),
        ({"HEARTBEAT_SECONDS": "900"}, "lower than LEASE_SECONDS"),
        ({"SWEEPER_INTERVAL_SECONDS": "29"}, "greater than or equal to 30"),
        ({"MAX_INLINE_FINDINGS": "41"}, "must not exceed MAX_FINDINGS"),
        ({"OPENCODE_VERSION": "latest"}, "pinned semantic version"),
        ({"OPENCODE_IMAGE": "   "}, "must not be empty"),
        ({"OPENCODE_IMAGE": "reviewer-b"}, "explicit tag or digest"),
        ({"OPENCODE_IMAGE": "reviewer-b:latest"}, "pinned tag or digest"),
        ({"OPENCODE_IMAGE": "reviewer-b@sha256:abc"}, "sha256"),
        ({"B_PROVIDER_NETWORK": "host"}, "dedicated provider network"),
        ({"B_PROVIDER_NETWORK": "reviewer_default"}, "dedicated provider network"),
        ({"B_PROVIDER_NETWORK": "bad network"}, "valid Docker network name"),
        ({"PROVIDER_BASE_URL": "not-a-url"}, "absolute http"),
        ({"PROVIDER_BASE_URL": "ftp://x"}, "absolute http"),
        ({"PROVIDER_NAME": "bad name"}, "plain identifier"),
        ({"PROVIDER_NAME": "bad/name"}, "plain identifier"),
        ({"PROVIDER_MODEL": "bad model"}, "plain model name"),
        ({"OPENCODE_CONFIG_DIR": "relative/config"}, "absolute path"),
    ],
)
def test_invalid_config_fails_fast(env: dict[str, str], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        load_settings(env)


def test_host_paths_default_to_container_paths() -> None:
    settings = load_settings({})

    assert settings.run_root_host_path is None
    assert settings.reviewer_config_host_path is None
    assert settings.effective_run_root_host_path == settings.run_root
    assert settings.effective_reviewer_config_host_path == settings.opencode_config_dir


def test_host_paths_override_for_docker_bind_mounts() -> None:
    settings = load_settings(
        {
            "RUN_ROOT": "/var/lib/reviewer/runs",
            "RUN_ROOT_HOST_PATH": "/srv/reviewer/runs",
            "OPENCODE_CONFIG_DIR": "/opt/reviewer/config",
            "REVIEWER_CONFIG_HOST_PATH": "/srv/reviewer/agent",
        }
    )

    assert settings.effective_run_root_host_path == Path("/srv/reviewer/runs")
    assert settings.effective_reviewer_config_host_path == Path("/srv/reviewer/agent")


@pytest.mark.parametrize("field", ["RUN_ROOT_HOST_PATH", "REVIEWER_CONFIG_HOST_PATH"])
def test_host_paths_must_be_absolute(field: str) -> None:
    with pytest.raises(ValidationError, match="absolute"):
        load_settings({field: "relative/path"})


@pytest.mark.parametrize(
    "field",
    [
        "RUN_ROOT_HOST_PATH",
        "REVIEWER_CONFIG_HOST_PATH",
        "B_CA_CERT_HOST_PATH",
        "B_CA_CERT_CONTAINER_PATH",
    ],
)
def test_blank_host_paths_are_unset(field: str) -> None:
    settings = load_settings({field: "   "})

    assert getattr(settings, field.lower()) is None


def test_ca_cert_host_path_is_absolute_and_not_required_to_exist(tmp_path: Path) -> None:
    # Loading settings must not touch the filesystem: the runner preflight
    # owns existence/readability checks (D-111).
    missing = tmp_path / "does-not-exist" / "ca.pem"

    settings = load_settings({"B_CA_CERT_HOST_PATH": str(missing)})

    assert settings.b_ca_cert_host_path == missing
    assert not missing.exists()


def test_ca_cert_host_path_must_be_absolute() -> None:
    with pytest.raises(ValidationError, match="absolute"):
        load_settings({"B_CA_CERT_HOST_PATH": "certs/ca.pem"})


def test_ca_cert_container_path_is_absolute_and_not_required_to_exist(tmp_path: Path) -> None:
    missing = tmp_path / "inside-worker" / "ca.pem"

    settings = load_settings({"B_CA_CERT_CONTAINER_PATH": str(missing)})

    assert settings.b_ca_cert_container_path == missing
    assert not missing.exists()


def test_ca_cert_container_path_must_be_absolute() -> None:
    with pytest.raises(ValidationError, match="absolute"):
        load_settings({"B_CA_CERT_CONTAINER_PATH": "ca/ca.pem"})


def test_effective_ca_cert_container_path_defaults_to_host_path() -> None:
    # Local non-Compose runs see the same file at the host path.
    host = Path("/srv/reviewer/secrets/alfa-ca.pem")

    settings = load_settings({"B_CA_CERT_HOST_PATH": str(host)})

    assert settings.effective_b_ca_cert_container_path == host


def test_effective_ca_cert_container_path_prefers_container_path() -> None:
    settings = load_settings(
        {
            "B_CA_CERT_HOST_PATH": "/srv/reviewer/secrets/alfa-ca.pem",
            "B_CA_CERT_CONTAINER_PATH": "/opt/reviewer/ca/ca.pem",
        }
    )

    assert settings.effective_b_ca_cert_container_path == Path("/opt/reviewer/ca/ca.pem")


def test_effective_ca_cert_container_path_is_none_without_ca() -> None:
    settings = load_settings({})

    assert settings.b_ca_cert_host_path is None
    assert settings.b_ca_cert_container_path is None
    assert settings.effective_b_ca_cert_container_path is None


# --- provider abstraction (D-163) -------------------------------------------


def test_opencode_model_is_derived_from_provider_name_and_model() -> None:
    settings = load_settings(
        {
            "PROVIDER_NAME": "acme",
            "PROVIDER_MODEL": "acme-chat-9",
            "PROVIDER_BASE_URL": "https://acme.example.invalid/v1",
            "PROVIDER_API_KEY": "test-only",
        }
    )

    assert settings.provider_name == "acme"
    assert settings.opencode_model == "acme/acme-chat-9"
    assert settings.provider_configured is True


def test_default_opencode_model_keeps_the_alfagen_reference() -> None:
    settings = load_settings({})

    assert settings.provider_name == "alfagen"
    assert settings.provider_model == "VIP-EVC-DeepSeek-V4.1-Flash"
    assert settings.opencode_model == "alfagen/VIP-EVC-DeepSeek-V4.1-Flash"


def test_legacy_alfagen_env_is_no_longer_read_as_a_provider_alias() -> None:
    """D-163 full migration: only PROVIDER_* is read; ALFAGEN_* is ignored."""
    settings = load_settings(
        {
            "ALFAGEN_BASE_URL": "https://legacy.example.invalid/v1",
            "ALFAGEN_API_KEY": "legacy-key",
        }
    )

    assert settings.provider_base_url is None
    assert settings.provider_api_key is None
    assert settings.provider_configured is False
    assert not hasattr(settings, "alfagen_base_url")
    assert not hasattr(settings, "alfagen_api_key")


def test_provider_configured_requires_both_url_and_key() -> None:
    url_only = load_settings({"PROVIDER_BASE_URL": "https://acme.example.invalid/v1"})
    key_only = load_settings({"PROVIDER_API_KEY": "test-only"})
    blank_key = load_settings(
        {
            "PROVIDER_BASE_URL": "https://acme.example.invalid/v1",
            "PROVIDER_API_KEY": "   ",
        }
    )

    assert url_only.provider_configured is False
    assert key_only.provider_configured is False
    assert blank_key.provider_configured is False
