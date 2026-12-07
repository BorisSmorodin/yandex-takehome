"""Typed application configuration loaded from environment variables.

The contract is defined by ``docs/04-spec/spec.md`` §14. The loader does not
read ``.env`` files implicitly: values must come from the process environment
(Compose ``env_file``/``environment``, a secret store or shell exports).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

__all__ = ["Settings", "load_settings"]

# Spec §14 declares allowlist entries as ``owner/name`` but its own default is
# the bare repository name ``yandex-takehome``. T-1 accepts both shapes and
# normalizes them; T-3 must compare the exact lower-case ``repo_full_name`` and
# must not add repo-name-only matching. A bare entry therefore never equals a
# full ``owner/name`` and fails closed instead of widening the allowlist.
_ALLOWLIST_ENTRY_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?$")
_DOCKER_SIZE_RE = re.compile(r"^[1-9][0-9]*[kmg]b?$")
_DOCKER_NETWORK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_OPENCODE_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Provider identifiers are interpolated into the OpenCode model reference
# (``{provider}/{model}``) and into the ``providers``/``models`` config keys.
# Keep them to plain identifiers: no ``/``, braces, whitespace or JSON syntax.
_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_PROVIDER_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
# A provider bridge must never be the Docker default bridge or a Compose
# control-network name: B has no business reaching C/PostgreSQL.
_FORBIDDEN_PROVIDER_NETWORKS = frozenset({"bridge", "host", "none"})


def _blank_to_none(value: object) -> object:
    """Treat empty or whitespace-only values as "not configured"."""
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, SecretStr) and not value.get_secret_value().strip():
        return None
    return value


class Settings(BaseSettings):
    """Runtime configuration for C components.

    Secrets are optional at load time because different processes need
    different subsets. Each component must validate the secrets it requires
    during startup (T-2+).
    """

    model_config = SettingsConfigDict(
        env_file=None,
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        validate_default=True,
    )

    # Feature switches.
    processing_enabled: bool = True
    dry_run: bool = False

    # Repository scope.
    allowlist_repos: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset({"yandex-takehome"}),
    )

    # GitHub API.
    github_api_base_url: str = "https://api.github.com"
    github_pat: SecretStr | None = None
    github_webhook_secret: SecretStr | None = None
    webhook_path: str = "/webhooks/github"
    max_webhook_bytes: int = Field(default=26_214_400, ge=1)

    # State storage.
    database_url: SecretStr | None = None
    sqlite_path: Path | None = None

    # Polling.
    poll_interval_seconds: int = Field(default=60, ge=1)
    poll_jitter_seconds: int = Field(default=10, ge=0, le=10)
    poll_bootstrap_window_minutes: int = Field(default=15, ge=1)
    poll_max_prs_per_repo: int = Field(default=100, ge=1)

    # Job policy (spec §2.4 ranges).
    debounce_seconds: int = Field(default=45, ge=30, le=60)
    max_runs_per_pr_per_day: int = Field(default=5, ge=3, le=5)

    # Timeouts and retries.
    run_timeout_seconds: int = Field(default=3600, ge=1)
    b_timeout_seconds: int = Field(default=3300, ge=1)
    checkout_timeout_seconds: int = Field(default=120, ge=1)
    publication_timeout_seconds: int = Field(default=60, ge=1)
    max_transient_retries: int = Field(default=2, ge=0)
    max_repair_attempts: int = Field(default=1, ge=0)

    # Worker and leases.
    worker_concurrency: int = Field(default=1, ge=1)
    run_root: Path = Path("/var/lib/reviewer/runs")
    # Host-visible path for the same directory. Docker daemon resolves bind
    # mount sources on the host, not inside the worker container (F-1).
    # Empty means "same as RUN_ROOT" for local/non-Compose runs.
    run_root_host_path: Path | None = None
    lease_seconds: int = Field(default=900, ge=1)
    heartbeat_seconds: int = Field(default=30, ge=1)
    # Periodic sweeper interval (D-132). Startup recovery still runs once.
    sweeper_interval_seconds: int = Field(default=300, ge=30)

    # Review output caps.
    max_findings: int = Field(default=40, ge=1)
    max_inline_findings: int = Field(default=25, ge=0)
    max_summary_chars: int = Field(default=8000, ge=1)
    max_finding_message_chars: int = Field(default=4000, ge=1)
    max_finding_title_chars: int = Field(default=200, ge=1)

    # Review language.
    review_language: Literal["auto", "ru", "en"] = "auto"
    default_review_language: Literal["en", "ru"] = "en"

    # Output policy.
    block_external_urls: bool = True
    secret_scan_enabled: bool = True

    # OpenCode and B container.
    opencode_version: str = "2.4.2"
    # Built B image; the base OpenCode digest is pinned in containers/Dockerfile.b.
    # The default is the pinned tag produced by that Dockerfile. A local build
    # may use OPENCODE_IMAGE=reviewer-b:local explicitly.
    opencode_image: str = "reviewer-b:2.4.2"
    opencode_config_dir: Path = Path("/opt/reviewer/config")
    # Host path for the same product config directory, used as the B bind-mount
    # source. Empty means "same as OPENCODE_CONFIG_DIR" for local runs.
    reviewer_config_host_path: Path | None = None
    # Optional operator-provided PEM bundle for an internal CA (D-111), used as
    # an extra read-only B bind-mount source. The file never lives in the repo;
    # absence keeps the public CA bundle of the B image. Existence is checked
    # by the runner preflight, not by settings loading.
    b_ca_cert_host_path: Path | None = None
    # Worker-visible path of the same PEM inside the C worker container. The
    # Docker daemon resolves the bind source on the host (B_CA_CERT_HOST_PATH),
    # while the runner preflight runs in the worker and can only see paths
    # bind-mounted into it (compose.ca.yaml). Empty means "same as
    # B_CA_CERT_HOST_PATH" for local non-Compose runs where both are identical.
    b_ca_cert_container_path: Path | None = None
    # Provider abstraction (D-163). Any OpenAI-compatible endpoint works: a
    # provider switch is the base URL, the key and the model name. The provider
    # name is the OpenCode ``providers`` key and the first half of the
    # ``provider/model`` reference, so it must stay a plain identifier.
    provider_name: str = "alfagen"
    provider_base_url: str | None = None
    provider_api_key: SecretStr | None = None
    provider_model: str = "VIP-EVC-DeepSeek-V4.1-Flash"
    # Dedicated bridge network for B; egress is not restricted (D-162), but the
    # network must never be the Docker default or a Compose control network.
    b_provider_network: str = "reviewer-provider"
    b_cpu_limit: float = Field(default=2.0, gt=0)
    b_memory_limit: str = "2g"
    b_pids_limit: int = Field(default=256, ge=1)
    b_tmpfs_size: str = "512m"

    # Observability (spec §12.1, D-131).
    log_format: Literal["json", "text"] = "json"
    # Prometheus scrape port for the processes without an HTTP server
    # (worker/poller, spec §12.2, T-16). ``0`` disables the listener.
    metrics_port: int = Field(default=9100, ge=0, le=65535)

    # Retention (accepted, not MVP priority).
    log_retention_days: int = Field(default=30, ge=1)
    db_retention_days: int = Field(default=30, ge=1)
    delivery_retention_days: int = Field(default=7, ge=1)
    debug_artifact_retention_hours: int = Field(default=24, ge=1)

    @field_validator(
        "github_pat",
        "github_webhook_secret",
        "database_url",
        "sqlite_path",
        "provider_base_url",
        "provider_api_key",
        "run_root_host_path",
        "reviewer_config_host_path",
        "b_ca_cert_host_path",
        "b_ca_cert_container_path",
        mode="before",
    )
    @classmethod
    def _empty_secret_is_unset(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator(
        "run_root_host_path",
        "reviewer_config_host_path",
        "b_ca_cert_host_path",
    )
    @classmethod
    def _validate_host_path(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        normalized = value.expanduser()
        if not normalized.is_absolute():
            raise ValueError("host-visible paths must be absolute")
        return normalized

    @field_validator("b_ca_cert_container_path")
    @classmethod
    def _validate_container_path(cls, value: Path | None) -> Path | None:
        # Same rules as host paths, but the error names the container side so an
        # operator does not confuse the two paths.
        if value is None:
            return None
        normalized = value.expanduser()
        if not normalized.is_absolute():
            raise ValueError("container paths must be absolute")
        return normalized

    @field_validator("allowlist_repos", mode="before")
    @classmethod
    def _parse_allowlist(cls, value: object) -> object:
        raw_entries: Sequence[object]
        if isinstance(value, str):
            raw_entries = value.split(",")
        elif isinstance(value, (list, tuple, set, frozenset)):
            raw_entries = list(value)
        else:
            return value

        entries = sorted(
            {str(entry).strip().lower() for entry in raw_entries if str(entry).strip()}
        )
        if not entries:
            raise ValueError("ALLOWLIST_REPOS must contain at least one owner/name entry")
        invalid = [entry for entry in entries if not _ALLOWLIST_ENTRY_RE.fullmatch(entry)]
        if invalid:
            raise ValueError(f"ALLOWLIST_REPOS has invalid entries: {invalid}")
        return frozenset(entries)

    @field_validator("github_api_base_url")
    @classmethod
    def _validate_github_api_base_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("GITHUB_API_BASE_URL must be an absolute http(s) URL")
        return normalized

    @field_validator("webhook_path")
    @classmethod
    def _validate_webhook_path(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith("/") or normalized == "/":
            raise ValueError("WEBHOOK_PATH must be an absolute non-root path")
        return normalized

    @field_validator("b_memory_limit", "b_tmpfs_size")
    @classmethod
    def _validate_docker_size(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _DOCKER_SIZE_RE.fullmatch(normalized):
            raise ValueError("container size limits must look like '2g' or '512m'")
        return normalized

    @field_validator("opencode_version")
    @classmethod
    def _validate_opencode_version(cls, value: str) -> str:
        normalized = value.strip()
        if not _OPENCODE_VERSION_RE.fullmatch(normalized):
            raise ValueError("OPENCODE_VERSION must be a pinned semantic version")
        return normalized

    @field_validator("provider_name")
    @classmethod
    def _validate_provider_name(cls, value: str) -> str:
        normalized = value.strip()
        if _PROVIDER_NAME_RE.fullmatch(normalized) is None:
            raise ValueError(
                "PROVIDER_NAME must be a plain identifier (letters, digits, '_' or '-')"
            )
        return normalized

    @field_validator("provider_model")
    @classmethod
    def _validate_provider_model(cls, value: str) -> str:
        normalized = value.strip()
        if _PROVIDER_MODEL_RE.fullmatch(normalized) is None:
            raise ValueError("PROVIDER_MODEL must be a plain model name (letters, digits, '._:-')")
        return normalized

    @field_validator("opencode_image")
    @classmethod
    def _validate_opencode_image(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("OPENCODE_IMAGE must not be empty")
        if any(char.isspace() for char in normalized):
            raise ValueError("OPENCODE_IMAGE must be a single image reference")
        if "@" in normalized:
            _, _, digest = normalized.partition("@")
            if _IMAGE_DIGEST_RE.fullmatch(digest) is None:
                raise ValueError("OPENCODE_IMAGE digest must be sha256:<64 hex>")
            return normalized
        last_segment = normalized.rsplit("/", 1)[-1]
        if ":" not in last_segment:
            raise ValueError("OPENCODE_IMAGE must have an explicit tag or digest")
        tag = last_segment.rsplit(":", 1)[1]
        if not tag or tag == "latest":
            raise ValueError("OPENCODE_IMAGE must use a pinned tag or digest")
        return normalized

    @field_validator("provider_base_url")
    @classmethod
    def _validate_provider_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("PROVIDER_BASE_URL must be an absolute http(s) URL")
        return normalized

    @field_validator("b_provider_network")
    @classmethod
    def _validate_provider_network(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized or _DOCKER_NETWORK_RE.fullmatch(normalized) is None:
            raise ValueError("B_PROVIDER_NETWORK must be a valid Docker network name")
        if normalized in _FORBIDDEN_PROVIDER_NETWORKS or normalized.endswith("_default"):
            raise ValueError("B_PROVIDER_NETWORK must be a dedicated provider network")
        return normalized

    @field_validator("opencode_config_dir")
    @classmethod
    def _validate_config_dir(cls, value: Path) -> Path:
        normalized = value.expanduser()
        if not normalized.is_absolute():
            raise ValueError("OPENCODE_CONFIG_DIR must be an absolute path")
        return normalized

    @model_validator(mode="after")
    def _validate_consistency(self) -> Self:
        if self.b_timeout_seconds >= self.run_timeout_seconds:
            raise ValueError("B_TIMEOUT_SECONDS must be lower than RUN_TIMEOUT_SECONDS")
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("HEARTBEAT_SECONDS must be lower than LEASE_SECONDS")
        if self.max_inline_findings > self.max_findings:
            raise ValueError("MAX_INLINE_FINDINGS must not exceed MAX_FINDINGS")
        return self

    @property
    def effective_run_root_host_path(self) -> Path:
        """Host-side run root used as the B bind-mount source."""
        value = self.run_root_host_path if self.run_root_host_path is not None else self.run_root
        return value.expanduser()

    @property
    def effective_reviewer_config_host_path(self) -> Path:
        """Host-side product config directory used as the B bind-mount source."""
        value = (
            self.reviewer_config_host_path
            if self.reviewer_config_host_path is not None
            else self.opencode_config_dir
        )
        return value.expanduser()

    @property
    def effective_b_ca_cert_container_path(self) -> Path | None:
        """Worker-visible CA bundle path for the runner preflight.

        The bind source stays ``b_ca_cert_host_path`` because the Docker daemon
        resolves it on the host. The preflight runs in the worker, so it must
        check the container path from ``B_CA_CERT_CONTAINER_PATH``; when that is
        unset (local non-Compose runs) host and container paths are identical.
        """
        value = (
            self.b_ca_cert_container_path
            if self.b_ca_cert_container_path is not None
            else self.b_ca_cert_host_path
        )
        return value.expanduser() if value is not None else None

    @property
    def opencode_model(self) -> str:
        """OpenCode model reference ``{provider}/{model}`` (D-163).

        Derived from ``PROVIDER_NAME``/``PROVIDER_MODEL`` so a provider switch
        does not require a separate ``OPENCODE_MODEL`` value drifting out of
        sync with the provider block in ``agent/opencode.jsonc``.
        """
        return f"{self.provider_name}/{self.provider_model}"

    @property
    def provider_configured(self) -> bool:
        """True when both the provider URL and a non-empty key are set.

        Convenience predicate for tests and callers. The runner preflight
        performs the same check with the concrete values because it also needs
        ``provider_base_url``/``provider_api_key`` to build B's environment.
        """
        key = self.provider_api_key
        return (
            bool(self.provider_base_url)
            and key is not None
            and bool(key.get_secret_value().strip())
        )


def _field_defaults() -> dict[str, Any]:
    """Materialize defaults for every non-required settings field."""
    defaults: dict[str, Any] = {}
    for name, field in Settings.model_fields.items():
        if not field.is_required():
            defaults[name] = field.get_default(call_default_factory=True)
    return defaults


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Load settings from the process environment or an explicit mapping.

    ``env`` keys are matched case-insensitively against environment variable
    names. When ``env`` is provided, every field not present in the mapping is
    filled from its model default and passed explicitly to ``Settings``; the
    process environment is therefore never consulted for missing fields.
    """
    if env is None:
        return Settings()

    provided = {key.lower(): value for key, value in env.items()}
    values = _field_defaults()
    values.update(
        {name: value for name, value in provided.items() if name in Settings.model_fields}
    )

    missing_required = [
        name
        for name, field in Settings.model_fields.items()
        if field.is_required() and name not in values
    ]
    if missing_required:
        raise ValueError(f"missing required settings: {', '.join(sorted(missing_required))}")
    return Settings(**values)
