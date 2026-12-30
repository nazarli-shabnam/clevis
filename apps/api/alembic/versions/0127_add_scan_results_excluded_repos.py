"""Store which repositories each scan left out (#2148).

Schema change: one nullable column, no backfill, no existing data touched. NULL = unknown (scans stored before this).

Revision ID: 0127
Revises: 0126
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0127"
down_revision = "0126"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("scan_results", sa.Column("excluded_repos", postgresql.ARRAY(sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column("scan_results", "excluded_repos")
