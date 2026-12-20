"""Let clevis_worker re-key a backfilled repo_events row to its webhook delivery id.

When the event consumer processes a webhook whose event the install-time or gap-heal backfill already stored
(under a ``backfill:<id>`` delivery id), it re-keys that row to the webhook's delivery id instead of inserting
a second one, so the event is counted once (issue #1388). 0036 gave the worker ``SELECT, INSERT`` on
``repo_events``; this adds ``UPDATE`` on the ``delivery_id`` column only, so the worker still cannot rewrite
``tenant_id``, ``repo``, ``actor`` or any other column.

Privilege change only: no data or schema change. Guarded on the role existing, so a deployment without
``WORKER_DB_PASSWORD`` (no ``clevis_worker``) is unaffected. Downgrade revokes the column grant again.

Revision ID: 0103a
Revises: 0103

Numbering: two migrations were both numbered 0103 (this one, #1857, and public_badge_scan, #1385), which gave Alembic two
heads. This one now follows public_badge_scan and is ``0103a``; 0104 follows it.
Create Date: 2026-12-13
"""

from alembic import op

revision = "0103a"
down_revision = "0103"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_worker') THEN
                GRANT UPDATE (delivery_id) ON repo_events TO clevis_worker;
            END IF;
        END
        $$;
        """
    )
    # The worker's tests run as clevis_api in CI (see docs/self-hosting.md), so it needs the same grant.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT UPDATE (delivery_id) ON repo_events TO clevis_api;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_worker') THEN
                REVOKE UPDATE (delivery_id) ON repo_events FROM clevis_worker;
            END IF;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                REVOKE UPDATE (delivery_id) ON repo_events FROM clevis_api;
            END IF;
        END
        $$;
        """
    )
