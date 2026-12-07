"""SQLAlchemy models for the durable queue and run state.

The schema mirrors ``docs/04-spec/spec.md`` §10.2 and is created by Alembic
migrations (``reviewer/migrations``). Status values are stored as text with
named check constraints so the database stays inspectable and migrations do
not depend on PostgreSQL enum types.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class JobStatus(StrEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    SUPERSEDED = "superseded"


class RunStatus(StrEnum):
    PREPARING = "preparing"
    RUNNING = "running"
    VALIDATING = "validating"
    REPAIRING = "repairing"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    SKIPPED = "skipped"
    SUPERSEDED = "superseded"


class Purpose(StrEnum):
    REVIEW = "review"
    REPLY = "reply"


class Trigger(StrEnum):
    WEBHOOK = "webhook"
    POLLING = "polling"
    DRY_RUN = "dry_run"


class EventAction(StrEnum):
    OPENED = "opened"
    REOPENED = "reopened"
    READY_FOR_REVIEW = "ready_for_review"
    SYNCHRONIZE = "synchronize"


class DeliveryStatus(StrEnum):
    ACCEPTED = "accepted"
    IGNORED = "ignored"
    DUPLICATE = "duplicate"
    ERROR = "error"


class IncompleteReason(StrEnum):
    DIFF_TOO_LARGE = "diff_too_large"
    SUBAGENT_FAILURE = "subagent_failure"
    PARTIAL_ANALYSIS = "partial_analysis"
    FINDINGS_TRUNCATED = "findings_truncated"
    INLINE_LIMIT = "inline_limit"
    INLINE_POSITION_INVALID = "inline_position_invalid"
    DEDUP_CONFLICT = "dedup_conflict"
    UNKNOWN = "unknown"


def _sql_values(enum_type: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_type)


def _lowercase_check(column: str) -> str:
    return f"{column} = lower({column})"


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ix": "ix_%(table_name)s_%(column_0_name)s",
        }
    )


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uq_jobs_dedup_key"),
        CheckConstraint(
            f"purpose IN ({_sql_values(Purpose)})",
            name="ck_jobs_purpose",
        ),
        CheckConstraint(
            f"trigger IN ({_sql_values(Trigger)})",
            name="ck_jobs_trigger",
        ),
        CheckConstraint(
            f"event_action IS NULL OR event_action IN ({_sql_values(EventAction)})",
            name="ck_jobs_event_action",
        ),
        CheckConstraint(
            f"status IN ({_sql_values(JobStatus)})",
            name="ck_jobs_status",
        ),
        CheckConstraint(_lowercase_check("repo_full_name"), name="ck_jobs_repo_lowercase"),
        CheckConstraint("pr_number > 0", name="ck_jobs_pr_number_positive"),
        CheckConstraint(
            "transient_attempts BETWEEN 0 AND 2",
            name="ck_jobs_transient_attempts",
        ),
        CheckConstraint("repair_attempts BETWEEN 0 AND 1", name="ck_jobs_repair_attempts"),
        CheckConstraint(
            "last_error_message IS NULL OR char_length(last_error_message) <= 500",
            name="ck_jobs_last_error_message_length",
        ),
        Index("ix_jobs_status_available_at", "status", "available_at"),
        Index(
            "ix_jobs_repo_pr_created_at",
            "repo_full_name",
            "pr_number",
            "created_at",
        ),
        # Retention purge scan (spec §10.6, migration 0002).
        Index("ix_jobs_finished_at", "finished_at"),
    )

    id: Mapped[UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False)
    repo_full_name: Mapped[str] = mapped_column(Text, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text(f"'{Purpose.REVIEW.value}'"),
    )
    trigger: Mapped[str] = mapped_column(Text, nullable=False)
    event_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text(f"'{JobStatus.QUEUED.value}'"),
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    transient_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    repair_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    dead_letter: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    locked_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=text("now()"),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    runs: Mapped[list[Run]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("job_id", name="uq_runs_job_id"),
        CheckConstraint(
            f"status IN ({_sql_values(RunStatus)})",
            name="ck_runs_status",
        ),
        CheckConstraint(
            f"incomplete_reason IS NULL OR incomplete_reason IN ({_sql_values(IncompleteReason)})",
            name="ck_runs_incomplete_reason",
        ),
        Index("ix_runs_status", "status"),
        # Retention purge scan (spec §10.6, migration 0002).
        Index("ix_runs_finished_at", "finished_at"),
        Index("ix_runs_repo_pr_head_sha", "repo_full_name", "pr_number", "head_sha"),
        Index(
            "uq_runs_review_per_head_sha",
            "repo_full_name",
            "pr_number",
            "head_sha",
            unique=True,
            postgresql_where=text("review_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    job_id: Mapped[UUID] = mapped_column(
        ForeignKey("jobs.id", name="fk_runs_job_id_jobs", ondelete="CASCADE"),
        nullable=False,
    )
    repo_full_name: Mapped[str] = mapped_column(Text, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    opencode_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    opencode_exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    review_complete: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    incomplete_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    suspected_injection: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    review_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    review_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tokens_input: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_output: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wall_time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checkout_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    opencode_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    validation_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    publication_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cpu_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    peak_memory_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=text("now()"),
    )

    job: Mapped[Job] = relationship(back_populates="runs")


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({_sql_values(DeliveryStatus)})",
            name="ck_webhook_deliveries_status",
        ),
        CheckConstraint(
            "pr_number IS NULL OR pr_number > 0",
            name="ck_webhook_deliveries_pr_number_positive",
        ),
        # Retention purge scan (spec §10.6, migration 0002).
        Index("ix_webhook_deliveries_received_at", "received_at"),
    )

    delivery_id: Mapped[str] = mapped_column(Text, primary_key=True)
    event: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str | None] = mapped_column(Text, nullable=True)
    repo_full_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)


class PollCursor(Base):
    __tablename__ = "poll_cursors"

    repo_full_name: Mapped[str] = mapped_column(Text, primary_key=True)
    last_seen_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class PrLock(Base):
    __tablename__ = "pr_locks"
    __table_args__ = (CheckConstraint("pr_number > 0", name="ck_pr_locks_pr_number_positive"),)

    repo_full_name: Mapped[str] = mapped_column(Text, primary_key=True)
    pr_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("runs.id", name="fk_pr_locks_run_id_runs", ondelete="CASCADE"),
        nullable=False,
    )
    locked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    run: Mapped[Run] = relationship()
