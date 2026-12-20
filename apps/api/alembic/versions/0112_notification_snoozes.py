"""Add notification_snoozes: snooze a notification kind or a repository for N days (#1289).

One new table: a row per (user, tenant, scope, target) with the ``until`` time, where ``scope`` is ``kind`` (a
notification kind, hidden from that user's feed) or ``repo`` (``owner/repo``, whose critical and SLA-breach alert
items are hidden). Expired rows are ignored when reading and replaced when the same target is snoozed again.
Per user, so it never changes what anyone else sees. Tenant-isolated with the usual RLS policy.

Data risk: none. A new empty table; nothing existing is touched. Downgrade drops it, which only ends the snoozes.

Numbering: off ``0107``. Open PRs also claim 0108-0111; whichever lands later renumbers and re-points ``down_revision``.

Revision ID: 0112
Revises: 0107
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0112"
down_revision = "0107"
branch_labels = None
depends_on = None

_TENANT_FILTER = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::int"


def upgrade() -> None:
    op.create_table(
        "notification_snoozes",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("scope", sa.String(), primary_key=True),
        sa.Column("target", sa.String(), primary_key=True),
        sa.Column("until", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("scope IN ('kind', 'repo')", name="ck_notification_snoozes_scope"),
    )
    op.execute(sa.text("ALTER TABLE notification_snoozes ENABLE ROW LEVEL SECURITY"))
    op.execute(sa.text("ALTER TABLE notification_snoozes FORCE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            f"CREATE POLICY tenant_isolation ON notification_snoozes USING ({_TENANT_FILTER}) "
            f"WITH CHECK ({_TENANT_FILTER})"
        )
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON notification_snoozes TO clevis_api;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.execute(sa.text("DROP POLICY IF EXISTS tenant_isolation ON notification_snoozes"))
    op.drop_table("notification_snoozes")
