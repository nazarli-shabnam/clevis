"""Add repo_owners: who owns each repository, from CODEOWNERS (#1351).

One new table, ``repo_owners``: one row per (tenant, repository) with the owners found in the repository's CODEOWNERS
file (``owners`` JSON list; empty = looked and found none), ``source`` and ``synced_at``. Filled by an API sweep that
uses installation tokens only; read by the Repositories page for an Owner column and filter. Tenant-isolated with the
usual RLS policy. ``clevis_api`` gets SELECT/INSERT/UPDATE/DELETE (DELETE because account deletion issues
``DELETE ... WHERE tenant_id`` against every tenant table). Not purged on app uninstall: rows are plain names and
are replaced on the next sync.

Data risk: none. A new empty table; nothing existing is touched. Downgrade drops it and the derived owners with it
(they are rebuilt by the next sweep).

Numbering: written while #1857, #1863 and #1875 each also claimed ``0103`` off ``0102``. Whichever lands first keeps
its number; re-point ``down_revision`` at the new head (and renumber if needed) before merging this one.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None

_TENANT_FILTER = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::int"


def upgrade() -> None:
    op.create_table(
        "repo_owners",
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), primary_key=True),
        sa.Column("repo", sa.String(), primary_key=True),
        sa.Column("owners", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("source", sa.String(), nullable=False, server_default=sa.text("'codeowners'")),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.execute(sa.text("ALTER TABLE repo_owners ENABLE ROW LEVEL SECURITY"))
    op.execute(sa.text("ALTER TABLE repo_owners FORCE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(f"CREATE POLICY tenant_isolation ON repo_owners USING ({_TENANT_FILTER}) WITH CHECK ({_TENANT_FILTER})")
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON repo_owners TO clevis_api;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_table("repo_owners")
