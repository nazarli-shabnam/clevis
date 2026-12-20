"""Add TOTP two-factor columns to users (#1509).

Four nullable columns on ``users``: ``totp_secret_enc`` (the base32 secret, Fernet-encrypted with
``JOB_SECRET_KEY`` like the other stored secrets), ``totp_enabled_at`` (NULL = two-factor off; set once the user
confirmed a code), ``totp_last_step`` (the newest 30 s step already accepted, so a code cannot be replayed) and
``totp_recovery_hashes`` (JSON list of SHA-256 hashes of the unused single-use recovery codes).

Data risk: none. Nullable columns with no default touch no existing row; every account keeps signing in as before.
Downgrade drops the columns, which turns two-factor off for everyone who enabled it (their recovery codes and
secrets are lost; they re-enrol).

Numbering: stacked on ``0106`` (users.disabled_at, PR #1894). This PR targets that branch until it merges.

Revision ID: 0107
Revises: 0106
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0107"
down_revision = "0106"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("totp_secret_enc", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("totp_enabled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("totp_last_step", sa.BigInteger(), nullable=True))
    op.add_column("users", sa.Column("totp_recovery_hashes", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    for column in ("totp_recovery_hashes", "totp_last_step", "totp_enabled_at", "totp_secret_enc"):
        op.drop_column("users", column)
