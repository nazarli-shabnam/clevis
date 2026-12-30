"""Keep revoked waivers, with who revoked them and when, instead of deleting them (#2111).

Schema change: two nullable columns, no backfill, no data touched. Waivers revoked before this migration were
deleted and stay only in the audit log.

Revision ID: 0126
Revises: 0125
"""

import sqlalchemy as sa
from alembic import op

revision = "0126"
down_revision = "0125"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("check_waivers", sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("check_waivers", sa.Column("revoked_by", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("check_waivers", "revoked_by")
    op.drop_column("check_waivers", "revoked_at")
