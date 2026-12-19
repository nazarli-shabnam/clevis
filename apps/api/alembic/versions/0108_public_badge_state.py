"""Add public_badge_state(login): the badge's org and newest scan, also when it has none (#1413).

``public_badge_scan`` (0103) joins ``scan_results``, so an org that enabled its badge but has not been scanned yet
returns no row, which the route cannot tell from an org that never enabled it or does not exist. The badge needs the
difference (a valid "score unknown" image for the first, 404 for the others) and the scan's timestamp for an optional
"Nd ago" label. Like 0049/0103 the route is unauthenticated with no tenant context, so one narrow SECURITY DEFINER
lookup does the single read: same opt-in ``badge_enabled`` gate and same ordering as ``public_badge_scan``, but a
LEFT JOIN so an enabled org with no scan still returns its row (with a NULL score), plus the scan's ``created_at``.

Schema change: adds one function and its grants. No table, column or data is touched. ``public_badge_scan`` is left
in place (dropping it would break a mixed-version rollout). Downgrade drops the new function only.

Numbering: written while #1405 also claims ``0108`` off ``0107``. Whichever lands first keeps its number; re-point
``down_revision`` at the new head (and renumber) before merging the other.

Revision ID: 0108
Revises: 0107
Create Date: 2026-12-20
"""

from alembic import op

revision = "0108"
down_revision = "0107"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION public_badge_state(p_login text)
        RETURNS TABLE (org_id integer, tenant_id integer, score integer, checks_json text, scanned_at timestamptz)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT o.id, o.tenant_id, s.score, s.checks_json, s.created_at
            FROM orgs o
            LEFT JOIN LATERAL (
                SELECT r.score, r.checks_json, r.created_at
                FROM scan_results r
                WHERE r.tenant_id = o.tenant_id AND lower(r.owner) = lower(o.github_login)
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT 1
            ) s ON true
            WHERE lower(o.github_login) = lower(p_login) AND o.badge_enabled
            LIMIT 1
        $$;
        """
    )
    op.execute("REVOKE EXECUTE ON FUNCTION public_badge_state(text) FROM PUBLIC")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT EXECUTE ON FUNCTION public_badge_state(text) TO clevis_api;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public_badge_state(text)")
