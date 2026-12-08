"""Allow memberships.source = 'pat' (a membership verified with a pasted token).

Schema change: widens the CHECK constraint ``ck_memberships_source`` from ('github', 'invite') to
('github', 'invite', 'pat').

Why: an org connected by pasting a PAT (``connect_admin_org_from_token``) was recorded as ``source = 'github'``,
so the GitHub sign-in reconcile, which asks the user's App token for the org list, could revoke it when that
list does not show the org. A 'pat' row is skipped by that reconcile and re-checked through the org's saved PAT
instead (``org_provisioning._reverify_pat_membership``), so admin rights still cannot outlive the GitHub grant.

Data risk: none. The new constraint accepts everything the old one did, so existing rows still satisfy it and
no row is rewritten; the table is small. Existing PAT-linked rows stay 'github' (and keep today's behavior) until
their role is next changed through the PAT path.

Downgrade: rows with source 'pat' are set back to 'github' (what they were before), then the old constraint is
restored.

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-06
"""

from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_memberships_source", "memberships", type_="check")
    op.create_check_constraint(
        "ck_memberships_source", "memberships", "source IN ('github', 'invite', 'pat')"
    )


def downgrade() -> None:
    op.execute("UPDATE memberships SET source = 'github' WHERE source = 'pat'")
    op.drop_constraint("ck_memberships_source", "memberships", type_="check")
    op.create_check_constraint(
        "ck_memberships_source", "memberships", "source IN ('github', 'invite')"
    )
