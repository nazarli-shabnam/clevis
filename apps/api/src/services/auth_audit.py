"""Audit rows for sign-in and session security events, so an admin can see after a suspected compromise when
someone signed in, failed to, or ended sessions.

The rows are attributed to the account's personal tenant (as ``config.update`` is): they concern the person, not
one organization, and ``GET /audit`` (workspace admins) reads every tenant. Filter by the ``auth.`` action prefix.
No credentials are ever written; the payload holds only the client IP, its user agent and the sign-in method.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.db import AuditLog, User, set_session_user
from src.repositories import audit_repo, tenant_repo

logger = logging.getLogger(__name__)

# One failed-login row per account per window: enough to show an attack happened and when it was seen, without
# letting a password-guessing loop turn into an audit-table flood.
FAILED_LOGIN_WINDOW = timedelta(minutes=15)
_MAX_AGENT_LEN = 200


def _payload(request: Request | None, extra: dict | None) -> dict:
    payload: dict = dict(extra or {})
    if request is not None:
        payload["ip"] = request.client.host if request.client else None
        payload["user_agent"] = (request.headers.get("user-agent") or "")[:_MAX_AGENT_LEN]
    return payload


def record(
    db: Session,
    user: User,
    action: str,
    *,
    request: Request | None = None,
    extra: dict | None = None,
    throttle: timedelta | None = None,
    commit: bool = True,
    email: str | None = None,
) -> None:
    """Write one ``auth.*`` row for ``user``. With ``commit=True`` (a sign-in) it never raises: losing an audit
    row must not block signing in, so a failure is logged and rolled back. With ``commit=False`` the row joins
    the caller's transaction (a revoke and its row land together) and a failure propagates, so the revoke fails
    visibly instead of being half-recorded. ``throttle`` skips the write when the same action was already
    recorded for this account within it. ``email`` is the actor/target to record when it is not the user's
    current address (an email change records the address the account's earlier rows carry)."""
    try:
        user_id = user.id
        email = email or user.email
        set_session_user(db, user_id)
        tenant_id = tenant_repo.ensure_personal_tenant(db, user_id, commit=False).id
        # audit_logs RLS is strict equality on app.tenant_id; audit_repo.write sets it for the insert, the read
        # below needs it too.
        db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
        if throttle is not None:
            since = datetime.now(timezone.utc) - throttle
            if (
                db.query(AuditLog.id)
                .filter(AuditLog.tenant_id == tenant_id, AuditLog.actor == email, AuditLog.action == action, AuditLog.created_at >= since)
                .first()
                is not None
            ):
                if commit:
                    db.rollback()
                return
        audit_repo.write(db, email, action, email, _payload(request, extra), tenant_id=tenant_id, commit=commit)
    except Exception:
        if not commit:
            raise
        logger.exception("could not write the %s audit row", action)
        db.rollback()


# Rows that show a device its owner has used. Verifying the address counts: it is all that a sign-up waiting for
# verification leaves behind, so the first sign-in after it has something to be compared with.
_DEVICE_ACTIONS = ("auth.login", "auth.email_verified")
_DEVICE_LOOKBACK = 200  # newest sign-ins compared; a device older than that is "new" again, which is acceptable


def is_new_device(db: Session, user: User, request: Request) -> bool:
    """True when the account has been used before but never from this IP address with this user agent (judged by
    the ``_DEVICE_ACTIONS`` rows). False when there is no such row, and on any failure to look: a missed notice is better
    than a failed sign-in. Call before this sign-in's own row is written.

    The lookup runs in a savepoint, so a failure undoes only itself: the caller's transaction (the GitHub sign-in
    holds a row lock on the user until ``start_session`` commits) is never rolled back from here."""
    try:
        with db.begin_nested():
            set_session_user(db, user.id)
            tenant_id = tenant_repo.ensure_personal_tenant(db, user.id, commit=False).id
            db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
            rows = (
                db.query(AuditLog.payload)
                .filter(AuditLog.tenant_id == tenant_id, AuditLog.action.in_(_DEVICE_ACTIONS))
                .order_by(AuditLog.id.desc())
                .limit(_DEVICE_LOOKBACK)
                .all()
            )
            if not rows:
                return False
            now = _payload(request, None)
            for (raw,) in rows:
                seen = json.loads(raw or "{}")
                if seen.get("ip") == now["ip"] and seen.get("user_agent") == now["user_agent"]:
                    return False
            return True
    except Exception:
        logger.exception("could not tell whether this is a new device for user %s", user.id)
        return False
