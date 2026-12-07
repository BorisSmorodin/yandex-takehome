"""JSON log fields and redaction on real code paths (spec §12.1, T-16).

The formatter unit tests pin the shape; these tests drive the worker, executor,
runner and publisher and then assert on parsed JSON records:

* the canonical ``event`` is emitted for the spec §12.1 transitions;
* ``run_id``/``repo``/timings are present where available;
* no secret, PII, diff or PR body reaches any JSON field or the message.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.checkout import RunPaths
from app.config import Settings, load_settings
from app.executor import ReviewExecutor
from app.publisher import PublicationRequest, Publisher
from app.review_schema import ReviewJson
from app.runner import RunnerResult
from app.worker import RunContext
from pydantic import ValidationError

from tests.review_helpers import (
    HEAD_SHA,
    PR_NUMBER,
    REPO,
    diff_text,
    finding,
    payload_with_findings,
    valid_response,
)

CANONICAL_EVENTS = {
    "webhook_received",
    "job_queued",
    "run_started",
    "b_started",
    "json_validated",
    "publication_started",
    "published",
    "failed",
    "skipped",
    "superseded",
}


@pytest.fixture
def json_records() -> Iterator[list[dict[str, Any]]]:
    """Capture parsed JSON lines exactly as the JsonFormatter would emit them."""
    from app.observability import JsonFormatter

    records: list[dict[str, Any]] = []
    formatter = JsonFormatter("worker")

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(json.loads(formatter.format(record)))

    handler = _Capture()
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield records
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def _events(records: list[dict[str, Any]]) -> list[str | None]:
    return [record["event"] for record in records]


def _executor_context(tmp_path: Path) -> RunContext:
    run_dir = tmp_path / "run"
    paths = RunPaths(
        run_dir=run_dir,
        repo_dir=run_dir / "repo",
        input_dir=run_dir / "input",
        tmp_dir=run_dir / "tmp",
        home_dir=run_dir / "home",
    )
    paths.input_dir.mkdir(parents=True, exist_ok=True)
    (paths.input_dir / "diff.patch").write_text(diff_text(), encoding="utf-8")
    now = datetime.now(UTC)
    return RunContext(
        run_id=UUID("11111111-1111-1111-1111-111111111111"),
        job_id=UUID("22222222-2222-2222-2222-222222222222"),
        repo_full_name=REPO,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        base_ref="main",
        base_sha="b" * 40,
        paths=paths,
        dry_run=True,
        deadline=now + timedelta(seconds=3600),
        started_at=now,
        trigger="webhook",
    )


class _OneShotRunner:
    def __init__(self, text: str) -> None:
        self._text = text

    async def run(self, request: Any) -> RunnerResult:
        return RunnerResult(
            run_id=request.run_id,
            ok=True,
            exit_code=0,
            timed_out=False,
            final_text=self._text,
            tokens_input=11,
            tokens_output=7,
            duration_ms=1234,
            cpu_ms=4200,
            peak_memory_mb=256,
        )


def test_executor_emits_canonical_events_with_run_fields(
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    settings = load_settings({"ALLOWLIST_REPOS": REPO, "RUN_ROOT": str(tmp_path / "runs")})
    executor = ReviewExecutor(
        settings,
        _OneShotRunner(valid_response()),
        None,
        artifact_dir=tmp_path / "artifacts",
    )

    import asyncio

    context = _executor_context(tmp_path)
    result = asyncio.run(executor.execute(context))

    assert result.status.value == "skipped"
    events = _events(json_records)
    assert "run_started" in events
    assert "json_validated" in events
    assert "skipped" in events

    started = next(r for r in json_records if r["event"] == "run_started")
    assert started["run_id"] == str(context.run_id)
    assert started["job_id"] == str(context.job_id)
    assert started["repo"] == REPO
    assert started["pr_number"] == PR_NUMBER
    assert started["head_sha"] == HEAD_SHA
    # The executor context in this test is a dry run; the trigger field must
    # reflect it (spec §12.1: webhook/polling/dry_run).
    assert started["trigger"] == "dry_run"
    assert started["app_version"]
    assert started["spec_version"]
    assert started["model"] == settings.opencode_model
    assert started["provider_name"] == settings.provider_name

    validated = next(r for r in json_records if r["event"] == "json_validated")
    assert validated["validation_ms"] is not None


def test_executor_does_not_leak_review_text_into_json(
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    settings = load_settings({"ALLOWLIST_REPOS": REPO, "RUN_ROOT": str(tmp_path / "runs")})
    canary = "REVIEW-CANARY-SHOULD-NOT-LEAK"
    payload = payload_with_findings([finding(message=f"diff marker {canary}")])
    payload.update(
        {
            "repo": REPO,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "summary": f"{canary} summary body",
        }
    )
    text = (
        "Here is the review.\n\nBEGIN_REVIEW_JSON\n" + json.dumps(payload) + "\nEND_REVIEW_JSON\n"
    )
    executor = ReviewExecutor(
        settings,
        _OneShotRunner(text),
        None,
        artifact_dir=tmp_path / "artifacts",
    )
    import asyncio

    asyncio.run(executor.execute(_executor_context(tmp_path)))

    serialized = json.dumps(json_records)
    assert canary not in serialized
    assert "diff marker" not in serialized
    assert "summary body" not in serialized


def test_published_event_has_review_id_and_no_secret(json_records: list[dict[str, Any]]) -> None:
    from app.github import PullRequestInfo, ReviewInfo

    pat = "test-only-published-token-value-123"
    settings = load_settings({"GITHUB_PAT": pat, "ALLOWLIST_REPOS": REPO})

    class _Github:
        async def get_pull_request(self, repo: str, pr: int) -> Any:
            return PullRequestInfo(
                repo_full_name=repo,
                number=pr,
                head_sha=HEAD_SHA,
                head_ref="feature",
                base_ref="main",
                base_sha="b" * 40,
                state="open",
                draft=False,
                merged=False,
                title="t",
                body="",
                author_login="owner",
                html_url="https://github.com/owner/repo/pull/42",
                additions=1,
                deletions=0,
                changed_files=1,
            )

        async def get_authenticated_user(self) -> str:
            return "owner"

        async def list_reviews(self, repo: str, pr: int) -> Any:
            return []

        async def get_review(self, repo: str, pr: int, review_id: int) -> Any:
            return None

        async def create_review(self, *args: Any, **kwargs: Any) -> Any:
            return ReviewInfo(
                id=4242,
                commit_id=HEAD_SHA,
                body="summary",
                state="COMMENTED",
                html_url="https://github.com/owner/repo/pull/42#pullrequestreview-4242",
                submitted_at=datetime.now(UTC),
                user_login="owner",
            )

    payload = payload_with_findings([finding(message="Contact bob@example.com for details.")])
    payload.update(
        {
            "repo": REPO,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "summary": "The change is fine.",
        }
    )
    request = PublicationRequest(
        repo_full_name=REPO,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        review=ReviewJson.model_validate(payload),
        diff=diff_text(),
        started_at=datetime.now(UTC) - timedelta(minutes=1),
        run_id=uuid4(),
    )

    import asyncio

    result = asyncio.run(Publisher(settings, _Github()).publish(request))

    assert result.status.value == "published"
    published = next(r for r in json_records if r["event"] == "published")
    assert published["review_id"] == 4242
    assert published["review_url"].endswith("#pullrequestreview-4242")
    assert published["redacted_count"] == 1
    serialized = json.dumps(json_records)
    assert pat not in serialized
    assert "bob@example.com" not in serialized


def _emitted_event_names() -> set[str]:
    """Collect the string literal passed as the ``event`` arg of ``log_event``.

    AST-based on purpose: an ``event`` must be the third positional argument of a
    ``log_event(...)`` call (or a string-valued mapping literal). Matching raw
    substrings would also match enum values and comments, which is not evidence.
    """
    import ast
    from pathlib import Path

    import app as app_package

    events: set[str] = set()
    for path in Path(app_package.__file__).resolve().parent.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name not in {"log_event", "_log_publication", "_log_terminal"}:
                continue
            if len(node.args) < 3:
                continue
            event_arg = node.args[2]
            if isinstance(event_arg, ast.Constant) and isinstance(event_arg.value, str):
                events.add(event_arg.value)
    return events


def test_canonical_event_names_are_emitted_by_the_code() -> None:
    """Every spec §12.1 event name is passed to ``log_event`` (anti-typo guard).

    Renaming an event literal (``published`` -> ``publish``) fails here; the
    vocabulary test above only pins the set, this one proves each name is used.
    """
    assert _emitted_event_names() >= CANONICAL_EVENTS


def test_no_event_outside_the_canonical_set_is_emitted() -> None:
    """A new ``event`` value must be added to spec §12.1 first, not invented."""
    extra = _emitted_event_names() - CANONICAL_EVENTS
    assert extra == set()


def test_settings_log_format_defaults_to_json_and_text_is_valid() -> None:

    assert load_settings({"ALLOWLIST_REPOS": "owner/repo"}).log_format == "json"
    assert (
        load_settings({"ALLOWLIST_REPOS": "owner/repo", "LOG_FORMAT": "text"}).log_format == "text"
    )
    with pytest.raises(ValidationError):
        Settings.model_validate({"log_format": "xml", "allowlist_repos": "owner/repo"})


def test_service_label_is_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import observability

    for service in ("api", "worker", "poller"):
        observability.set_service(service)
        assert observability.current_service() == service
    observability.set_service("api")


def test_dry_run_logging_does_not_raise_without_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local dry-run configures logging from LOG_FORMAT before settings."""
    from app.observability import configure_logging_from_env

    monkeypatch.setenv("LOG_FORMAT", "text")
    configure_logging_from_env("worker")
    assert logging.getLogger().handlers


def test_webhook_received_event_and_job_queued(
    postgres_database: Any,
    json_records: list[dict[str, Any]],
) -> None:
    """The webhook path emits webhook_received and job_queued with identity."""
    from app.config import load_settings as _load
    from app.main import create_app
    from fastapi.testclient import TestClient

    from tests.webhook_fixtures import (
        REPO_FULL_NAME,
        WEBHOOK_SECRET,
        make_pull_request_payload,
        webhook_headers,
    )

    database_url = postgres_database()
    settings = _load(
        {
            "DATABASE_URL": database_url,
            "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
        }
    )
    body = json.dumps(make_pull_request_payload(), sort_keys=True).encode()
    headers = webhook_headers(delivery_id="obs-1", body=body, secret=WEBHOOK_SECRET)

    with TestClient(create_app(settings)) as client:
        response = client.post(settings.webhook_path, content=body, headers=headers)

    assert response.status_code == 202
    events = [r["event"] for r in json_records]
    assert "webhook_received" in events
    assert "job_queued" in events
    queued = next(r for r in json_records if r["event"] == "job_queued")
    assert queued["repo"] == REPO_FULL_NAME
    assert queued["trigger"] == "webhook"
    assert queued["job_id"]


def test_run_is_reconstructable_from_json_logs_by_run_id(
    postgres_database: Any,
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    """AC-25: one ``run_id`` ties trigger/status/timings/review id together.

    This drives a real worker run (fake GitHub/checkout, fake executor) and then
    filters the JSON records by ``run_id``; every operational field of the audit
    must be present and no review text/diff/body may appear.
    """
    from app.db import create_engine, create_session_factory
    from app.worker import Worker

    from tests.test_worker import (
        FakeCheckout,
        FakeGitHub,
        SuccessExecutor,
        _insert_job,
        _pr,
    )
    from tests.test_worker import _settings as worker_settings

    database_url = postgres_database()
    settings = worker_settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    executor = SuccessExecutor()
    _insert_job(database_url)

    async def scenario() -> dict[str, Any]:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            worker = Worker(
                factory,
                settings,
                github=github,
                checkout=checkout,
                executor=executor,
            )
            return dict((await worker.process_next()).__dict__)
        finally:
            await engine.dispose()

    result = asyncio.run(scenario())
    run_id = str(result["run_id"])

    records = [r for r in json_records if str(r.get("run_id")) == run_id]
    assert records, "no JSON log line carries the run_id"
    by_event = {r.get("event"): r for r in records if r.get("event")}

    terminal = by_event.get("published")
    assert terminal is not None
    assert terminal["status"] == "published"
    assert terminal["review_id"] == 555
    assert terminal["repo"] == "borissmorodin/yandex-takehome"
    assert terminal["pr_number"] == PR_NUMBER
    assert terminal["head_sha"] == HEAD_SHA
    # Attempt/trigger/timings come from the worker and the claim path. The
    # claim line predates the run, so it is correlated by job_id (also a
    # spec §12.1 field), not by run_id.
    job_id = str(result["job_id"])
    claimed = next(
        r
        for r in json_records
        if str(r.get("job_id")) == job_id and r["message"].startswith("worker_claimed")
    )
    assert claimed["trigger"] == "webhook"
    assert claimed["queue_wait_ms"] is not None
    assert claimed["attempt"] == 1

    serialized = json.dumps(records)
    assert "diff --git" not in serialized
    assert "Please review." not in serialized


# --- F-4: error_message populated and sanitized on failure paths --------


def test_sanitize_error_message_bounds_and_scrubs() -> None:
    from app.observability import sanitize_error_message

    secret = "test-only-secret-value-123"
    raw = f"failed with {secret} at https://user:{secret}@host/x {'y' * 5000}"
    cleaned = sanitize_error_message(raw, [secret])

    assert secret not in cleaned
    assert "***@host" in cleaned
    assert len(cleaned) <= 500
    assert sanitize_error_message(None) == ""


def test_publisher_failed_log_carries_sanitized_error_message(
    caplog: pytest.LogCaptureFixture,
    json_records: list[dict[str, Any]],
) -> None:
    """F-4: a real publish failure logs ``error_message`` free of the PAT."""
    from app.github import GitHubAuthError

    pat = "test-only-publisher-pat-value-456"
    settings = load_settings({"GITHUB_PAT": pat, "ALLOWLIST_REPOS": REPO})
    # The PAT is embedded in the provider error text to prove it is scrubbed.
    leaky = GitHubAuthError(f"401 from api with token={pat}")

    class _Github:
        async def get_pull_request(self, repo: str, pr: int) -> Any:
            raise leaky

        async def get_authenticated_user(self) -> str:  # pragma: no cover
            raise AssertionError

        async def list_reviews(self, repo: str, pr: int) -> Any:  # pragma: no cover
            return []

        async def get_review(self, repo: str, pr: int, review_id: int) -> Any:  # pragma: no cover
            return None

        async def create_review(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
            raise AssertionError

    payload = payload_with_findings([finding(message="ok")])
    payload.update(
        {
            "repo": REPO,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "summary": "fine",
        }
    )
    request = PublicationRequest(
        repo_full_name=REPO,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        review=ReviewJson.model_validate(payload),
        diff=diff_text(),
        started_at=datetime.now(UTC) - timedelta(minutes=1),
        run_id=uuid4(),
    )

    caplog.set_level(logging.WARNING, logger="app.publisher")
    result = asyncio.run(Publisher(settings, _Github()).publish(request))

    assert result.status.value == "failed"
    failed = [r for r in json_records if r["message"].startswith("publication_failed")]
    assert failed, "no publication_failed log line"
    record = failed[0]
    assert record["error_code"] == "auth_failed"
    assert record.get("error_message"), "error_message must be populated"
    assert pat not in json.dumps(record)
    assert pat not in caplog.text


def test_publisher_response_error_text_is_scrubbed_by_secret_values(
    caplog: pytest.LogCaptureFixture,
    json_records: list[dict[str, Any]],
) -> None:
    """F-4a isolation: ``Publisher._secret_values`` is the only scrub on this path.

    ``GitHubResponseError`` takes the ``message=str(exc)`` branch of
    ``_github_failure`` (``publisher.py:638``), so the provider text reaches
    ``_safe_error``. Unlike the executor/worker paths, nothing upstream has
    sanitized it: replacing ``_secret_values()`` with ``()`` must make this
    test fail. The auth branch is deliberately not used — it passes only the
    fixed code and would stay green under that mutation (D-149).
    """
    from app.github import GitHubResponseError

    pat = "test-only-response-error-pat-1357"

    class _LeakyResponseError(GitHubResponseError):
        """A response error whose ``str()`` carries an untrusted upstream body.

        GitHub's own errors keep only a stable code, but a provider body can
        contain a token or URL credentials; the publisher must scrub any text
        it is handed, never trust the exception string.
        """

        def __init__(self, text: str) -> None:
            super().__init__("github_bad_response")
            self.args = (text,)

    settings = load_settings({"GITHUB_PAT": pat, "ALLOWLIST_REPOS": REPO})
    leaky = _LeakyResponseError(f"upstream rejected token={pat} for branch main")

    class _Github:
        async def get_pull_request(self, repo: str, pr: int) -> Any:
            raise leaky

        async def get_authenticated_user(self) -> str:  # pragma: no cover
            raise AssertionError

        async def list_reviews(self, repo: str, pr: int) -> Any:  # pragma: no cover
            return []

        async def get_review(self, repo: str, pr: int, review_id: int) -> Any:  # pragma: no cover
            return None

        async def create_review(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
            raise AssertionError

    payload = payload_with_findings([finding(message="ok")])
    payload.update(
        {
            "repo": REPO,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "summary": "fine",
        }
    )
    request = PublicationRequest(
        repo_full_name=REPO,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        review=ReviewJson.model_validate(payload),
        diff=diff_text(),
        started_at=datetime.now(UTC) - timedelta(minutes=1),
        run_id=uuid4(),
    )

    caplog.set_level(logging.WARNING, logger="app.publisher")
    result = asyncio.run(Publisher(settings, _Github()).publish(request))

    assert result.status.value == "failed"
    assert result.reason == "github_bad_response"
    failed = [r for r in json_records if r["message"].startswith("publication_failed")]
    assert failed, "no publication_failed log line"
    record = failed[0]
    assert record["error_code"] == "github_bad_response"
    assert record.get("error_message"), "error_message must be populated"
    assert "***" in record["error_message"]
    assert pat not in json.dumps(record)
    assert pat not in caplog.text


def test_executor_failed_log_carries_sanitized_error_message(
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    """F-4: an executor failure logs ``error_message`` with no provider key."""
    import asyncio as _asyncio

    from app.executor import ReviewExecutor

    provider_key = "test-only-provider-key-789"
    settings = load_settings(
        {
            "ALLOWLIST_REPOS": REPO,
            "RUN_ROOT": str(tmp_path / "runs"),
            "PROVIDER_API_KEY": provider_key,
        }
    )

    class _Runner:
        async def run(self, request: Any) -> RunnerResult:
            raise RuntimeError(f"provider rejected key {provider_key}")

    executor = ReviewExecutor(settings, _Runner(), None, artifact_dir=tmp_path / "a")
    context = _executor_context(tmp_path)
    # A runner raising turns into a fail-closed result via the worker, not the
    # executor; so a missing diff exercises the executor's own ``_failed`` log.
    (context.paths.input_dir / "diff.patch").unlink()

    result = _asyncio.run(executor.execute(context))

    assert result.status.value == "failed"
    failed = [r for r in json_records if r["message"].startswith("executor_failed")]
    assert failed, "no executor_failed log line"
    record = failed[0]
    assert record["error_code"] == "review_diff_missing"
    assert record["error_message"] == "diff.patch is missing from the prepared input"
    assert provider_key not in json.dumps(record)


def test_worker_failed_log_carries_sanitized_error_message(
    postgres_database: Any,
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    """F-4: a worker terminal failure logs ``error_message`` without the PAT."""
    from app.db import create_engine, create_session_factory
    from app.github import GitHubAuthError
    from app.worker import Worker

    from tests.test_worker import FakeCheckout, FakeGitHub, _insert_job, _pr
    from tests.test_worker import _settings as worker_settings

    pat = "test-only-worker-pat-value-999"
    database_url = postgres_database()
    settings = worker_settings(database_url, tmp_path, GITHUB_PAT=pat)
    # Git checkout is not reached: GitHub returns an auth failure first.
    github = FakeGitHub(pr=_pr(), error=GitHubAuthError(f"401 token={pat}"))
    checkout = FakeCheckout(tmp_path)
    _insert_job(database_url)

    async def scenario() -> Any:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            worker = Worker(factory, settings, github=github, checkout=checkout)
            return await worker.process_next()
        finally:
            await engine.dispose()

    result = asyncio.run(scenario())

    assert result.outcome.value == "failed"
    failed = [r for r in json_records if r["message"].startswith("worker_finished")]
    assert failed, "no terminal worker log line"
    record = failed[-1]
    assert record["error_code"] == "auth_failed"
    assert record.get("error_message"), "error_message must be populated"
    assert pat not in json.dumps(record)


def test_worker_terminal_log_scrubs_provider_key_from_error_message(
    postgres_database: Any,
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    """F-4 end-to-end: a secret in the executor's error text is scrubbed.

    Unlike the auth-failure test (where the message is a fixed code), here the
    raw executor ``error_message`` carries the provider key. The worker must
    sanitize it before the JSON field; mutating ``sanitize_error_message`` to
    skip secret replacement makes this fail.
    """
    from app.db import create_engine, create_session_factory
    from app.worker import ExecutionResult, ExecutionStatus, Worker

    from tests.test_worker import FakeCheckout, FakeGitHub, FixedExecutor, _insert_job, _pr
    from tests.test_worker import _settings as worker_settings

    provider_key = "test-only-provider-key-in-error-321"
    database_url = postgres_database()
    settings = worker_settings(database_url, tmp_path, PROVIDER_API_KEY=provider_key)
    executor = FixedExecutor(
        ExecutionResult(
            status=ExecutionStatus.FAILED,
            reason="runner_error",
            error_message=f"provider rejected key {provider_key}",
            dead_letter=True,
        )
    )
    _insert_job(database_url)

    async def scenario() -> Any:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            worker = Worker(
                factory,
                settings,
                github=FakeGitHub(pr=_pr()),
                checkout=FakeCheckout(tmp_path),
                executor=executor,
            )
            return await worker.process_next()
        finally:
            await engine.dispose()

    result = asyncio.run(scenario())

    assert result.outcome.value == "failed"
    terminal = [r for r in json_records if r["message"].startswith("worker_run_finished")]
    assert terminal, "no terminal run log line"
    record = terminal[-1]
    assert record["error_code"] == "runner_error"
    assert record.get("error_message")
    assert provider_key not in json.dumps(record)
    assert "***" in record["error_message"]


def test_executor_publication_failed_scrubs_provider_key_in_error_field(
    tmp_path: Path,
    json_records: list[dict[str, Any]],
) -> None:
    """F-4 isolation: the executor's field-level scrub is the only defence here.

    A publisher result carries the provider key inside ``error_message`` (the
    executor never persists it, only logs it). Removing the secret loop in
    ``sanitize_error_message`` makes this fail, so the target path — not a
    neighbouring ``_sanitize`` — is what is verified (D-149).
    """
    from app.executor import ReviewExecutor
    from app.publisher import PublicationResult, PublicationStatus

    from tests.review_helpers import valid_response
    from tests.test_executor import _context, _runner_ok

    provider_key = "test-only-provider-key-in-pub-error-654"

    class _Publisher:
        async def publish(self, request: Any) -> PublicationResult:
            return PublicationResult(
                status=PublicationStatus.FAILED,
                reason="github_unavailable",
                error_message=f"provider unavailable: key={provider_key}",
            )

    class _Runner:
        async def run(self, request: Any) -> RunnerResult:
            return _runner_ok(valid_response())

    settings = load_settings(
        {
            "ALLOWLIST_REPOS": REPO,
            "RUN_ROOT": str(tmp_path / "runs"),
            "PROVIDER_API_KEY": provider_key,
        }
    )
    executor = ReviewExecutor(
        settings, _Runner(), _Publisher(), artifact_dir=tmp_path / "artifacts"
    )

    result = asyncio.run(executor.execute(_context(tmp_path)))

    assert result.status.value == "failed"
    failed = [r for r in json_records if r["message"].startswith("executor_publication_failed")]
    assert failed, "no executor_publication_failed log line"
    record = failed[-1]
    assert record["error_code"] == "github_unavailable"
    assert record.get("error_message")
    assert provider_key not in json.dumps(record)
    assert "***" in record["error_message"]
