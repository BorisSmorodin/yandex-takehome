"""Runbook (T-17) command checks: documented commands must actually work.

The runbook lives in ``reviewer/README.md`` (section "Runbook (T-17)"). These
tests execute the parts that do not need live GitHub/Alfagen access:

* the service list from the documented ``docker compose ... config --services``;
* the documented JSON-log grep patterns against a real structured log line;
* the Compose healthcheck command shape (valid Python, /readyz);
* the documented purge-count SQL against a migrated database.

Commands that need a running stack (``up``/``down``/``ps``/``logs``) or secrets
are exercised only structurally: they are documented as manual in the report.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.db_helpers import DatabaseFactory, fetch_all

REVIEWER_ROOT = Path(__file__).resolve().parents[1]
README = REVIEWER_ROOT / "README.md"
COMPOSE = REVIEWER_ROOT / "containers" / "compose.yaml"

# The runbook must document exactly these services.
DOCUMENTED_SERVICES = ["postgres", "migrate", "app", "worker", "poller"]

# Purge-count query quoted in the runbook.
PURGE_COUNT_SQL = """
SELECT count(*) FROM jobs WHERE finished_at < now() - make_interval(days => 30)
  AND status IN ('done','failed','skipped','superseded');
"""


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _runbook_section() -> str:
    text = _readme()
    start = text.index("## Runbook (T-17)")
    end = text.index("## Интеграционные тесты БД", start)
    return text[start:end]


def _compose_env() -> dict[str, str]:
    env = os.environ.copy()
    env["POSTGRES_PASSWORD"] = "runbook-check-only"
    env["RUN_ROOT_HOST_PATH"] = str(REVIEWER_ROOT / "runs")
    env["REVIEWER_CONFIG_HOST_PATH"] = str(REVIEWER_ROOT / "agent")
    env["DOCKER_GID"] = "0"
    return env


def test_runbook_documents_all_stack_operations() -> None:
    section = _runbook_section()
    for needle in (
        "config --services",
        "up -d --build",
        "down -v",
        "/healthz",
        "/readyz",
        "/metrics",
        "run_id",
        "sweeper_completed",
        "DB_RETENTION_DAYS",
        "DELIVERY_RETENTION_DAYS",
        "DEBUG_ARTIFACT_RETENTION_HOURS",
        "DOCKER_GID",
        "B_CA_CERT_HOST_PATH",
        "GITHUB_PAT",
        "D-079",
        "D-122",
    ):
        assert needle in section, needle


def test_runbook_compose_service_list_matches_compose() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed; Compose check skipped")
    result = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), "config", "--services"],
        check=False,
        capture_output=True,
        text=True,
        env=_compose_env(),
    )
    assert result.returncode == 0, result.stderr
    services = sorted(line.strip() for line in result.stdout.splitlines() if line.strip())
    assert services == sorted(DOCUMENTED_SERVICES)
    # The command is quoted verbatim in the runbook.
    assert "config --services" in _runbook_section()


def _runbook_grep_pipelines() -> list[list[list[str]]]:
    """Extract the grep-stage tokens of the documented log commands verbatim.

    The runbook block quotes three pipelines (``docker compose logs ... |
    grep ...``). Only the ``grep`` stages are executed by the test: the
    ``docker compose``/``...`` prefix needs a live stack. Every token after
    ``grep`` is taken byte-for-byte from the README, so a missing ``-E`` or a
    changed pattern breaks this test instead of passing through a copy.
    """
    section = _runbook_section()
    marker = "Логи — JSON в stdout"
    block = section[section.index(marker) :]
    fence_start = block.index("```sh") + len("```sh")
    fence_end = block.index("```", fence_start)
    # Join shell line-continuations so a wrapped command is one logical line.
    logical = block[fence_start:fence_end].replace("\\\n", " ")

    pipelines: list[list[list[str]]] = []
    for line in logical.splitlines():
        if "grep" not in line:
            continue
        # Respect quotes: a ``|`` inside the grep pattern is not a pipe.
        lexer = shlex.shlex(line, posix=True, punctuation_chars="|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
        stages: list[list[str]] = []
        current: list[str] = []
        for token in [*tokens, "|"]:
            if token == "|":
                if current:
                    stages.append(current)
                    current = []
                continue
            current.append(token)
        grep_stages = [stage for stage in stages if Path(stage[0]).name == "grep"]
        assert grep_stages, line
        pipelines.append(grep_stages)
    return pipelines


def _run_grep_pipeline(stages: list[list[str]], text: str) -> tuple[int, str]:
    """Execute the documented grep stages exactly as written, in order."""
    current = text
    for stage in stages:
        result = subprocess.run(
            stage,
            input=current,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return result.returncode, ""
        current = result.stdout
    return 0, current


def test_runbook_grep_commands_match_real_json_log_lines() -> None:
    """Run the exact runbook grep commands against actual ``log_event`` output."""
    snippet = (
        "import logging;"
        "from app.observability import configure_logging, log_event;"
        "configure_logging('worker', 'json');"
        "log_event(logging.getLogger('reviewer.sweeper'), logging.INFO, "
        "'failed', 'sweeper_completed run=%s', 'RUN', run_id='RUN', stage='validating')"
    )
    result = subprocess.run(
        [sys.executable, "-c", snippet],
        check=False,
        capture_output=True,
        text=True,
        cwd=REVIEWER_ROOT,
    )
    assert result.returncode == 0, result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("{"))
    payload = json.loads(line)
    assert payload["run_id"] == "RUN"
    assert payload["stage"] == "validating"

    pipelines = _runbook_grep_pipelines()
    assert len(pipelines) >= 3, pipelines
    # The event filter in the README uses an ERE alternation; make sure a
    # pipeline that greps the ``event`` field exists so the check is meaningful.
    assert any('"event"' in token for stages in pipelines for stage in stages for token in stage)

    # Every documented pipeline must hit the real log line (with the
    # ``<run_id>`` placeholder substituted by the real id).
    for stages in pipelines:
        substituted = [[token.replace("<run_id>", "RUN") for token in stage] for stage in stages]
        rc, matched = _run_grep_pipeline(substituted, line)
        assert rc == 0, stages
        assert matched.strip() == line.strip(), stages

    # The run_id-scoped pipeline must not match a different id: it is scoped,
    # not "any line".
    run_id_stages = next(
        stages
        for stages in pipelines
        if any('"run_id"' in token for stage in stages for token in stage)
    )
    other = [[token.replace("<run_id>", "OTHER") for token in stage] for stage in run_id_stages]
    rc, _ = _run_grep_pipeline(other, line)
    assert rc != 0


def test_runbook_health_section_matches_health_endpoint_behavior() -> None:
    """The health section must not document states ``/readyz`` cannot return.

    ``app/health.py`` always reports ``config: ok`` (invalid config fails at
    process start) and ``migrations: pending`` when the schema is behind, so
    the runbook must not promise ``migrations: mismatch`` or a config-driven
    503.
    """
    section = _runbook_section()
    assert "migrations: pending" in section
    assert "migrations: mismatch" not in section
    assert "конфиг невалиден" not in section
    # The worker/poller scrape port is internal-only; a host curl is wrong.
    assert "curl -fsS http://127.0.0.1:9100/metrics" not in section
    assert "exec worker" in section
    assert "127.0.0.1:9100/metrics" in section


def test_runbook_documents_artifact_batch_limit() -> None:
    """F-6: the runbook states that artifact purge is batch-bounded too."""
    section = _runbook_section()
    assert "1000 каталогов" in section


def test_runbook_documents_purge_stage_isolation() -> None:
    """F-3: the runbook names the log event emitted by an isolated stage."""
    section = _runbook_section()
    assert "sweeper_purge_failed stage=" in section


def test_runbook_purge_sql_runs_on_migrated_database(
    postgres_database: DatabaseFactory,
) -> None:
    url = postgres_database()
    documented = _runbook_section()
    assert "make_interval(days => 30)" in documented
    rows = fetch_all(url, PURGE_COUNT_SQL)
    assert rows == [{"count": 0}]


def test_runbook_healthcheck_command_is_valid_python() -> None:
    # The documented curl endpoints exist; Compose healthcheck uses /readyz.
    text = COMPOSE.read_text(encoding="utf-8")
    assert "urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=3)" in text
    code = (
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=3)"
    )
    compile(code, "<compose-healthcheck>", "exec")
