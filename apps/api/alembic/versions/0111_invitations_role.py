"""Add invitations.role: the role an invitation grants on acceptance (#1417).

``role TEXT NOT NULL DEFAULT 'member'``. Until now every invitation created a ``member`` and making someone an admin
took a second step after they accepted. An org admin can now choose ``member`` or ``admin`` when inviting; the choice
is stored here and applied by ``accept_invitation`` (which still never changes an existing membership).

Data risk: a constant default rewrites no rows (PostgreSQL 11+) and every existing invitation reads ``member``, which is
what it always granted. Downgrade drops the column, losing only the choice on invitations still pending (they would then
grant ``member``). No grant change: ``clevis_api`` holds table-level privileges on ``invitations``.

Numbering: follows ``0107``. Open PRs claim ``0108`` (#1905, #1910), ``0109`` (#1914) and ``0110`` (#1915), all off
``0107``; this file takes ``0111``. Whichever merges last must re-point ``down_revision`` to the real head.

Revision ID: 0111
Revises: 0107
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0111"
down_revision = "0107"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invitations", sa.Column("role", sa.Text(), nullable=False, server_default="member"))


def downgrade() -> None:
    op.drop_column("invitations", "role")
