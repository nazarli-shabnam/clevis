"""Per-destination alert filters: a minimum severity and a repo glob (#1350).

Adds two nullable columns to ``notification_destinations``: ``min_severity`` (low | medium | high | critical) and
``repo_glob`` (comma-separated case-insensitive globs). NULL on both = today's behaviour (every alert is sent), so
existing destinations are unchanged.

Data risk: none. Both columns are nullable with no default, so ``ADD COLUMN`` is a catalogue-only change (no table
rewrite) and existing rows stay untouched. Downgrade drops the columns and any filters set on them.

Numbering: written while #1857 and #1863 each also claimed ``0103`` off ``0102``. Whichever lands first keeps its
number; re-point ``down_revision`` at the new head (and renumber if needed) before merging this one.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_destinations", sa.Column("min_severity", sa.String(), nullable=True))
    op.add_column("notification_destinations", sa.Column("repo_glob", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("notification_destinations", "repo_glob")
    op.drop_column("notification_destinations", "min_severity")
