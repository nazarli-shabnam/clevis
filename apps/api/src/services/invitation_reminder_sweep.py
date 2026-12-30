"""Per-tick work for the invitation-reminder loop (#1527).

An invitee whom Clevis emailed and who has not acted gets one email when their pending invitation is within 24 hours of expiring. Only
when SMTP is configured (otherwise nothing could be sent, and no marker is written). ``invitations.reminder_sent_at`` is
stamped and committed before the email is sent, so a reminder goes out at most once per link even if the send fails
or two API replicas tick together (the per-tenant advisory slot also keeps them apart). Shape follows
waiver_expiry_sweep.py.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.db import AuditLog, Invitation, set_session_tenant
from src.repositories import invitation_repo
from src.services import email
from src.services.sweep_lock import try_acquire_sweep_slot

logger = logging.getLogger(__name__)

_SWEEP_KEY = "invitation_reminder"
REMINDER_WINDOW = timedelta(hours=24)


def _email_was_asked_for(db: Session, tenant_id: int, address: str) -> bool:
    """Whether the admin had Clevis email this address (``send_email`` on create, or a later resend) rather than
    sharing the link themselves. The newest create, resend or regenerate row for the address decides: a regenerated
    link is handed to the admin to share, so it is not emailed."""
    rows = (
        db.query(AuditLog.action, AuditLog.payload)
        .filter(
            AuditLog.tenant_id == tenant_id,
            AuditLog.action.in_(("invitation.create", "invitation.resend", "invitation.regenerate")),
        )
        .order_by(AuditLog.id.desc())
        .yield_per(200)  # audit rows are never purged, and the match is usually among the newest
    )
    for action, raw in rows:
        payload = json.loads(raw)
        if str(payload.get("email", "")).lower() == address.lower():
            return action == "invitation.resend" or payload.get("email_requested") is True
    return False


def run_invitation_reminder_sweep(db: Session) -> None:
    if not email.is_configured():
        return
    base = settings.cors_origins[0] if settings.cors_origins else ""
    # tenants has no RLS (identity table) -- read freely, then scope per tenant below.
    tenants = db.execute(
        text("SELECT t.id, o.github_login FROM tenants t JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'")
    ).fetchall()

    for tenant_id, org_login in tenants:
        try:
            set_session_tenant(db, tenant_id)
            if not try_acquire_sweep_slot(db, _SWEEP_KEY, tenant_id):
                continue
            now = datetime.now(timezone.utc)  # per tenant: sending the earlier ones takes time
            due = (
                db.query(Invitation)
                .filter(
                    Invitation.tenant_id == tenant_id,
                    Invitation.status == "pending",
                    Invitation.reminder_sent_at.is_(None),
                    Invitation.expires_at > now,
                    Invitation.expires_at <= now + REMINDER_WINDOW,
                )
                # A row being regenerated or revoked right now is left for the next tick, not sent with its old token.
                .with_for_update(skip_locked=True)
                .all()
            )
            reminders = [(i.email, i.token, i.expires_at, i.invited_by_user_id) for i in due]
            for invitation in due:
                invitation.reminder_sent_at = now
            db.commit()  # the markers land first (and release the advisory slot): the emails are best-effort
            for address, token, expires_at, sender_id in reminders:
                if expires_at <= datetime.now(timezone.utc):
                    continue  # lapsed while the earlier emails were going out
                try:
                    if invitation_repo.existing_member_note(db, tenant_id, address) is not None:
                        db.rollback()
                        continue  # already a member through another path
                    if not invitation_repo.sender_still_valid(db, tenant_id, sender_id):
                        db.rollback()
                        continue  # the link would be refused
                    if not _email_was_asked_for(db, tenant_id, address):
                        db.rollback()
                        continue  # the admin shares this link privately
                    still_pending = db.query(Invitation.id).filter(Invitation.token == token, Invitation.status == "pending").first()
                    db.rollback()  # no transaction held open across the send
                    if still_pending is None:
                        continue  # regenerated, revoked or accepted since the marker was committed
                    email.send_invitation_reminder_email(address, org_login, f"{base}/invite/{token}")
                except Exception:
                    db.rollback()  # a lost connection must not fail every lookup after this one
                    logger.exception("invitation reminder failed for tenant %d", tenant_id)
        except Exception:
            db.rollback()
            logger.exception("invitation reminder sweep: iteration failed for tenant %d", tenant_id)
