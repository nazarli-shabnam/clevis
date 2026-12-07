"""Org-scoped RBAC dependencies.

Roles are resolved from the DB per request, since membership can change while a JWT is still valid.
"""

from dataclasses import dataclass
from typing import Literal

from fastapi import Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import Membership, Org, Tenant, get_db, set_session_tenant
from src.core.rate_limit import check_account_rate_limit
from src.repositories import audit_repo, installation_repo, org_repo, tenant_repo

_ROLE_RANK = {"member": 0, "admin": 1}


@dataclass
class OrgContext:
    org: Org
    membership: Membership


@dataclass
class PersonalTenantContext:
    tenant: Tenant


def set_tenant_session_context(db: Session, tenant_id: int, user_id: int) -> None:
    # Read by the RLS policies. The tenant goes through set_session_tenant so it follows the session across
    # commits (a request can commit more than once) and stays the single source of truth for app.tenant_id.
    # SET can't take bind params; both values are int PKs, so formatting them in is safe.
    set_session_tenant(db, tenant_id)
    db.execute(text(f"SET app.user_id = {int(user_id)}"))


def audit_tenant(db: Session, user_id: int, owner: str) -> int:
    """Resolve, and set as session context, the tenant for a ``/me/repos/{owner}/...`` audit row.

    The owner's org tenant if the caller is a member, else the caller's personal tenant. Never
    ``None``: audit_logs RLS is strict equality, so a NULL-tenant insert would fail.
    """
    org = org_repo.get_by_login_ci(db, owner)
    if org is not None:
        org = org_repo.ensure_tenant_linked(db, org)
        if tenant_repo.get_membership(db, org.tenant_id, user_id) is not None:
            set_tenant_session_context(db, org.tenant_id, user_id)
            return org.tenant_id
    tenant_id = tenant_repo.ensure_personal_tenant(db, user_id).id
    set_tenant_session_context(db, tenant_id, user_id)
    return tenant_id


# An outsider's writes against a connected org's repos are recorded in that org's audit log; this bounds how
# many one account can add to it (the limiter answers 429, so the write itself is refused past the limit).
_OUTSIDER_WRITES_PER_MINUTE = 30


def audit_write_tenant(db: Session, user_id: int, owner: str) -> int:
    """Like audit_tenant, for a *write* made through ``/me/repos/{owner}/...``. Returns the same tenant id.

    The addition: when the caller does not belong to the connected org that owns the repo (they act with their
    own token), the session is marked so that audit_repo.write also records each audit row in the org's own
    log (flagged ``outsider``). That is all it does: the returned id, and so every job, notification and read
    that uses it, stays the caller's personal tenant, and the session's RLS context is never the org's.
    Bounded per account and org so it cannot be used to fill an org's log."""
    tenant_id = audit_tenant(db, user_id, owner)
    org = org_repo.get_by_login_ci(db, owner)
    if org is not None:
        org = org_repo.ensure_tenant_linked(db, org)
        if org.tenant_id != tenant_id:  # audit_tenant fell back to the personal tenant: an outsider
            check_account_rate_limit(f"outsider-write:{user_id}:{org.id}", max_requests=_OUTSIDER_WRITES_PER_MINUTE)
            db.info[audit_repo.OUTSIDER_MIRROR_KEY] = (tenant_id, org.tenant_id)
    return tenant_id


def resolve_org_role(db: Session, org_login: str, user_id: int, min_role: Literal["member", "admin"]) -> OrgContext | None:
    """Non-raising form of require_org_role's check: None on missing org or insufficient role.

    Shared with installations.sync_org_installation so the two can't drift. Case-insensitive,
    since GitHub logins are unique regardless of case.
    """
    org = org_repo.get_by_login_ci(db, org_login)
    if org is None:
        return None
    # tenant_id is nullable on legacy rows; self-heal it before the role lookup reads `memberships`.
    org = org_repo.ensure_tenant_linked(db, org)
    membership = tenant_repo.get_membership(db, org.tenant_id, user_id)
    if membership is None or _ROLE_RANK.get(membership.role, -1) < _ROLE_RANK[min_role]:
        return None
    set_tenant_session_context(db, org.tenant_id, user_id)
    return OrgContext(org=org, membership=membership)


def require_org_role(min_role: Literal["member", "admin"]):
    """Dependency factory: 404 if org_login (path param) isn't connected, or the current user isn't a member
    of it (the same answer for both, so the route can't be used to learn which orgs are connected); 403 only
    for a member who is below min_role."""

    def dependency(
        org_login: str,
        db: Session = Depends(get_db),
        user: UserOut = Depends(require_auth),
    ) -> OrgContext:
        ctx = resolve_org_role(db, org_login, user.id, min_role)
        if ctx is not None:
            return ctx
        org = org_repo.get_by_login_ci(db, org_login)
        if org is not None:
            org = org_repo.ensure_tenant_linked(db, org)
            if tenant_repo.get_membership(db, org.tenant_id, user.id) is not None:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Org access required")
        # An org that is not connected and one the caller does not belong to get the identical answer below.
        if installation_repo.get_for_user(db, user.id, org_login) is not None:
            # The caller connected the App on this personal account: it is connected, just not an org.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"'{org_login}' is your personal account, which Clevis shows in personal scope. This "
                    "page works for organization accounts only."
                ),
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"'{org_login}' isn't connected to Clevis yet — sign in with GitHub or "
                "install the GitHub App for this org first. A pasted personal access token "
                "connects the org only if it has read:org scope and GitHub confirms you "
                "administer it."
            ),
        )

    return dependency


def require_personal_tenant(
    db: Session = Depends(get_db),
    user: UserOut = Depends(require_auth),
) -> PersonalTenantContext:
    """Dependency for routes scoped to the caller's own personal tenant.

    Not for /me/... routes whose `owner` can resolve to an org tenant (see resolve_owner_token);
    wiring those is deferred."""
    tenant = tenant_repo.ensure_personal_tenant(db, user.id)
    set_tenant_session_context(db, tenant.id, user.id)
    return PersonalTenantContext(tenant=tenant)


def assert_owner_matches_org(owner: str, ctx: OrgContext) -> None:
    """Raises 403 if a repo-level `owner` path/body value doesn't match the org context
    require_org_role already resolved — keeps an org-scoped route from acting on a
    GitHub owner outside the org the caller was authorized for."""
    if owner.lower() != ctx.org.github_login.lower():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="owner must match the org in the URL")
