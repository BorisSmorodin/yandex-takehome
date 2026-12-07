"""retention indexes for purge scans (spec §10.6, D-132)

Adds the indexes the sweeper purge needs to find expired rows without a
sequential scan:

* ``jobs(finished_at)`` — terminal jobs older than ``DB_RETENTION_DAYS``;
* ``runs(finished_at)`` — run counts/audit for the same window;
* ``webhook_deliveries(received_at)`` — deliveries older than
  ``DELIVERY_RETENTION_DAYS``.

Both directions are idempotent: ``CREATE INDEX IF NOT EXISTS`` and
``DROP INDEX IF EXISTS`` make a re-run safe when an operator created the index
by hand or a previous attempt was interrupted.

Revision ID: 0002_retention_indexes
Revises: 0001_initial_schema
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_retention_indexes"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_jobs_finished_at", "jobs", "finished_at"),
    ("ix_runs_finished_at", "runs", "finished_at"),
    ("ix_webhook_deliveries_received_at", "webhook_deliveries", "received_at"),
)


def upgrade() -> None:
    for index_name, table_name, column_name in _INDEXES:
        op.create_index(
            index_name,
            table_name,
            [column_name],
            unique=False,
            if_not_exists=True,
        )


def downgrade() -> None:
    for index_name, table_name, _ in reversed(_INDEXES):
        op.drop_index(index_name, table_name=table_name, if_exists=True)
