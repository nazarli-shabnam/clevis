"""Add background_loop_status: the last tick and last error of each API background loop (#1600).

Schema change: one new table, no existing table or data touched. The API runs a dozen periodic loops; when one starts
failing the only symptom was stale data and a log line. ``run_sweep_loop`` now upserts one row per loop label after
every tick and the workspace-admin Ingestion health view reads them. Instance-wide, so no tenant column and no RLS
(like ``revoked_tokens``). Only the API role needs access; the worker never touches it.

Revision ID: 0120
Revises: 0119
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op

revision = "0120"
down_revision = "0119"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "background_loop_status",
        sa.Column("label", sa.String(), primary_key=True),
        sa.Column("last_tick_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT SELECT, INSERT, UPDATE ON background_loop_status TO clevis_api;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_table("background_loop_status")
