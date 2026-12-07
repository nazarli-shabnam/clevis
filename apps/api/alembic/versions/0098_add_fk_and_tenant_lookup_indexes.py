"""Add the missing indexes on foreign-key and tenant_id columns (#1689).

Six columns that are filtered on, or referenced by a foreign key, had no index that starts with them:

* ``memberships (user_id)``: "which tenants is this user in" runs on every authenticated request; the
  ``(tenant_id, user_id)`` unique constraint leads with ``tenant_id`` and cannot serve it.
* ``invitations (tenant_id)`` and ``github_installations (tenant_id)``: tenant-scoped reads and the RLS
  policies filter on ``tenant_id``.
* ``api_tokens (created_by_user_id)``, ``revoked_tokens (user_id)``, ``scan_results (scanned_by_user_id)``:
  foreign keys to ``users`` (``SET NULL`` / ``CASCADE`` / plain). Deleting a user makes Postgres look up
  the referencing rows, which without an index is a full scan of each table.

Data risk: none. This only creates indexes; no rows, columns or constraints change. None is UNIQUE. A plain
``CREATE INDEX`` blocks writes to its table while it builds; these tables are small next to ``audit_logs``
or ``repo_events``, so the pause is short. ``CONCURRENTLY`` is not used for the same reason as in 0072
(``env.py`` runs every pending migration in one transaction).

Downgrade drops the six indexes.

Revision ID: 0098
Revises: 0097
Create Date: 2026-11-29
"""

from alembic import op

revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None

_INDEXES = [
    ("ix_memberships_user_id", "memberships", ["user_id"]),
    ("ix_invitations_tenant_id", "invitations", ["tenant_id"]),
    ("ix_github_installations_tenant_id", "github_installations", ["tenant_id"]),
    ("ix_api_tokens_created_by_user_id", "api_tokens", ["created_by_user_id"]),
    ("ix_revoked_tokens_user_id", "revoked_tokens", ["user_id"]),
    ("ix_scan_results_scanned_by_user_id", "scan_results", ["scanned_by_user_id"]),
]


def upgrade() -> None:
    for name, table, columns in _INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _columns in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
