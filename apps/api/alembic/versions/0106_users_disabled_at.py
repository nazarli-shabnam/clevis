"""Add users.disabled_at: a workspace admin can disable an account (#1510).

One nullable column. NULL = active; a timestamp = disabled since then. A disabled account cannot start a session
(password, reset, GitHub sign-in) and ``require_auth`` rejects any token it still holds; disabling also bumps
``token_version`` and clears the account's session list, so existing sessions end at once. Nothing else about the
account changes, and enabling clears the column.

Data risk: none. A nullable column with no default touches no existing row; every account stays active. Downgrade
drops the column, so accounts disabled at that moment become active again.

Numbering: follows ``0105`` (repo owners). Any other open PR that claims ``0106`` off ``0105`` must renumber and
re-point ``down_revision`` before it merges.

Revision ID: 0106
Revises: 0105
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op

revision = "0106"
down_revision = "0105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "disabled_at")
