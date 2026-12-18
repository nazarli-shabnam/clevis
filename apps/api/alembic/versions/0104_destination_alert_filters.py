"""Per-destination alert filters: a minimum severity and a repo glob (#1350).

Adds two nullable columns to ``notification_destinations``: ``min_severity`` (low | medium | high | critical) and
``repo_glob`` (comma-separated case-insensitive globs). NULL on both = today's behaviour (every alert is sent), so
existing destinations are unchanged.

Data risk: none. Both columns are nullable with no default, so ``ADD COLUMN`` is a catalogue-only change (no table
rewrite) and existing rows stay untouched. Downgrade drops the columns and any filters set on them.

Numbering: follows ``0103`` (public_badge_scan, #1385) in the combined issues PR. Open PR #1857 also claims ``0103`` off
``0102``; whichever lands second must renumber and re-point ``down_revision`` before merging.

Revision ID: 0104
Revises: 0103a
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0104"
down_revision = "0103a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_destinations", sa.Column("min_severity", sa.String(), nullable=True))
    op.add_column("notification_destinations", sa.Column("repo_glob", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("notification_destinations", "repo_glob")
    op.drop_column("notification_destinations", "min_severity")
