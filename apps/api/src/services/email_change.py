"""Stateless, single-use tokens that confirm a change of account email.

Same shape as the password-reset token (see ``password_reset``): signed with a key derived from ``AUTH_SECRET``
that is different from the session key, so it can never authenticate a request. It carries the user id, the new
address, an expiry, and a fingerprint of the *current* address; once the change is applied the fingerprint no
longer matches, which makes the link single-use without storing anything. The fingerprint also covers the password hash and session version, so a password change or reset, or signing out everywhere, cancels a pending change.
"""

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone

import jwt
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core._crypto import decrypt_job_token, encrypt_job_token
from src.core.config import settings
from src.core.db import set_session_tenant, set_session_user, NotificationDestination
from src.repositories import audit_repo, tenant_repo

logger = logging.getLogger(__name__)

TOKEN_TTL = timedelta(hours=1)
_ALGORITHM = "HS256"
_TYPE = "email-change"


def _key() -> bytes:
    return hashlib.sha256(b"clevis-email-change:" + settings.auth_secret.get_secret_value().encode()).digest()


def _fingerprint(user) -> str:
    """The account's email and credential state: a change of address, a new password (change or reset) or a
    sign-out-everywhere all alter it, so any of them cancels a pending change."""
    state = f"{user.email.lower()}|{user.password_hash}|{user.token_version}"
    return hashlib.sha256(state.encode()).hexdigest()[:32]


def make_token(user, new_email: str) -> str:
    payload = {
        "typ": _TYPE,
        "sub": str(user.id),
        "new": new_email.lower(),
        "ef": _fingerprint(user),
        "exp": datetime.now(timezone.utc) + TOKEN_TTL,
    }
    return jwt.encode(payload, _key(), algorithm=_ALGORITHM)


def parse_token(token: str) -> tuple[int, str, str] | None:
    """(user id, new email, current-email fingerprint) of a well-formed, unexpired token, else None."""
    try:
        payload = jwt.decode(token, _key(), algorithms=[_ALGORITHM])
        if payload.get("typ") != _TYPE:
            return None
        return int(payload["sub"]), str(payload["new"]), str(payload["ef"])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        return None


def matches_current_state(fingerprint: str, user) -> bool:
    """False once the address changed (the token was used) or the credentials did."""
    return hmac.compare_digest(fingerprint, _fingerprint(user))


def move_org_alerts(db: Session, user_id: int, old_email: str, new_email: str) -> None:
    """Put the new address where the old one was chosen for a digest or an email alert destination, in every org
    the account belongs to. Sends keep only verified members' addresses, so an unchanged list would silently drop
    this person. Not committed. The caller must flush its own tenant-scoped rows first and must not write more
    after this: the session is left on the last org's tenant."""
    old, new = old_email.lower(), new_email.lower()

    def moved(addresses: list[str]) -> list[str]:
        # Sorted and lower-cased, as both settings routes store a list, so re-saving it does not look like a change.
        return sorted({new if a.lower() == old else a.lower() for a in addresses})

    set_session_user(db, user_id)
    for org, _membership in tenant_repo.list_org_memberships_for_user(db, user_id):
        set_session_tenant(db, org.tenant_id)
        # Locked, so an admin's edit of either list that is committing now is read, not overwritten.
        db.refresh(org, attribute_names=["digest_recipients"], with_for_update=True)
        changed: dict = {}
        if org.digest_recipients and old in (str(r).lower() for r in org.digest_recipients):
            org.digest_recipients = moved(org.digest_recipients)
            changed["digest"] = True
        # The lock destination creation takes, so none can be added with the old address after this read. The
        # locking query re-reads each row and leaves out one deleted meanwhile.
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('notification_destinations'), :t)"), {"t": org.tenant_id}
        )
        destinations = (
            db.query(NotificationDestination)
            .filter(NotificationDestination.tenant_id == org.tenant_id, NotificationDestination.kind == "email")
            .order_by(NotificationDestination.id)
            .with_for_update()
            .populate_existing()
            .all()
        )
        for dest in destinations:
            key = settings.job_secret_key.get_secret_value()
            try:
                stored = json.loads(decrypt_job_token(dest.encrypted_url, key))
                if old not in (r.lower() for r in stored):
                    continue
                dest.encrypted_url = encrypt_job_token(json.dumps(moved(stored)), key)
                # Delivery health described the old address, as when an admin edits the recipients.
                if dest.last_status != "paused":
                    dest.last_status = None
                    dest.last_error = None
                    dest.consecutive_failures = 0
            except Exception:  # an unreadable destination must not block the account's own email change
                logger.exception("notification destination %s could not be updated", dest.id)
                continue
            changed.setdefault("destinations", []).append(dest.id)
        if changed:
            audit_repo.write(
                db, actor=new, action="notification.recipient_email_changed", target=org.github_login,
                payload={"from": old, "to": new, **changed}, tenant_id=org.tenant_id, commit=False,
            )
            db.flush()  # while the session is still on this org's tenant, for row-level security
