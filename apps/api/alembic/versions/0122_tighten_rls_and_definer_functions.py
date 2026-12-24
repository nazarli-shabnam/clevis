"""Tighten Row-Level Security and the SECURITY DEFINER functions.

Policy and privilege changes only: no table, column or row is touched.

* memberships / github_installations: a user's own id still lets them read, change and delete their rows, but
  INSERT (and the new value of an UPDATE) now needs the row's tenant in app.tenant_id.
* saved_tokens: rows are visible and writable to their tenant and to a workspace admin, no longer to every
  context. Rows with no tenant are visible without a tenant context, or to a workspace admin.
* orgs: reads stay open (a login is resolved to its tenant before there is a context); UPDATE and DELETE need
  the org's tenant.
* scan_results: readable by the row's tenant, by the user who ran the scan, and by an org for scans its current
  members ran; UPDATE and DELETE need the tenant.
* clevis_api loses UPDATE and DELETE on audit_logs.
* Every SECURITY DEFINER function gets pg_temp last in its search_path, so a temporary table cannot shadow a
  real one inside it.

Revision ID: 0122
Revises: 0121
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "0122"
down_revision = "0121"
branch_labels = None
depends_on = None

_TENANT = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::int"
_NO_TENANT = "NULLIF(current_setting('app.tenant_id', true), '') IS NULL"
_USER_ID = "NULLIF(current_setting('app.user_id', true), '')::int"
_ADMIN = f"EXISTS (SELECT 1 FROM users u WHERE u.id = {_USER_ID} AND u.is_workspace_admin)"
_SELF_COLUMNS = {"memberships": "user_id", "github_installations": "owner_user_id"}


def _run(sql: str) -> None:
    op.execute(sa.text(sql))


def upgrade() -> None:
    for table, column in _SELF_COLUMNS.items():
        own = f"{_TENANT} OR {column} = {_USER_ID}"
        _run(f"DROP POLICY tenant_isolation ON {table}")
        _run(f"CREATE POLICY tenant_isolation ON {table} FOR SELECT USING ({own})")
        _run(f"CREATE POLICY tenant_insert ON {table} FOR INSERT WITH CHECK ({_TENANT})")
        _run(f"CREATE POLICY tenant_update ON {table} FOR UPDATE USING ({own}) WITH CHECK ({_TENANT})")
        _run(f"CREATE POLICY tenant_delete ON {table} FOR DELETE USING ({own})")

    token_rows = f"(tenant_id IS NULL AND {_NO_TENANT}) OR {_TENANT} OR {_ADMIN}"
    _run("DROP POLICY tenant_isolation ON saved_tokens")
    _run(
        f"CREATE POLICY tenant_isolation ON saved_tokens USING ({token_rows}) "
        f"WITH CHECK (tenant_id IS NULL OR {_TENANT} OR {_ADMIN})"
    )

    _run("DROP POLICY tenant_isolation ON orgs")
    _run("CREATE POLICY tenant_isolation ON orgs FOR SELECT USING (true)")
    _run(f"CREATE POLICY tenant_insert ON orgs FOR INSERT WITH CHECK (tenant_id IS NULL OR {_TENANT})")
    _run(
        f"CREATE POLICY tenant_update ON orgs FOR UPDATE USING (tenant_id IS NULL OR {_TENANT}) "
        f"WITH CHECK (tenant_id IS NULL OR {_TENANT})"
    )
    _run(f"CREATE POLICY tenant_delete ON orgs FOR DELETE USING (tenant_id IS NULL OR {_TENANT})")

    visible = (
        f"{_TENANT} OR scanned_by_user_id = {_USER_ID} OR scanned_by_user_id IN "
        f"(SELECT m.user_id FROM memberships m WHERE m.{_TENANT})"
    )
    _run("DROP POLICY tenant_isolation ON scan_results")
    _run(f"CREATE POLICY tenant_isolation ON scan_results FOR SELECT USING ({visible})")
    _run(f"CREATE POLICY tenant_insert ON scan_results FOR INSERT WITH CHECK ({_TENANT})")
    _run(f"CREATE POLICY tenant_update ON scan_results FOR UPDATE USING ({_TENANT}) WITH CHECK ({_TENANT})")
    _run(f"CREATE POLICY tenant_delete ON scan_results FOR DELETE USING ({_TENANT})")

    _run(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clevis_api') THEN "
        "REVOKE UPDATE, DELETE ON audit_logs FROM clevis_api; END IF; END $$"
    )
    _set_definer_search_path("pg_catalog, public, pg_temp")


def _set_definer_search_path(path: str) -> None:
    _run(
        "DO $$ DECLARE f regprocedure; BEGIN "
        "FOR f IN SELECT p.oid::regprocedure FROM pg_proc p "
        "WHERE p.prosecdef AND p.pronamespace = 'public'::regnamespace LOOP "
        f"EXECUTE format('ALTER FUNCTION %s SET search_path = {path}', f); "
        "END LOOP; END $$"
    )


def downgrade() -> None:
    _set_definer_search_path("public")
    _run(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clevis_api') THEN "
        "GRANT UPDATE, DELETE ON audit_logs TO clevis_api; END IF; END $$"
    )
    for table in ("orgs", "scan_results", *_SELF_COLUMNS):
        for name in ("tenant_insert", "tenant_update", "tenant_delete"):
            _run(f"DROP POLICY {name} ON {table}")
    for table in ("orgs", "saved_tokens", "scan_results", *_SELF_COLUMNS):
        _run(f"DROP POLICY tenant_isolation ON {table}")

    for table in ("orgs", "saved_tokens"):
        _run(f"CREATE POLICY tenant_isolation ON {table} USING (true) WITH CHECK (tenant_id IS NULL OR {_TENANT})")
    _run(f"CREATE POLICY tenant_isolation ON scan_results USING (true) WITH CHECK ({_TENANT})")
    for table, column in _SELF_COLUMNS.items():
        own = f"{_TENANT} OR {column} = {_USER_ID}"
        _run(f"CREATE POLICY tenant_isolation ON {table} USING ({own}) WITH CHECK ({own})")
