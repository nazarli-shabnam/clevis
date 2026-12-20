"""Add users.notify_new_device: the per-account opt-out of the new-device sign-in email (#1405).

One NOT NULL boolean, defaulting to true, so every existing account keeps receiving the notice once SMTP is set up
(the other security notices -- password changed/reset, signed out everywhere, GitHub linked -- have no opt-out).

Data risk: none. The server default fills every existing row with true in one statement; no row is rewritten by
the application. Downgrade drops the column, so a user's opt-out is forgotten.

Numbering: off ``0112``, the head on main when this was written. Open PRs claim the numbers after it off the same head; whichever lands later renumbers and re-points ``down_revision``.

Revision ID: 0114
Revises: 0112
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0114"
down_revision = "0112"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("notify_new_device", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("users", "notify_new_device")
