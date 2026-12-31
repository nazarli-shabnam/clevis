"""Who has Clevis access to an org, and what an org admin can do about it.

GitHub-sourced memberships mirror the person's GitHub org status and are rewritten by every GitHub
reconciliation, so a manual change would not last: they are listed but read-only. Invite-sourced ones
(an accepted email invitation, e.g. a contractor) are Clevis's own grant, so an org admin may change their
role or remove them. They may also manage token-sourced grants (``pat``) unless the org has an App installation
and the member has a linked GitHub account. The last admin can never be removed or demoted. Every change is audited."""

import re
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import Membership, User, get_db
from src.core.path_params import RowId
from src.core.rate_limit import check_account_rate_limit
from src.core.rbac import OrgContext, require_org_role
from src.repositories import audit_repo, installation_repo, tenant_repo
from src.services import access_review
from src.services.evidence_bundle import ROSTER_LIMIT, to_csv

router = APIRouter()


class OrgMembershipOut(BaseModel):
    user_id: int
    email: str
    name: str | None
    github_login: str | None
    role: Literal["member", "admin"]
    # "github": mirrors GitHub org status, read-only here. "invite": granted by an accepted invitation.
    # "pat": granted by connecting the org with a token; GitHub manages it only with an App and a linked account.
    source: str
    editable: bool


class OrgMembershipRoleIn(BaseModel):
    role: Literal["member", "admin"]


def _app_installed(db: Session, ctx: OrgContext) -> bool:
    installed = installation_repo.get_for_org(db, ctx.org.id, ctx.org.github_login)
    # A token-only connection also stores an installation row, without an installation id.
    return installed is not None and installed.installation_id is not None


def _editable_sources(app_installed: bool, github_user_id: int | None) -> tuple[str, ...]:
    # GitHub reconciliation matches a token-connected member by numeric ID.
    return ("invite",) if app_installed and github_user_id is not None else ("invite", "pat")


def _admin_editable_sources(db: Session, ctx: OrgContext, user_id: int) -> tuple[str, ...]:
    installation_repo.lock_tenant_installs(db, ctx.org.tenant_id)
    installed = _app_installed(db, ctx)
    if not installed:
        return _editable_sources(False, None)
    # Keep the link stable through the change. Take the user lock before the
    # admin membership locks, in the same order as GitHub unlink.
    target = (
        db.query(User.github_user_id)
        .join(Membership, Membership.user_id == User.id)
        .filter(Membership.tenant_id == ctx.org.tenant_id, User.id == user_id)
        .with_for_update(read=True, of=User)
        .first()
    )
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    return _editable_sources(installed, target.github_user_id)


def _out(membership: Membership, user: User, editable: tuple[str, ...]) -> OrgMembershipOut:
    return OrgMembershipOut(
        user_id=user.id,
        email=user.email,
        name=user.name,
        github_login=user.github_login,
        role=membership.role,
        source=membership.source,
        editable=membership.source in editable,
    )


def _lock_editable_membership(
    db: Session, ctx: OrgContext, user_id: int, editable: tuple[str, ...]
) -> Membership:
    """The membership (of an ``editable`` source) to change, row-locked (404 if none; 409 if GitHub-managed).

    The admin set is locked first (id order), then the target. Locking the target first and the admins after
    let two admins demoting or removing each other each hold one row and wait for the other: a deadlock that
    surfaced as a 500."""
    tenant_repo.count_admins_locked(db, ctx.org.tenant_id)
    membership = tenant_repo.get_membership(db, ctx.org.tenant_id, user_id, for_update=True)
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    if membership.source not in editable:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This member is managed by GitHub: change their role or membership in the GitHub organization",
        )
    return membership


def _refuse_if_last_admin(db: Session, ctx: OrgContext, membership: Membership) -> None:
    """Block changes that would leave the org with no admin. The admin rows are locked so two concurrent
    removals/demotions cannot both pass the check."""
    if membership.role != "admin":
        return
    if tenant_repo.count_admins_locked(db, ctx.org.tenant_id) <= 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An organization needs at least one admin")


@router.get("/orgs/{org_login}/members", response_model=list[OrgMembershipOut])
def list_org_memberships(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Membership, User)
        .join(User, User.id == Membership.user_id)
        .filter(Membership.tenant_id == ctx.org.tenant_id)
        .order_by(Membership.created_at, Membership.id)
        .all()
    )
    installed = _app_installed(db, ctx)
    return [_out(m, u, _editable_sources(installed, u.github_user_id)) for m, u in rows]


_EXPORTS_PER_WINDOW = 5


@router.get("/orgs/{org_login}/members/export.csv")
def export_org_memberships(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Access review: who can open this org in Clevis and why, as a CSV (an org admin; audited).

    The columns are described in ``services/access_review.py``."""
    check_account_rate_limit(f"members-export:{ctx.org.tenant_id}", max_requests=_EXPORTS_PER_WINDOW)
    rows, truncated = access_review.access_rows(db, ctx.org.tenant_id, limit=ROSTER_LIMIT)
    body = to_csv(access_review.COLUMNS, rows)
    audit_repo.write(
        db, actor=user.email, action="members.export", target=ctx.org.github_login,
        payload={"rows": len(rows), "truncated": truncated}, tenant_id=ctx.org.tenant_id,
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_org = re.sub(r"[^A-Za-z0-9_.-]", "_", ctx.org.github_login)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="clevis-members-{safe_org}-{stamp}.csv"',
            "Cache-Control": "no-store",  # who has access: never cache it
            "X-Members-Truncated": "true" if truncated else "false",
        },
    )


@router.put("/orgs/{org_login}/members/{user_id}", response_model=OrgMembershipOut)
def update_org_membership(
    user_id: RowId,
    body: OrgMembershipRoleIn,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    editable = _admin_editable_sources(db, ctx, user_id)
    membership = _lock_editable_membership(db, ctx, user_id, editable)
    previous = membership.role
    if previous != body.role:
        if body.role == "member":
            _refuse_if_last_admin(db, ctx, membership)
        tenant_repo.update_membership_role(db, ctx.org.tenant_id, user_id, body.role, commit=False)
        audit_repo.write(
            db, actor=user.email, action="membership.update", target=ctx.org.github_login,
            payload={"user_id": user_id, "previous_role": previous, "role": body.role, "source": membership.source},
            tenant_id=ctx.org.tenant_id, commit=False,
        )
    db.commit()
    target = db.get(User, user_id)
    return _out(membership, target, editable)


# Declared before /members/{user_id} so "me" is never read as a (non-integer) user id.
@router.delete("/orgs/{org_login}/members/me", status_code=status.HTTP_204_NO_CONTENT)
def leave_org(
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Leave an organization (any member, e.g. a contractor whose engagement ended). Only a membership granted by
    an accepted invitation can be left: a GitHub-sourced one mirrors GitHub and would be re-granted at the next
    sign-in, so it follows the GitHub org. The org's last admin cannot leave."""
    membership = _lock_editable_membership(db, ctx, user.id, ("invite",))
    _refuse_if_last_admin(db, ctx, membership)
    role = membership.role
    tenant_repo.delete_membership(db, ctx.org.tenant_id, user.id, commit=False)
    audit_repo.write(
        db, actor=user.email, action="membership.left", target=ctx.org.github_login,
        payload={"user_id": user.id, "previous_role": role, "source": "invite"},
        tenant_id=ctx.org.tenant_id, commit=False,
    )
    db.commit()


@router.delete("/orgs/{org_login}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_org_membership(
    user_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    editable = _admin_editable_sources(db, ctx, user_id)
    membership = _lock_editable_membership(db, ctx, user_id, editable)
    _refuse_if_last_admin(db, ctx, membership)
    role = membership.role
    source = membership.source
    tenant_repo.delete_membership(db, ctx.org.tenant_id, user_id, commit=False)
    audit_repo.write(
        db, actor=user.email, action="membership.remove", target=ctx.org.github_login,
        payload={"user_id": user_id, "previous_role": role, "source": source},
        tenant_id=ctx.org.tenant_id, commit=False,
    )
    db.commit()
