"""Drop public_badge_scan(text), unused since 0113 and missing on some upgraded databases.

Revision ``0103`` first belonged to the worker grant now called ``0103a``. A database migrated in that window
records ``0103`` as applied, so it never created this function, and role provisioning then failed on its grant and
kept the API from starting. ``public_badge_state`` (0113) replaced it.

Schema change: drops one function. No table, column or data is touched.

Revision ID: 0124
Revises: 0123
"""

from alembic import op

revision = "0124"
down_revision = "0123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public_badge_scan(text)")


def downgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION public_badge_scan(p_login text)
        RETURNS TABLE (org_id integer, tenant_id integer, score integer, checks_json text)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
            SELECT o.id, o.tenant_id, s.score, s.checks_json
            FROM orgs o JOIN scan_results s ON s.tenant_id = o.tenant_id AND lower(s.owner) = lower(o.github_login)
            WHERE lower(o.github_login) = lower(p_login) AND o.badge_enabled
            ORDER BY s.created_at DESC, s.id DESC
            LIMIT 1
        $$;
        """
    )
    op.execute("REVOKE EXECUTE ON FUNCTION public_badge_scan(text) FROM PUBLIC")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT EXECUTE ON FUNCTION public_badge_scan(text) TO clevis_api;
            END IF;
        END
        $$;
        """
    )
