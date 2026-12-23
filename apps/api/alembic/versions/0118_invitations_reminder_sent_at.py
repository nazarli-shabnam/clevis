"""Add invitations.reminder_sent_at: the once-only marker for the pre-expiry reminder email (#1527).

One nullable column, ``reminder_sent_at TIMESTAMPTZ``. NULL means a reminder is still owed; the invitation-reminder
sweep stamps it before emailing an invitee whose pending invitation expires within 24 hours, so a reminder is sent
at most once per link. Reissuing an invitation (new token, new lifetime) clears it again, and a new or reissued
invitation whose lifetime is a day or less is stamped at creation, since a reminder would be sent at once.

Backfill: every invitation that is pending now is stamped, so the upgrade does not email invitees who were invited
under the old rules. Rows hidden by row-level security from the migration role are simply left NULL (at worst they
get one reminder).

Data risk: adding a nullable column rewrites no row (PostgreSQL 11+); the UPDATE only touches pending invitations.
Downgrade drops the column, losing only the marker. No grant change: ``clevis_api`` holds table-level privileges on
``invitations``, which cover a new column.

Numbering: off ``0116``, the head on main when this was written. Open PRs also claim 0114, 0115 and 0117; whichever
lands later renumbers and re-points ``down_revision``.

Revision ID: 0118
Revises: 0116
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op

revision = "0118"
down_revision = "0116"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invitations", sa.Column("reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE invitations SET reminder_sent_at = now() WHERE status = 'pending'")


def downgrade() -> None:
    op.drop_column("invitations", "reminder_sent_at")
