"""Add api_tokens.creator_departed_at: set when a token's creator deletes their account.

Deleting the account sets created_by_user_id to NULL, which reads as "unknown creator" and takes the token out of
both the "creator left" flag and the revoke-on-leave policy. One nullable column; no existing row changes, and
tokens whose creator was deleted before this stay unknown.

Revision ID: 0123
Revises: 0122
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "0123"
down_revision = "0122"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_tokens", sa.Column("creator_departed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("api_tokens", "creator_departed_at")
