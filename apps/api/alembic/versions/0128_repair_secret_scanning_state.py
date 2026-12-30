"""Repair secret-scanning alerts stored with an empty state (#2059).

GitHub's webhook alert has no `state`, so the worker stored ''. No schema change: only those rows are updated,
to `resolved` when they carry a resolution and `open` otherwise. Rows older than a week are stamped as already
announced so the upgrade does not replay history; newer ones are announced by the next alert sweep.

Revision ID: 0128
Revises: 0127
"""

import sqlalchemy as sa
from alembic import op

revision = "0128"
down_revision = "0127"
branch_labels = None
depends_on = None


def _repair() -> None:
    op.execute(
        sa.text(
            "UPDATE security_alerts SET "
            "state = CASE WHEN details->>'resolution' IS NULL THEN 'open' ELSE 'resolved' END, "
            "alert_notified_at = CASE WHEN alert_notified_at IS NULL AND ingested_at < now() - interval '7 days' "
            "THEN now() ELSE alert_notified_at END "
            "WHERE kind = 'secret_scanning' AND state = ''"
        )
    )


def upgrade() -> None:
    # FORCE RLS would hide every row from a table owner that is not a superuser.
    op.execute(sa.text("ALTER TABLE security_alerts NO FORCE ROW LEVEL SECURITY"))
    _repair()
    op.execute(sa.text("ALTER TABLE security_alerts FORCE ROW LEVEL SECURITY"))


def downgrade() -> None:
    pass  # the empty state was never meaningful
