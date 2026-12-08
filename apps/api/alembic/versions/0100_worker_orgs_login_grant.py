"""Let the worker read orgs.github_login, so it can check a job's account login against the job's tenant.

Schema change: a column-level grant only; no table, column or row changes. When the ``clevis_worker`` role exists
it gets ``SELECT (github_login) ON orgs`` (it already has ``SELECT (tenant_id, revoke_tokens_on_creator_leave)``
from 0089). The worker's ``process_job`` uses it to refuse a job whose payload ``account_login`` / ``org_login``
is not the login of the org that owns ``jobs.tenant_id``: a payload names the account the job's GitHub token acts
on, and the handlers write under its tenant, so the two must agree. When the worker runs as the database owner
nothing is needed, and a worker started before this migration has run skips the check (it treats the missing
privilege as "cannot verify", never as a failure).

Data risk: none. Downgrade revokes the grant.

Revision ID: 0100
Revises: 0099
Create Date: 2026-12-06
"""

from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None


def _for_worker(verb: str, preposition: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'clevis_worker') THEN
                {verb} SELECT (github_login) ON orgs {preposition} clevis_worker;
            END IF;
        END
        $$;
        """
    )


def upgrade() -> None:
    _for_worker("GRANT", "TO")


def downgrade() -> None:
    _for_worker("REVOKE", "FROM")
