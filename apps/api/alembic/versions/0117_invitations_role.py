"""Add invitations.role: the role an invitation grants on acceptance (#1417).

``role TEXT NOT NULL DEFAULT 'member'``. Until now every invitation created a ``member`` and making someone an admin
took a second step after they accepted. An org admin can now choose ``member`` or ``admin`` when inviting; the choice
is stored here and applied by ``accept_invitation`` (which still never changes an existing membership).

Data risk: a constant default rewrites no rows (PostgreSQL 11+) and every existing invitation reads ``member``, which is
what it always granted. Downgrade drops the column, losing only the choice on invitations still pending (they would then
grant ``member``). No grant change: ``clevis_api`` holds table-level privileges on ``invitations``.

Numbering: off ``0112``, the head on main when this was written. Open PRs claim the numbers after it off the same head; whichever lands later renumbers and re-points ``down_revision``.

Revision ID: 0117
Revises: 0112
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0117"
down_revision = "0112"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invitations", sa.Column("role", sa.Text(), nullable=False, server_default="member"))


def downgrade() -> None:
    op.drop_column("invitations", "role")
