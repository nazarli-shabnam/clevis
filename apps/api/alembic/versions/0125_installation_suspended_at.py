"""Record when GitHub suspended an App installation, so org admins can be told (#2088).

Schema change: one nullable column, no backfill, no data touched.

Revision ID: 0125
Revises: 0124
"""

import sqlalchemy as sa
from alembic import op

revision = "0125"
down_revision = "0124"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("github_installations", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("github_installations", "suspended_at")
