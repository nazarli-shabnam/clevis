"""Who can open an org in Clevis and why: the rows behind the members CSV export and the evidence bundle."""

from sqlalchemy import func
from sqlalchemy.orm import Session

from src.core.db import Membership, OrgMember, User, UserSession

COLUMNS = ["github_login", "email", "name", "role", "source", "joined", "last_sign_in", "two_factor"]


def access_rows(db: Session, tenant_id: int, *, limit: int) -> tuple[list[list[object]], bool]:
    """One row per membership of the tenant in ``COLUMNS`` order, oldest first, and whether ``limit`` cut the list.

    ``last_sign_in`` is the newest session still on record for the person (sessions are dropped on logout, revoke
    and expiry, so it can be earlier than the real last sign-in, or empty). ``two_factor`` comes from the GitHub roster
    Clevis stores and is empty when it is not known (never polled, or the person is not in that roster)."""
    rows = (
        db.query(Membership, User)
        .join(User, User.id == Membership.user_id)
        .filter(Membership.tenant_id == tenant_id)
        .order_by(Membership.created_at, Membership.id)
        .limit(limit + 1)
        .all()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    user_ids = [u.id for _, u in rows]
    last_sign_in = dict(
        db.query(UserSession.user_id, func.max(UserSession.created_at))
        .filter(UserSession.user_id.in_(user_ids))
        .group_by(UserSession.user_id)
        .all()
    ) if user_ids else {}
    two_factor = {
        login.lower(): enabled
        for login, enabled in db.query(OrgMember.login, OrgMember.two_factor_enabled).filter(OrgMember.tenant_id == tenant_id)
    }
    return [
        [
            u.github_login or "", u.email, u.name or "", m.role, m.source,
            m.created_at.isoformat() if m.created_at else "",
            last_sign_in[u.id].isoformat() if last_sign_in.get(u.id) else "",
            two_factor.get((u.github_login or "").lower()),
        ]
        for m, u in rows
    ], truncated
