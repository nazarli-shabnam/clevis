"""Add users.notify_new_device: the per-account opt-out of the new-device sign-in email (#1405).

One NOT NULL boolean, defaulting to true, so every existing account keeps receiving the notice once SMTP is set up
(the other security notices -- password changed/reset, signed out everywhere, GitHub linked -- have no opt-out).

Data risk: none. The server default fills every existing row with true in one statement; no row is rewritten by
the application. Downgrade drops the column, so a user's opt-out is forgotten.

Revision ID: 0121
Revises: 0120
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0121"
down_revision = "0120"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("notify_new_device", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("users", "notify_new_device")
