"""Workspace-admin user management (#1510), mounted at ``/auth/admin/users``.

``GET    /``                         list accounts (verified / linked / disabled / last seen), newest first,
                                    optional ``state=unverified|disabled|admin`` filter
``POST   /{id}/revoke-sessions``     end every session of the account
``POST   /{id}/disable``             refuse the account's sign-ins and end its sessions
``POST   /{id}/enable``              lift that
``DELETE /{id}``                     remove an unverified account (a squatter's self-registration)
``POST   /{id}/make-admin``          make a verified account a workspace admin too (``demote_self`` hands the role over)
``POST   /{id}/revoke-admin``        take the role from another workspace admin (one always remains)

Workspace admins only. Every action is audited under ``user.*`` in the acting admin's personal tenant (an
instance-level action, like ``config.update``), and an admin account can neither be disabled nor deleted here:
an admin first hands the role over (or another admin revokes it). Granting or revoking the role needs the acting
admin's password, so a stolen session cannot grant itself or anyone else instance-wide power. Marking an email
verified stays at ``POST /auth/admin/verify-email``.
"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_workspace_admin
from src.core.db import Membership, Org, User, UserSession, get_db, set_session_user
from src.core.rate_limit import check_account_rate_limit, rate_limit
from src.repositories import api_token_repo, audit_repo, session_repo, tenant_repo
from src.routers.auth import _Password, _verify_password
from src.services import account_deletion, security_notice

router = APIRouter()
_limited = [Depends(rate_limit())]  # on the changes only: the list is read (and searched) freely


class AdminUserOrg(BaseModel):
    org: str
    role: str


class AdminUserOut(BaseModel):
    id: int
    email: str
    name: str | None
    created_at: datetime | None
    email_verified: bool
    github_login: str | None
    is_workspace_admin: bool
    disabled: bool
    last_seen_at: datetime | None
    two_factor: bool
    orgs: list[AdminUserOrg]


def _out(user: User, last_seen: datetime | None, orgs: list[AdminUserOrg]) -> AdminUserOut:
    return AdminUserOut(
        id=user.id, email=user.email, name=user.name, created_at=user.created_at, email_verified=user.email_verified,
        github_login=user.github_login, is_workspace_admin=user.is_workspace_admin, disabled=user.disabled_at is not None,
        last_seen_at=last_seen, two_factor=user.totp_enabled_at is not None, orgs=orgs,
    )


def _orgs_by_user(db: Session, user_ids: list[int], admin_id: int) -> dict[int, list[AdminUserOrg]]:
    """RLS shows a membership only to its own user or tenant, so each listed account is read as itself and the
    session is handed back to the admin.

    ponytail: one query per listed account (at most 200); a SECURITY DEFINER function if that is ever slow."""
    orgs: dict[int, list[AdminUserOrg]] = {}
    try:
        for user_id in user_ids:
            set_session_user(db, user_id)
            rows = (
                db.query(Org.github_login, Membership.role)
                .join(Membership, Membership.tenant_id == Org.tenant_id)
                .filter(Membership.user_id == user_id)
                .order_by(func.lower(Org.github_login))
                .all()
            )
            orgs[user_id] = [AdminUserOrg(org=login, role=role) for login, role in rows]
    finally:
        set_session_user(db, admin_id)
    return orgs


def _target(db: Session, user_id: int) -> User:
    user = db.query(User).filter(User.id == user_id).with_for_update().populate_existing().first()
    if user is None:
        raise HTTPException(status_code=404, detail="No such account")
    return user


def _refuse_admin(user: User) -> None:
    if user.is_workspace_admin:
        raise HTTPException(status_code=409, detail="A workspace admin account cannot be disabled or deleted here")


def _audit(db: Session, admin: UserOut, action: str, user: User, **extra) -> None:
    audit_repo.write(
        db, admin.email, action, user.email, {"user_id": user.id, **extra},
        tenant_id=tenant_repo.ensure_personal_tenant(db, admin.id, commit=False).id, commit=False,
    )


@router.get("", response_model=list[AdminUserOut])
def list_users(
    q: str | None = Query(None, max_length=200),
    # One account state, so an admin finds the squatter rows or a disabled account without paging through
    # everyone. Paging and the email search combine with it.
    state: Literal["unverified", "disabled", "admin"] | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    before_id: int | None = Query(None, ge=1),
    admin: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
):
    seen = (
        db.query(UserSession.user_id, func.max(UserSession.last_seen_at).label("seen")).group_by(UserSession.user_id).subquery()
    )
    query = db.query(User, seen.c.seen).outerjoin(seen, seen.c.user_id == User.id)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(User.email.ilike(f"%{escaped}%", escape="\\"))
    if state == "unverified":
        query = query.filter(User.email_verified.is_(False))
    elif state == "disabled":
        query = query.filter(User.disabled_at.is_not(None))
    elif state == "admin":
        query = query.filter(User.is_workspace_admin.is_(True))
    if before_id is not None:
        query = query.filter(User.id < before_id)
    rows = query.order_by(User.id.desc()).limit(limit).all()
    # Built before the memberships are read: nothing below may depend on whose session is active.
    out = [_out(u, s, []) for u, s in rows]
    orgs = _orgs_by_user(db, [u.id for u, _ in rows], admin.id)
    for entry in out:
        entry.orgs = orgs.get(entry.id, [])
    return out


@router.post("/{user_id}/revoke-sessions", dependencies=_limited)
def revoke_sessions(
    user_id: int, request: Request, admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)
):
    user = _target(db, user_id)
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    _audit(db, admin, "user.sessions_revoked", user)
    db.commit()
    return {"ok": True}


@router.post("/{user_id}/disable", dependencies=_limited)
def disable_user(
    user_id: int, request: Request, background: BackgroundTasks,
    admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)
):
    user = _target(db, user_id)
    _refuse_admin(user)
    disabled = user.disabled_at is None
    if disabled:
        user.disabled_at = func.now()
        # Existing sessions end now; sign-in is refused until the account is enabled again.
        user.token_version += 1
        session_repo.forget_all(db, user.id)
        # The org API tokens the account created follow each org's own policy (revoke_tokens_on_creator_leave), the
        # same one a removed member or a deleted account triggers. Every org tenant is visited under its own context
        # (tenants has no RLS): this session belongs to the admin, so the target's memberships are not visible to it.
        for (tenant_id,) in db.execute(text("SELECT id FROM tenants WHERE kind = 'org'")).all():
            db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
            api_token_repo.revoke_for_departed_creator(db, tenant_id, user.id, reason="creator_disabled")
        _audit(db, admin, "user.disabled", user)
    db.commit()
    if disabled:
        security_notice.queue(background, user, "account_disabled", request)
    return {"ok": True}


@router.post("/{user_id}/enable", dependencies=_limited)
def enable_user(
    user_id: int, request: Request, background: BackgroundTasks,
    admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)
):
    user = _target(db, user_id)
    enabled = user.disabled_at is not None
    if enabled:
        user.disabled_at = None
        _audit(db, admin, "user.enabled", user)
    db.commit()
    if enabled:
        security_notice.queue(background, user, "account_enabled", request)
    return {"ok": True}


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_limited)
def delete_unverified_user(user_id: int, admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)):
    """Only an account whose email was never verified: a verified account is a person's, and removing it is theirs
    to do (Settings -> Delete account). Clears the row a squatter's self-registration left behind."""
    user = _target(db, user_id)
    _refuse_admin(user)
    if user.email_verified:
        raise HTTPException(status_code=409, detail="Only an unverified account can be deleted here")
    email = user.email
    # Resolved while the session is still the admin's; the audit row lands in this tenant, which outlives the account.
    admin_tenant_id = tenant_repo.ensure_personal_tenant(db, admin.id, commit=False).id
    try:
        # The deletion reads and removes the account's own rows, which RLS shows to that account's session only.
        set_session_user(db, user.id)
        account_deletion.delete_account(db, user)
        audit_repo.write(db, admin.email, "user.deleted_unverified", email, {"user_id": user_id}, tenant_id=admin_tenant_id, commit=False)
        db.commit()
    except account_deletion.AccountDeletionRefused as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        db.rollback()
        raise


class AdminRoleRequest(BaseModel):
    # The acting admin's own password: granting instance-wide power is not something a session alone may do.
    password: _Password
    # make-admin only: also give up the caller's own role, in the same transaction (a hand-over).
    demote_self: bool = False


def _confirm_admin_password(db: Session, admin: UserOut, password: str) -> tuple[User, list[User]]:
    """The acting admin's row and all admin rows (locked), after checking their password. A GitHub-only admin has
    none to check and must set one first (Settings -> Password and email)."""
    check_account_rate_limit(f"admin-role:{admin.id}")
    admins = account_deletion.lock_workspace_admins(db)
    me = next((u for u in admins if u.id == admin.id), None)
    if me is None:  # demoted by another admin while this request waited for the lock
        raise HTTPException(status_code=403, detail="Workspace admin access required")
    if not me.password_hash:
        raise HTTPException(status_code=409, detail="Set a password first: changing admins needs it to confirm")
    if not _verify_password(password, me.password_hash):
        raise HTTPException(status_code=400, detail="Password is incorrect")
    return me, admins


@router.post("/{user_id}/make-admin", dependencies=_limited)
def make_workspace_admin(
    user_id: int,
    body: AdminRoleRequest,
    request: Request,
    background: BackgroundTasks,
    admin: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
):
    me, _admins = _confirm_admin_password(db, admin, body.password)
    if user_id == admin.id:
        raise HTTPException(status_code=409, detail="You are already a workspace admin")
    user = _target(db, user_id)
    if not user.email_verified:
        raise HTTPException(status_code=409, detail="Only an account with a verified email can be made a workspace admin")
    if user.disabled_at is not None:
        raise HTTPException(status_code=409, detail="A disabled account cannot be made a workspace admin")
    granted = not user.is_workspace_admin
    if granted:
        user.is_workspace_admin = True
    if body.demote_self:
        me.is_workspace_admin = False
    _audit(
        db, admin,
        "user.workspace_admin_transferred" if body.demote_self else "user.workspace_admin_granted",
        user, demoted_self=body.demote_self,
    )
    db.commit()
    if granted:
        security_notice.queue(background, user, "workspace_admin_granted", request)
    if body.demote_self:
        security_notice.queue(background, me, "workspace_admin_removed", request, own_action=True)
    return {"ok": True, "demoted_self": body.demote_self}


@router.post("/{user_id}/revoke-admin", dependencies=_limited)
def revoke_workspace_admin(
    user_id: int,
    body: AdminRoleRequest,
    request: Request,
    background: BackgroundTasks,
    admin: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
):
    """Take the role from another admin. Handing over your own is ``make-admin`` with ``demote_self``."""
    _me, admins = _confirm_admin_password(db, admin, body.password)
    if user_id == admin.id:
        raise HTTPException(status_code=409, detail="To give up your own role, make someone else an admin with demote_self")
    user = _target(db, user_id)
    if not user.is_workspace_admin:
        raise HTTPException(status_code=409, detail="That account is not a workspace admin")
    if len(admins) <= 1:
        raise HTTPException(status_code=409, detail="The instance needs at least one workspace admin")
    user.is_workspace_admin = False
    # Their session tokens carry the old role; the API reads the row, but end them so no client keeps a stale view.
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    _audit(db, admin, "user.workspace_admin_revoked", user)
    db.commit()
    security_notice.queue(background, user, "workspace_admin_removed", request)
    return {"ok": True}

