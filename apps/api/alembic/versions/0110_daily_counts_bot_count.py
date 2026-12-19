"""Add repo_event_daily_counts.bot_count: how many of a day's events came from bot actors (#1416).

One column, ``bot_count INTEGER NOT NULL DEFAULT 0``, next to ``count``. The worker's rollup upsert now adds 1 to it
(as well as to ``count``) when the event's actor login ends in ``[bot]`` (Dependabot, Renovate, GitHub Actions), so
"human activity" is ``count - bot_count``. The heatmaps and the digest read it to offer a "people only" view. Branch
deletions need nothing here: the consumer already ignores them (#1387).

Backfill: the rollup is kept forever but ``repo_events`` (which names the actor) only for the retention window, so the
migration attributes the bots it can see in ``repo_events`` to the matching rollup rows. Days older than that window
keep ``bot_count = 0`` (counted as human), which is the best possible: nothing records who pushed them. The backfill
runs as the migration role; if row-level security hides ``repo_events`` from that role it updates nothing, which
only means older days stay unattributed. It never fails.

Data risk: adding a column with a constant default rewrites no row (PostgreSQL 11+), and the UPDATE only touches rollup
rows that have bot events. Downgrade drops the column, losing only the attribution. No grant change: ``clevis_api``
and ``clevis_worker`` hold table-level privileges on ``repo_event_daily_counts``, which cover a new column.

Numbering: follows ``0107``. Open PRs #1905 and #1910 claim ``0108`` and #1914 claims ``0109``, all off ``0107``;
this file takes ``0110``. Until those land its ``down_revision`` is ``0107`` too, so whichever merges last must
re-point ``down_revision`` to the real head.

Revision ID: 0110
Revises: 0107
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0110"
down_revision = "0107"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "repo_event_daily_counts",
        sa.Column("bot_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute(
        """
        UPDATE repo_event_daily_counts c SET bot_count = b.n
        FROM (
            SELECT tenant_id, repo, event_type, (occurred_at AT TIME ZONE 'UTC')::date AS day, count(*) AS n
            FROM repo_events WHERE lower(actor) LIKE '%[bot]'
            GROUP BY tenant_id, repo, event_type, (occurred_at AT TIME ZONE 'UTC')::date
        ) b
        WHERE c.tenant_id = b.tenant_id AND c.repo = b.repo AND c.event_type = b.event_type AND c.day = b.day
        """
    )


def downgrade() -> None:
    op.drop_column("repo_event_daily_counts", "bot_count")
