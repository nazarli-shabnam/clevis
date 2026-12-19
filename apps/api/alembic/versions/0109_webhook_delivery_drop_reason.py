"""Add webhook_deliveries.drop_reason and drop_error: why the event consumer gave up on a delivery (#1415).

Two nullable text columns. When the worker's event consumer marks a delivery ``dropped`` (malformed payload, missing
required fields, too many failed attempts) it now also records a short machine-readable ``drop_reason`` and a short,
token-redacted ``drop_error`` (the last error or the missing field). Org admins read them in the ingestion-health
card and can reprocess a dropped delivery (``POST /orgs/{org}/webhook-deliveries/{id}/reprocess``), which clears both.

Data risk: none. Nullable columns with no default touch no existing row; deliveries dropped before this migration keep
NULL (shown as "reason not recorded"). Downgrade drops both columns, which only loses the explanation. No grants change:
``clevis_api`` and ``clevis_worker`` hold table-level privileges on ``webhook_deliveries``, so they cover new columns.

Numbering: follows ``0107`` (TOTP). Open PRs #1905 and #1910 each also claim ``0108`` off ``0107``; this file takes ``0109`` so
the three do not share a number, but until those land its ``down_revision`` is ``0107`` too. Whichever merges last
must re-point ``down_revision`` to the real head, and renumber if it still collides.

Revision ID: 0109
Revises: 0107
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0109"
down_revision = "0107"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("webhook_deliveries", sa.Column("drop_reason", sa.String(), nullable=True))
    op.add_column("webhook_deliveries", sa.Column("drop_error", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("webhook_deliveries", "drop_error")
    op.drop_column("webhook_deliveries", "drop_reason")
