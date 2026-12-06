"""initial queue and run state schema (spec §10.2)

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JOB_STATUSES = ("queued", "claimed", "done", "failed", "skipped", "superseded")
RUN_STATUSES = (
    "preparing",
    "running",
    "validating",
    "repairing",
    "publishing",
    "published",
    "failed",
    "skipped",
    "superseded",
)
INCOMPLETE_REASONS = (
    "diff_too_large",
    "subagent_failure",
    "partial_analysis",
    "findings_truncated",
    "inline_limit",
    "inline_position_invalid",
    "dedup_conflict",
    "unknown",
)


def _in_list(column: str, values: Sequence[str]) -> str:
    rendered = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({rendered})"


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("dedup_key", sa.Text(), nullable=False),
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("head_sha", sa.Text(), nullable=False),
        sa.Column(
            "purpose",
            sa.Text(),
            server_default=sa.text("'review'"),
            nullable=False,
        ),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("event_action", sa.Text(), nullable=True),
        sa.Column("delivery_id", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'queued'"),
            nullable=False,
        ),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "transient_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "repair_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "dead_letter",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("locked_by", sa.Text(), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_jobs"),
        sa.UniqueConstraint("dedup_key", name="uq_jobs_dedup_key"),
        sa.CheckConstraint(
            "purpose IN ('review', 'reply')",
            name="ck_jobs_purpose",
        ),
        sa.CheckConstraint(
            "trigger IN ('webhook', 'polling', 'dry_run')",
            name="ck_jobs_trigger",
        ),
        sa.CheckConstraint(
            "event_action IS NULL OR "
            "event_action IN ('opened', 'reopened', 'ready_for_review', 'synchronize')",
            name="ck_jobs_event_action",
        ),
        sa.CheckConstraint(_in_list("status", JOB_STATUSES), name="ck_jobs_status"),
        sa.CheckConstraint(
            "repo_full_name = lower(repo_full_name)",
            name="ck_jobs_repo_lowercase",
        ),
        sa.CheckConstraint("pr_number > 0", name="ck_jobs_pr_number_positive"),
        sa.CheckConstraint(
            "transient_attempts BETWEEN 0 AND 2",
            name="ck_jobs_transient_attempts",
        ),
        sa.CheckConstraint(
            "repair_attempts BETWEEN 0 AND 1",
            name="ck_jobs_repair_attempts",
        ),
        sa.CheckConstraint(
            "last_error_message IS NULL OR char_length(last_error_message) <= 500",
            name="ck_jobs_last_error_message_length",
        ),
    )
    op.create_index(
        "ix_jobs_status_available_at",
        "jobs",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "ix_jobs_repo_pr_created_at",
        "jobs",
        ["repo_full_name", "pr_number", "created_at"],
        unique=False,
    )

    op.create_table(
        "runs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("head_sha", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("opencode_session_id", sa.Text(), nullable=True),
        sa.Column("opencode_exit_code", sa.Integer(), nullable=True),
        sa.Column("review_complete", sa.Boolean(), nullable=True),
        sa.Column("incomplete_reason", sa.Text(), nullable=True),
        sa.Column("suspected_injection", sa.Boolean(), nullable=True),
        sa.Column("review_id", sa.BigInteger(), nullable=True),
        sa.Column("review_url", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tokens_input", sa.Integer(), nullable=True),
        sa.Column("tokens_output", sa.Integer(), nullable=True),
        sa.Column("wall_time_ms", sa.Integer(), nullable=True),
        sa.Column("checkout_ms", sa.Integer(), nullable=True),
        sa.Column("opencode_ms", sa.Integer(), nullable=True),
        sa.Column("validation_ms", sa.Integer(), nullable=True),
        sa.Column("publication_ms", sa.Integer(), nullable=True),
        sa.Column("cpu_ms", sa.Integer(), nullable=True),
        sa.Column("peak_memory_mb", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_runs"),
        sa.UniqueConstraint("job_id", name="uq_runs_job_id"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name="fk_runs_job_id_jobs",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(_in_list("status", RUN_STATUSES), name="ck_runs_status"),
        sa.CheckConstraint(
            "incomplete_reason IS NULL OR " + _in_list("incomplete_reason", INCOMPLETE_REASONS),
            name="ck_runs_incomplete_reason",
        ),
    )
    op.create_index("ix_runs_status", "runs", ["status"], unique=False)
    op.create_index(
        "ix_runs_repo_pr_head_sha",
        "runs",
        ["repo_full_name", "pr_number", "head_sha"],
        unique=False,
    )
    op.create_index(
        "uq_runs_review_per_head_sha",
        "runs",
        ["repo_full_name", "pr_number", "head_sha"],
        unique=True,
        postgresql_where=sa.text("review_id IS NOT NULL"),
    )

    op.create_table(
        "webhook_deliveries",
        sa.Column("delivery_id", sa.Text(), nullable=False),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=True),
        sa.Column("repo_full_name", sa.Text(), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("delivery_id", name="pk_webhook_deliveries"),
        sa.CheckConstraint(
            "status IN ('accepted', 'ignored', 'duplicate', 'error')",
            name="ck_webhook_deliveries_status",
        ),
        sa.CheckConstraint(
            "pr_number IS NULL OR pr_number > 0",
            name="ck_webhook_deliveries_pr_number_positive",
        ),
    )

    op.create_table(
        "poll_cursors",
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("last_seen_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("repo_full_name", name="pk_poll_cursors"),
    )

    op.create_table(
        "pr_locks",
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("repo_full_name", "pr_number", name="pk_pr_locks"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name="fk_pr_locks_run_id_runs",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("pr_number > 0", name="ck_pr_locks_pr_number_positive"),
    )


def downgrade() -> None:
    op.drop_table("pr_locks")
    op.drop_table("poll_cursors")
    op.drop_table("webhook_deliveries")
    op.drop_index("uq_runs_review_per_head_sha", table_name="runs")
    op.drop_index("ix_runs_repo_pr_head_sha", table_name="runs")
    op.drop_index("ix_runs_status", table_name="runs")
    op.drop_table("runs")
    op.drop_index("ix_jobs_repo_pr_created_at", table_name="jobs")
    op.drop_index("ix_jobs_status_available_at", table_name="jobs")
    op.drop_table("jobs")
