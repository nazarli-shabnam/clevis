"""TOTP two-factor management for the signed-in user (#1509), under ``/auth/me/mfa``.

``GET  /me/mfa``           whether it is on and how many recovery codes are left
``POST /me/mfa/setup``     start enrolment: a new secret and its ``otpauth://`` URI (needs the password)
``POST /me/mfa/enable``    confirm with a code from the app: turns it on, returns ten recovery codes once, ends
                           every session and returns a fresh token for the caller
``POST /me/mfa/disable``   turn it off (needs the password and a code or recovery code)

Sign-in itself is in ``auth.login`` (``code`` in the request). GitHub sign-in is not asked for a code: GitHub is
the identity provider there and has its own second factor."""

import logging
from datetime import datetime, timezone

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth, start_session
from src.core.db import User, get_db
from src.core.rate_limit import check_account_rate_limit, rate_limit
from src.repositories import session_repo
from src.routers.auth import _verify_password
from src.services import auth_audit, mfa, totp

logger = logging.getLogger(__name__)

router = APIRouter()
_limited = [Depends(rate_limit())]  # on the changes only: the status check is read on every Settings visit


class MfaStatus(BaseModel):
    enabled: bool
    recovery_codes_remaining: int


class SetupRequest(BaseModel):
    password: str | None = Field(default=None, max_length=1024)


class SetupResponse(BaseModel):
    secret: str
    otpauth_uri: str


class CodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class DisableRequest(CodeRequest):
    password: str | None = Field(default=None, max_length=1024)


class EnableResponse(BaseModel):
    recovery_codes: list[str]
    # A fresh session for the caller: every earlier token was ended, like after a password change.
    access_token: str
    user: UserOut


def _locked(db: Session, current: UserOut) -> User:
    user = db.query(User).filter(User.id == current.id).with_for_update().populate_existing().first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def _require_verified_email(user: User) -> None:
    """A squatter can register someone else's address and enrol a second factor there; the emailed links must never
    be able to remove one (that would let a mailbox thief do the same), so an unverified account cannot enrol."""
    if not user.email_verified:
        raise HTTPException(status_code=403, detail="Verify your email address before turning on two-factor")


def _check_password(user: User, password: str | None) -> None:
    """An account with a password must give it (a stolen session alone must not change the second factor); a
    GitHub-only account has none to give."""
    if user.password_hash and not (password and _verify_password(password, user.password_hash)):
        raise HTTPException(status_code=400, detail="Current password is incorrect")


@router.get("/me/mfa", response_model=MfaStatus)
def status(current: UserOut = Depends(require_auth), db: Session = Depends(get_db)):
    user = db.get(User, current.id)
    return MfaStatus(enabled=user.mfa_enabled, recovery_codes_remaining=len(user.totp_recovery_hashes or []))


@router.post("/me/mfa/setup", response_model=SetupResponse, dependencies=_limited)
def setup(body: SetupRequest, current: UserOut = Depends(require_auth), db: Session = Depends(get_db)):
    check_account_rate_limit(f"mfa-setup:{current.id}")
    user = _locked(db, current)
    if user.mfa_enabled:
        raise HTTPException(status_code=409, detail="Two-factor is already on; turn it off first to re-enrol")
    _require_verified_email(user)
    _check_password(user, body.password)
    secret = totp.new_secret()
    user.totp_secret_enc = totp.seal(secret)  # pending: not enforced until totp_enabled_at is set
    db.commit()
    return SetupResponse(secret=secret, otpauth_uri=totp.otpauth_uri(secret, user.email))


@router.post("/me/mfa/enable", response_model=EnableResponse, dependencies=_limited)
def enable(
    body: CodeRequest,
    request: Request,
    current: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    mfa.throttle(current.id)
    user = _locked(db, current)
    if user.mfa_enabled:
        raise HTTPException(status_code=409, detail="Two-factor is already on")
    if not user.totp_secret_enc:
        raise HTTPException(status_code=409, detail="Start setup first")
    _require_verified_email(user)
    try:
        secret = totp.unseal(user.totp_secret_enc)
    except InvalidToken:
        logger.warning("Cannot decrypt pending TOTP secret for user_id=%s", user.id)
        raise HTTPException(
            status_code=409,
            detail="Pending two-factor setup can no longer be read; start setup again",
        )
    step = totp.verify(secret, body.code)
    if step is None:
        raise HTTPException(status_code=400, detail="That code is not right. Check the app and try the new one.")
    codes = totp.new_recovery_codes()
    user.totp_enabled_at = datetime.now(timezone.utc)
    user.totp_last_step = step
    user.totp_recovery_hashes = [totp.hash_recovery(c) for c in codes]
    # Every session that exists now was opened without the second factor, including ones from before sessions were
    # listed, so end them all by the token version (as a password change does) and hand this one a fresh token.
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    auth_audit.record(db, user, "auth.mfa_enabled", request=request, commit=False)
    db.commit()
    db.refresh(user)
    token = start_session(db, request, user)
    return EnableResponse(
        recovery_codes=codes,
        access_token=token,
        user=UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin),
    )


@router.post("/me/mfa/disable", dependencies=_limited)
def disable(
    body: DisableRequest, request: Request, current: UserOut = Depends(require_auth), db: Session = Depends(get_db)
):
    mfa.throttle(current.id)
    user = _locked(db, current)
    if not user.mfa_enabled:
        raise HTTPException(status_code=409, detail="Two-factor is not on")
    _check_password(user, body.password)
    if not mfa.accept_code(user, body.code):
        db.rollback()
        auth_audit.record(db, user, "auth.mfa_failed", request=request, throttle=auth_audit.FAILED_LOGIN_WINDOW)
        raise HTTPException(status_code=400, detail="That code is not right")
    mfa.clear(user)
    auth_audit.record(db, user, "auth.mfa_disabled", request=request, commit=False)
    db.commit()
    return {"ok": True}
