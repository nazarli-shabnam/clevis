"""Record the last health probe of each saved GitHub token (#1739).

Adds six nullable columns to ``saved_tokens``: ``health_status`` (ok | invalid | unknown),
``health_checked_at``, ``health_changed_at`` (when the status last changed), ``health_error``, ``expires_at`` (GitHub's token-expiration header) and ``scopes``
(the classic-PAT ``X-OAuth-Scopes`` header). They exist so Settings can show a token's health and the
notification feed can warn before it dies, without calling GitHub on every page view.

Data risk: none. Every column is nullable with no default, so ``ADD COLUMN`` is a catalogue-only change (no table
rewrite) and existing rows stay untouched (NULL = not probed yet; the first probe fills them). Downgrade drops
the columns and the probe results with them.

Numbering: written while #1699 and #1700 each also claimed ``0100`` off ``0099``. Whichever lands first keeps
its number; re-point ``down_revision`` at the new head (and renumber if needed) before merging this one.

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("saved_tokens", sa.Column("health_status", sa.String(), nullable=True))
    op.add_column("saved_tokens", sa.Column("health_checked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("saved_tokens", sa.Column("health_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("saved_tokens", sa.Column("health_error", sa.Text(), nullable=True))
    op.add_column("saved_tokens", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("saved_tokens", sa.Column("scopes", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("saved_tokens", "scopes")
    op.drop_column("saved_tokens", "expires_at")
    op.drop_column("saved_tokens", "health_error")
    op.drop_column("saved_tokens", "health_changed_at")
    op.drop_column("saved_tokens", "health_checked_at")
    op.drop_column("saved_tokens", "health_status")
