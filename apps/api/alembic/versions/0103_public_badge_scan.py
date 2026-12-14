"""Add public_badge_scan(login): the badge's newest scan with its checks, so lapsed waivers can be applied (#1385).

``public_badge_score`` (0049) returns only the stored score, which keeps the lift from a waiver after the waiver has
expired or been revoked. The badge route is unauthenticated and has no tenant context, so, like 0049, one narrow
SECURITY DEFINER lookup does the single read it needs: ``public_badge_scan(login)`` returns the same newest scan row
(same opt-in ``badge_enabled`` gate, same ordering) plus ``org_id``, ``tenant_id`` and ``checks_json``. The route then
re-applies the tenant's *current* waivers in Python with the same ``tally`` formula the scan uses.

Schema change: adds one function and its grants. No table, column or data is touched. ``public_badge_score`` is
left in place (nothing calls it any more, but dropping it would break a mixed-version rollout). Downgrade drops
the new function only.

Numbering: written while #1857 also claims ``0103`` off ``0102``. Whichever lands first keeps its number;
re-point ``down_revision`` at the new head (and renumber if needed) before merging the other.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION public_badge_scan(p_login text)
        RETURNS TABLE (org_id integer, tenant_id integer, score integer, checks_json text)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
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


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public_badge_scan(text)")
