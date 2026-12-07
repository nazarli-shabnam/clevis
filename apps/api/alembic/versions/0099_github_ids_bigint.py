"""Widen the remaining GitHub id columns from integer to bigint (#1689).

GitHub ids are 64-bit on GitHub's side. Newer tables already store them as ``bigint`` (installation, account
and user ids in ``pending_installations``, 0086; repo ids in ``repo_move_edges``, 0090), but three older
columns are ``integer`` and would reject an id above 2147483647:

* ``github_installations.installation_id`` (0001)
* ``users.github_user_id`` (0007)
* ``webhook_deliveries.installation_id`` (0034)

``resolve_installation_tenant_id(integer)`` (0035) takes the same id, so it is replaced by a ``bigint``
version with the same body, the same ``REVOKE ... FROM PUBLIC`` and the same conditional grant to
``clevis_api``. Callers pass a plain parameter, which Postgres casts to ``bigint`` implicitly, so no
application code changes. ``docker/provision-api-role-existing-deployment.sh`` grants whichever signature
exists, so it works before and after this migration.

Data risk: none for the values (integer to bigint is lossless). ``ALTER COLUMN ... TYPE bigint`` rewrites
each table and its indexes under an ACCESS EXCLUSIVE lock. ``users`` and ``github_installations`` are small;
``webhook_deliveries`` holds up to ``retention_webhook_deliveries_days`` (default 30) of deliveries, so on a
busy instance expect a pause of webhook ingestion while the migration runs, before the API starts serving.
A delivery GitHub could not hand over during that pause is NOT retried by GitHub, and the requeue sweep only
recovers deliveries Clevis had already stored: afterwards, open the GitHub App's Advanced tab (Recent deliveries)
and redeliver the failed ones; GitHub keeps them for three days.

Downgrade narrows the columns back to integer and restores the integer function. It fails if a stored id no
longer fits in integer, which is the case this migration exists for.

Revision ID: 0099
Revises: 0098
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from alembic import op

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None

_COLUMNS = [
    ("github_installations", "installation_id"),
    ("users", "github_user_id"),
    ("webhook_deliveries", "installation_id"),
]


def _create_lookup_fn(arg_type: str) -> None:
    op.execute(
        f"""
        CREATE FUNCTION resolve_installation_tenant_id(p_installation_id {arg_type})
        RETURNS integer
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT tenant_id FROM github_installations
            WHERE installation_id = p_installation_id
            LIMIT 1
        $$;
        """
    )
    op.execute(
        f"REVOKE EXECUTE ON FUNCTION resolve_installation_tenant_id({arg_type}) FROM PUBLIC"
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_api') THEN
                GRANT EXECUTE ON FUNCTION resolve_installation_tenant_id({arg_type}) TO clevis_api;
            END IF;
        END
        $$;
        """
    )


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.alter_column(
            table,
            column,
            type_=sa.BigInteger(),
            existing_type=sa.Integer(),
            existing_nullable=True,
        )
    op.execute("DROP FUNCTION IF EXISTS resolve_installation_tenant_id(integer)")
    _create_lookup_fn("bigint")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS resolve_installation_tenant_id(bigint)")
    _create_lookup_fn("integer")
    for table, column in reversed(_COLUMNS):
        op.alter_column(
            table,
            column,
            type_=sa.Integer(),
            existing_type=sa.BigInteger(),
            existing_nullable=True,
        )
