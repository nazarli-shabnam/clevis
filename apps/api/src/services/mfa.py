"""Second-factor check for password sign-in (#1509).

``check_second_factor`` is called after the password is verified, for an account with TOTP enabled: it accepts a
current authenticator code (once per 30 s step) or one unused recovery code, and refuses everything else. A missing
code answers 403 ``mfa_required`` so the client can ask for it and send the same request again with ``code``."""

import logging

from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from src.core.db import User
from src.core.rate_limit import check_account_rate_limit
from src.services import auth_audit, totp

logger = logging.getLogger(__name__)

MFA_REQUIRED = "mfa_required"


def clear(user: User) -> bool:
    """Turn two-factor off and forget its secret and recovery codes. True when it was on (or half set up)."""
    had = user.totp_enabled_at is not None or user.totp_secret_enc is not None
    user.totp_secret_enc = None
    user.totp_enabled_at = None
    user.totp_last_step = None
    user.totp_recovery_hashes = None
    return had


def accept_code(user: User, code: str) -> bool:
    """Spend ``code`` (a TOTP code or a recovery code) against ``user``'s enabled two-factor: updates the row's
    replay marker or recovery list but does not commit. The caller holds the row locked."""
    if user.totp_secret_enc:
        try:
            secret = totp.unseal(user.totp_secret_enc)
        except InvalidToken:
            logger.warning("Cannot decrypt TOTP secret for user_id=%s; falling back to recovery codes", user.id)
            secret = None
        if secret is not None:
            step = totp.verify(secret, code, after_step=user.totp_last_step)
            if step is not None:
                user.totp_last_step = step
                return True
    left = totp.consume_recovery(user.totp_recovery_hashes, code)
    if left is not None:
        user.totp_recovery_hashes = left
        return True
    return False


def throttle(user_id: int) -> None:
    """Cap second-factor guesses per account, across all IPs and every route that takes a code: six digits are
    guessable, so a short window plus a slow, long one (in-process like the login limiter, so per worker)."""
    check_account_rate_limit(f"mfa:{user_id}", max_requests=10)
    check_account_rate_limit(f"mfa-hour:{user_id}", max_requests=20, window_seconds=3600)


def check_second_factor(db: Session, request: Request, user: User, code: str | None) -> None:
    if not code:
        raise HTTPException(status_code=403, detail=MFA_REQUIRED)
    throttle(user.id)
    locked = db.query(User).filter(User.id == user.id).with_for_update().populate_existing().first()
    if locked is None or not accept_code(locked, code):
        auth_audit.record(db, user, "auth.mfa_failed", request=request, throttle=auth_audit.FAILED_LOGIN_WINDOW)
        raise HTTPException(status_code=401, detail="Invalid two-factor code")
    # The spend (replay marker or used recovery code) is durable before any token exists: start_session logs and
    # swallows its own bookkeeping errors, which must never leave a code reusable. A failed commit raises here.
    db.commit()
