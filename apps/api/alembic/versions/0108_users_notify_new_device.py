"""Add users.notify_new_device: the per-account opt-out of the new-device sign-in email (#1405).

One NOT NULL boolean, defaulting to true, so every existing account keeps receiving the notice once SMTP is set up
(the other security notices -- password changed/reset, signed out everywhere, GitHub linked -- have no opt-out).

Data risk: none. The server default fills every existing row with true in one statement; no row is rewritten by
the application. Downgrade drops the column, so a user's opt-out is forgotten.

Numbering: follows ``0107`` (TOTP). Any other open PR that claims ``0108`` off ``0107`` must renumber and re-point
``down_revision`` before it merges.

Revision ID: 0108
Revises: 0107
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0108"
down_revision = "0107"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("notify_new_device", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("users", "notify_new_device")
