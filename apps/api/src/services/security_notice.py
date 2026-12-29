"""Security notices emailed to an account's own address (#1405).

Sign-in events are audited (``auth.*``) but only a workspace admin reads that trail, so the account owner would not
learn that their password was changed or reset, that their sessions were ended, that a GitHub identity was linked, or
that a new device signed in. Each notice carries the time, the client IP and user agent, and a link to the sessions
list. Sent after the response, only when SMTP is configured and the address is verified (an unverified address proves
nothing about who reads it), and never raising: the event has already happened.
"""

import logging
from datetime import datetime, timezone

from fastapi import BackgroundTasks, Request
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.db import User
from src.services import auth_audit
from src.services.email import EmailNotConfigured, is_configured, send_email

logger = logging.getLogger(__name__)

# event -> (subject, what happened)
_EVENTS = {
    "password_changed": ("Your Clevis password was changed", "The password of your Clevis account was changed."),
    "password_reset": ("Your Clevis password was reset", "The password of your Clevis account was reset with an emailed link."),
    "sessions_revoked_all": ("You were signed out of Clevis everywhere", "Every session of your Clevis account was signed out."),
    "github_linked": ("A GitHub account was linked to your Clevis account", "A GitHub account was linked to your Clevis account."),
    "new_device": ("New sign-in to your Clevis account", "Your Clevis account was signed in from a device we have not seen before."),
    "account_disabled": ("Your Clevis account was disabled", "Your Clevis account was disabled by a workspace admin, so sign in is refused until it is enabled again."),
    "account_enabled": ("Your Clevis account was enabled", "Your Clevis account was enabled again by a workspace admin."),
    "workspace_admin_granted": ("You are now a Clevis workspace admin", "Your Clevis account was made a workspace admin."),
    "workspace_admin_removed": ("Your Clevis workspace admin access was removed", "Workspace admin access was removed from your Clevis account."),
}
# Notices about a change a workspace admin made to someone else's account. The request details
# belong to the acting admin, so they stay out of the email to the affected person. When the admin acts on 
# their own account, the details are theirs and the notice carries them.
_ADMIN_EVENTS = {"account_disabled", "account_enabled", "workspace_admin_granted", "workspace_admin_removed"}


def _sessions_url() -> str:
    base = settings.cors_origins[0] if settings.cors_origins else ""
    return f"{base}/settings#sessions"


def _body(what: str, when: str, ip: str | None, agent: str | None, *, opt_out: bool, admin_action: bool = False) -> str:
    lines = [what, "", f"When: {when}"]
    if not admin_action:
        lines += [f"IP address: {ip or 'unknown'}", f"Browser or app: {agent or 'unknown'}"]
    lines.append("")
    if admin_action:
        lines.append("If you did not expect this change, contact a workspace admin.")
    else:
        lines.append(f"If this was you, nothing more is needed. If it was not, review your sessions and change your password: {_sessions_url()}")
    if opt_out:
        lines += ["", "You can turn this notice off under Settings, Profile."]
    return "\n".join(lines)


def _send(to_email: str, event: str, when: str, ip: str | None, agent: str | None, admin_action: bool) -> None:
    subject, what = _EVENTS[event]
    try:
        send_email(to_email, subject, _body(what, when, ip, agent, opt_out=event == "new_device", admin_action=admin_action))
    except EmailNotConfigured:
        logger.warning("SMTP not configured -- cannot send a %s notice to %s", event, to_email)
    except Exception:
        logger.exception("failed to send a %s notice to %s", event, to_email)


def queue(background: BackgroundTasks, user: User, event: str, request: Request, *, own_action: bool = False) -> None:
    """Send the ``event`` notice to ``user`` once the response is out. Values are read here, so the task does not
    touch the database session. ``new_device`` also honours the account's opt-out."""
    try:
        # Reading these attributes can hit the database once the commit expired them; the action this notice
        # follows already succeeded, so a failure here must not turn into an error for the caller.
        if event not in _EVENTS or not is_configured() or not user.email_verified:
            return
        if event == "new_device" and not user.notify_new_device:
            return
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        ip = None if event in _ADMIN_EVENTS and not own_action else (request.client.host if request.client else None)
        agent = None if event in _ADMIN_EVENTS and not own_action else ((request.headers.get("user-agent") or "")[:200] or None)
        background.add_task(_send, user.email, event, when, ip, agent, event in _ADMIN_EVENTS and not own_action)
    except Exception:
        logger.exception("could not prepare a %s notice", event)


def queue_if_new_device(db: Session, background: BackgroundTasks, user: User, request: Request) -> None:
    """Call before the sign-in is recorded: tells the owner when this IP and user agent never signed in to the
    account before. A first-ever sign-in is not "new" (there is nothing to compare with)."""
    if is_configured() and user.email_verified and user.notify_new_device and auth_audit.is_new_device(db, user, request):
        queue(background, user, "new_device", request)
