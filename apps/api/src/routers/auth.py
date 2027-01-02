"""Auth router — /auth/*: setup/register/login, email verification, session management.

Login/register are rate-limited per IP (login also per email). Self-registered accounts
start unverified; setup() and accounts created by GitHub sign-in are verified immediately
since their email is already trusted.
"""

from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Annotated
import secrets

import bcrypt
from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from src.core.app_config import email_domain_allowed, registration_domains_restricted, registration_enabled
from src.core.auth import (
    SESSION_COOKIE_NAME,
    SETUP_LOCK_KEY,
    UserOut,
    clear_session_cookie,
    current_session_claims,
    current_session_id,
    decode_access_token,
    require_auth,
    require_workspace_admin,
    revoke_presented_tokens,
    set_session_cookie,
    start_session,
)
from src.core.config import settings
from src.core.db import Org, Tenant, User, get_db, set_session_tenant, set_session_user
from src.core.rate_limit import check_account_rate_limit, rate_limit
from src.repositories import audit_repo, invitation_repo, session_repo, tenant_repo
from src.services import account_deletion, auth_audit, email_change, github_app, github_oauth, mfa, password_reset, security_notice
from src.services.email import (
    EmailNotConfigured,
    is_configured as smtp_configured,
    send_email_change_email,
    send_email_changed_notice,
    send_password_reset_email,
    send_password_setup_email,
    send_verification_email,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_MIN_PASSWORD_LEN = 12
# bcrypt's hard limit (bcrypt==4.2.1 truncates silently past this) -- must be validated
# (rejected, not truncated) before hashing, or two passwords sharing the first 72 bytes
# would hash identically.
_MAX_PASSWORD_LEN = 72
_VERIFY_TOKEN_TTL = timedelta(hours=24)


def email_verification_required(db: Session) -> bool:
    """Whether an account must verify its email before it can sign in: when self-signup is limited to approved
    domains (the domain list is only worth anything if the address is proven) or when SMTP is configured (the
    verification email can actually be delivered). Open instances without either keep instant sign-up."""
    return registration_domains_restricted(db) or smtp_configured()


def _generate_verification_token(user: User) -> None:
    """Sets a fresh verification token/expiry on `user`. Caller must db.commit() before
    calling _send_verification_email_best_effort, so the email is only sent once the
    token is durably persisted."""
    user.email_verify_token = secrets.token_urlsafe(32)
    user.email_verify_token_expires_at = datetime.now(timezone.utc) + _VERIFY_TOKEN_TTL


def _send_verification_email_best_effort(user: User) -> None:
    """Tries to email the already-persisted verification token on `user` (see
    _generate_verification_token). Never raises -- registration/resend must succeed
    regardless of whether SMTP is configured or the send itself fails."""
    try:
        verify_url = f"{settings.cors_origins[0]}/verify-email?token={user.email_verify_token}"
        send_verification_email(user.email, verify_url)
    except EmailNotConfigured:
        logger.warning("SMTP not configured -- skipping verification email for %s", user.email)
    except Exception:
        # Also catches IndexError from an empty CORS_ORIGINS -- must never raise, or
        # registration itself would break.
        logger.exception("failed to send verification email to %s", user.email)


# Checked when no real password_hash exists, so a login for a nonexistent email pays the
# same bcrypt cost as a real one -- avoids a timing side-channel revealing registered emails.
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"clevis-timing-safety-dummy", bcrypt.gensalt()).decode()


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def _verify_password(password: str, password_hash: str | None) -> bool:
    password_bytes = password.encode()
    # An oversized guess is always wrong (setup()/register() reject over-length passwords
    # before hashing), but still run a real bcrypt call so timing doesn't leak that fact.
    if len(password_bytes) > _MAX_PASSWORD_LEN:
        password_bytes = password_bytes[:_MAX_PASSWORD_LEN]
        bcrypt.checkpw(password_bytes, (password_hash or _DUMMY_PASSWORD_HASH).encode())
        return False
    if not password_hash:
        bcrypt.checkpw(password_bytes, _DUMMY_PASSWORD_HASH.encode())
        return False
    return bcrypt.checkpw(password_bytes, password_hash.encode())


# The name is embedded in every session JWT, so an unbounded one makes tokens too big for cookies
# and proxy header limits.
_MAX_NAME_LEN = 100

# Request-size bound on password fields, well above the 72-byte bcrypt limit the handlers enforce, so an
# oversized body is refused at parsing instead of being carried into the handler.
_PASSWORD_FIELD_MAX_LEN = 1024
_Password = Annotated[str, Field(max_length=_PASSWORD_FIELD_MAX_LEN)]


class SetupRequest(BaseModel):
    email: EmailStr
    name: str | None = Field(default=None, max_length=_MAX_NAME_LEN)
    password: _Password


class RegisterRequest(BaseModel):
    email: EmailStr
    name: str | None = Field(default=None, max_length=_MAX_NAME_LEN)
    password: _Password
    # The token of a pending invitation addressed to `email`: lets that person sign up while self-registration
    # is off. Anything else is ignored when registration is open.
    invite_token: str | None = Field(default=None, max_length=200)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(max_length=2000)
    password: _Password


class ChangePasswordRequest(BaseModel):
    current_password: _Password
    new_password: _Password


class ChangeEmailRequest(BaseModel):
    new_email: EmailStr
    password: _Password


class ConfirmEmailChangeRequest(BaseModel):
    token: str = Field(max_length=2000)
    password: _Password


class DeleteAccountRequest(BaseModel):
    # Typing the account's own address guards against a mis-click or a copied request; the password (when the
    # account has one) proves it is really the owner.
    confirm_email: str = Field(max_length=320)
    password: _Password | None = None


class UnlinkGithubRequest(BaseModel):
    password: _Password


class LoginRequest(BaseModel):
    email: EmailStr
    password: _Password
    # An authenticator code or a recovery code, for an account with two-factor on (answered 403 "mfa_required"
    # when it is on and this is missing).
    code: str | None = Field(default=None, max_length=32)


class PendingInvitationSummary(BaseModel):
    # Excludes the invite token: email isn't verified yet at register()/login() time, so
    # this must stay informational only, never a shortcut to accepting the invitation.
    org_login: str
    expires_at: datetime


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut
    pending_invitations: list[PendingInvitationSummary] = []


class VerificationPendingResponse(BaseModel):
    """Answer to /auth/register when the address must be verified before the account can sign in."""

    verification_required: bool = True
    email: str
    # False without SMTP: nothing was (or could be) sent, so the UI must not say a link is on its way.
    email_sent: bool = False


class MeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    name: str | None
    is_workspace_admin: bool
    email_verified: bool
    created_at: datetime
    # Set once a GitHub account is linked (sign-in with GitHub, or Settings > Profile for a password account).
    github_login: str | None = None
    # False for a GitHub-only account: change-password / change-email can only fail for it (the UI hides them).
    has_password: bool = True
    mfa_enabled: bool = False
    # Whether a sign-in from a device the account has not used before is emailed to it.
    notify_new_device: bool = True


class PatchMeRequest(BaseModel):
    name: str | None = None
    notify_new_device: bool | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _blank_name_clears(cls, value: object) -> object:
        """Stripped before the length check; blank means "no display name" (stored as NULL)."""
        if not isinstance(value, str):
            return value
        value = value.strip()
        if len(value) > _MAX_NAME_LEN:
            raise ValueError(f"name must be at most {_MAX_NAME_LEN} characters")
        return value or None


class SetupRequiredResponse(BaseModel):
    setup_required: bool
    # Booleans only: this endpoint is unauthenticated. They let the sign-in pages hide options that
    # would only fail after the user filled in a form or went through the GitHub redirect.
    registration_enabled: bool = True
    github_oauth_enabled: bool = False
    # The App's slug is public (it is in its github.com URL); the UI builds install links from it.
    # github_app_configured says whether the API holds the App's credentials, so a missing slug can be
    # told apart from an App that was never set up.
    github_app_configured: bool = False
    github_app_slug: str | None = None
    # GitHub refused the App's credentials (deleted App or revoked key), so there is nothing to install.
    github_app_rejected: bool = False
    github_app_checking: bool = False


class VerifyEmailRequest(BaseModel):
    token: str = Field(max_length=2000)
    password: _Password


class VerifyEmailResponse(BaseModel):
    ok: bool


class AdminVerifyEmailRequest(BaseModel):
    email: EmailStr


class ResendVerificationResponse(BaseModel):
    ok: bool
    already_verified: bool = False


def _pending_invitations_for(db: Session, email: str) -> list[PendingInvitationSummary]:
    """Invitations sent to this email that are still pending and unexpired — surfaced
    at register/login so a user doesn't need the original invite link to discover them."""
    invitations = invitation_repo.list_pending_for_email(db, email)
    if not invitations:
        return []
    org_ids = [inv.org_id for inv in invitations]
    orgs_by_id = {org.id: org for org in db.query(Org).filter(Org.id.in_(org_ids)).all()}
    return [
        PendingInvitationSummary(org_login=orgs_by_id[inv.org_id].github_login, expires_at=inv.expires_at)
        for inv in invitations
        if inv.org_id in orgs_by_id
    ]


@router.get("/setup-required", response_model=SetupRequiredResponse)
def setup_required(db: Session = Depends(get_db)):
    """No auth required — used by the UI before any redirect decision."""
    count = db.query(User).count()
    app_slug, app_rejected, app_checking = github_app.get_app_slug_state()
    try:
        signup_open = registration_enabled(db)
    except SQLAlchemyError:
        # Only a UI hint (the register route enforces it); don't take the login page down with it.
        db.rollback()
        signup_open = True
    return {
        "setup_required": count == 0,
        "registration_enabled": signup_open,
        "github_oauth_enabled": github_oauth.is_configured(),
        "github_app_configured": github_app.credentials_configured(),
        "github_app_slug": app_slug,
        "github_app_rejected": app_rejected,
        "github_app_checking": app_checking,
    }


@router.post("/setup", response_model=TokenResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(rate_limit())])
def setup(body: SetupRequest, request: Request, db: Session = Depends(get_db)):
    """First-run only. Returns 409 if any user already exists."""
    # Two concurrent calls could both pass count()==0 before either commits -- no unique
    # constraint catches this. The advisory lock serializes check-then-insert.
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SETUP_LOCK_KEY})
    if db.query(User).count() > 0:
        raise HTTPException(status_code=409, detail="Setup already complete")
    if len(body.password) < _MIN_PASSWORD_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"Password must be at least {_MIN_PASSWORD_LEN} characters",
        )
    if len(body.password.encode()) > _MAX_PASSWORD_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"Password must be at most {_MAX_PASSWORD_LEN} bytes",
        )
    user = User(
        email=body.email.lower(),
        name=body.name,
        password_hash=_hash_password(body.password),
        is_workspace_admin=True,
        # Trusted: only the deploying operator can run first-boot setup.
        email_verified=True,
    )
    db.add(user)
    try:
        # flush (not commit) so the personal tenant/membership land in the same
        # transaction as this user, avoiding an orphaned User with no personal tenant.
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Setup already complete") from None
    set_session_user(db, user.id)
    tenant_repo.ensure_personal_tenant(db, user.id, commit=False)
    db.commit()
    db.refresh(user)
    token = start_session(db, request, user)
    # A sign-in like any other: without its row the next device would have nothing to be compared with.
    auth_audit.record(db, user, "auth.login", request=request, extra={"method": "setup"})
    return {"access_token": token, "user": UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin)}


def _holds_invitation_for(db: Session, email: str, token: str | None) -> bool:
    """True if `token` is a pending, unexpired invitation addressed to `email`: the invitation link proves the
    caller was invited, so it opens a closed registration for that one address."""
    if not token:
        return False
    # Bytes, because compare_digest() raises a TypeError for a str with non-ASCII characters.
    return any(
        secrets.compare_digest(invitation.token.encode(), token.encode())
        for invitation in invitation_repo.list_usable_for_email(db, email)
    )


@router.post(
    "/register",
    response_model=TokenResponse | VerificationPendingResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit())],
)
def register(body: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    """Creates a non-admin account. 409 if setup hasn't run yet; 403 if registration is disabled."""
    if db.query(User).count() == 0:
        raise HTTPException(status_code=409, detail="Setup must be completed before registration")
    # An invitation for this address opens a closed or domain-restricted registration; open self-signup must
    # also match allowed_registration_domains (unset = any address).
    if not _holds_invitation_for(db, body.email, body.invite_token):
        if not registration_enabled(db):
            raise HTTPException(status_code=403, detail="Registration is disabled")
        if not email_domain_allowed(db, body.email):
            raise HTTPException(status_code=403, detail="Registration is limited to approved email domains")
    if len(body.password) < _MIN_PASSWORD_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"Password must be at least {_MIN_PASSWORD_LEN} characters",
        )
    if len(body.password.encode()) > _MAX_PASSWORD_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"Password must be at most {_MAX_PASSWORD_LEN} bytes",
        )
    # Deliberately distinguishable (409), unlike login and forgot-password: a sign-up form has to say why it failed.
    # Accepted enumeration tradeoff, limited by the per-IP rate limit; see AGENTS.md (#1258).
    if db.query(User).filter(func.lower(User.email) == body.email.lower()).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    user = User(
        email=body.email.lower(),
        name=body.name,
        password_hash=_hash_password(body.password),
        is_workspace_admin=False,
        email_verified=False,
    )
    db.add(user)
    try:
        # flush (not commit) so user.id is ready for the verification token below; also
        # where a concurrent /auth/register race on the same email surfaces (unique
        # constraint raises here instead of a raw 500 at commit).
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    _generate_verification_token(user)
    # commit=False: land the personal tenant/membership in the same transaction as this user.
    set_session_user(db, user.id)
    tenant_repo.ensure_personal_tenant(db, user.id, commit=False)
    db.commit()
    db.refresh(user)
    # Only send the real email after the commit above succeeds -- see
    # _generate_verification_token's docstring for why the two are split.
    _send_verification_email_best_effort(user)
    if email_verification_required(db):
        # No session: the address is not proven yet, and the domain list (or the verification email) is only
        # worth anything if the account is unusable until the mailbox owner follows the emailed link.
        return {"verification_required": True, "email": user.email, "email_sent": smtp_configured()}
    token = start_session(db, request, user)
    auth_audit.record(db, user, "auth.login", request=request, extra={"method": "register"})
    return {
        "access_token": token,
        "user": UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin),
        # Never populated here: email isn't verified yet, so looking this up would let an
        # attacker learn a victim's pending invites just by registering with their email.
        "pending_invitations": [],
    }


@router.post("/verify-email", response_model=VerifyEmailResponse, dependencies=[Depends(rate_limit())])
def verify_email(body: VerifyEmailRequest, request: Request, db: Session = Depends(get_db)):
    # Locked like reset_password so a concurrent login cannot keep a session this change is meant to end.
    user = db.query(User).filter(User.email_verify_token == body.token).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=400, detail="Invalid or expired verification link")
    if (
        user.email_verify_token_expires_at is None
        or user.email_verify_token_expires_at < datetime.now(timezone.utc)
    ):
        raise HTTPException(status_code=400, detail="Invalid or expired verification link")
    _check_new_password(body.password)
    # Anyone can register an unverified account for someone else's address with a password they chose (#1322),
    # so the mailbox owner sets the password here and every earlier password and session stops working.
    user.password_hash = _hash_password(body.password)
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    unlinked = _drop_unproven_github_link(db, user)
    user.email_verified = True
    user.email_verify_token = None
    user.email_verify_token_expires_at = None
    # Verification gates accepting org invitations, so when an address became verified belongs in the audit view.
    auth_audit.record(db, user, "auth.email_verified", request=request, extra=unlinked, commit=False)
    db.commit()
    return {"ok": True}


@router.post("/admin/verify-email", response_model=ResendVerificationResponse, dependencies=[Depends(rate_limit())])
def admin_verify_email(
    body: AdminVerifyEmailRequest,
    admin: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
):
    """Mark an account's email verified without the emailed link: the way out on a deployment with no SMTP,
    where an invited password user could otherwise never accept an invitation. Workspace admins only, audited.
    Refused when SMTP is configured: the emailed link proves ownership of the address, and this must not become
    a way around it."""
    if smtp_configured():
        raise HTTPException(
            status_code=409, detail="Email is configured on this server: the user can verify with the emailed link"
        )
    user = db.query(User).filter(func.lower(User.email) == body.email.lower()).first()
    if user is None:
        raise HTTPException(status_code=404, detail="No account with that email")
    if user.email_verified:
        return {"ok": True, "already_verified": True}
    unlinked = _drop_unproven_github_link(db, user)
    if unlinked:
        # Whoever linked that identity may be signed in through it.
        user.token_version += 1
        session_repo.forget_all(db, user.id)
    user.email_verified = True
    user.email_verify_token = None
    user.email_verify_token_expires_at = None
    # The change and its audit row commit together, attributed to the acting admin's personal tenant (as
    # config.update is): this is an instance-level action.
    try:
        audit_repo.write(
            db, admin.email, "user.email_verified_by_admin", user.email, {"user_id": user.id, **(unlinked or {})},
            tenant_id=tenant_repo.ensure_personal_tenant(db, admin.id, commit=False).id, commit=False,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"ok": True}


def _drop_unproven_github_link(db: Session, user: User) -> dict | None:
    """Call before an account that was unverified is taken over by the owner of its address (verification link,
    password reset, email change, admin verify, operator CLI). Anyone can register someone else's address and
    link their own GitHub identity to that row (#1383); once the real owner has the account, neither that
    identity nor the org memberships it granted may stay. Returns an audit payload when a link was removed,
    else None. A verified account keeps its link.

    An org that would be left without an admin keeps the row, as ``invite`` so another admin (or the holder)
    can manage it: GitHub can no longer match it."""
    if user.email_verified or user.github_user_id is None:
        return None
    # Only the RLS self-access setting, not set_session_user: in the admin path the session stays the admin's.
    db.execute(text(f"SET LOCAL app.user_id = {int(user.id)}"))
    removed, kept = [], []
    for org, membership in tenant_repo.list_org_memberships_for_user(db, user.id):
        if membership.source != "github":
            continue
        db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
        # Admin set first, then the row (the order removals use), and decide from what is locked: a GitHub
        # sign-in can promote it meanwhile.
        admins = tenant_repo.count_admins_locked(db, org.tenant_id)
        membership = tenant_repo.get_membership(db, org.tenant_id, user.id, for_update=True)
        if membership is None or membership.source != "github":
            continue
        previous_role = membership.role
        if previous_role == "admin" and admins <= 1:
            membership.source = "invite"
            db.flush()
            kept.append(org.github_login)
        else:
            tenant_repo.delete_membership(db, org.tenant_id, user.id, commit=False)
            removed.append(org.github_login)
        audit_repo.write(
            db, user.email, "membership.github_unlinked", org.github_login,
            {"user_id": user.id, "previous_role": previous_role, "source": "github",
             "kept_as_invite": org.github_login in kept},
            tenant_id=org.tenant_id, commit=False,
        )
    dropped = {"github_unlinked": user.github_login, "memberships_removed": removed, "memberships_kept": kept}
    user.github_user_id = None
    user.github_login = None
    user.avatar_url = None
    return dropped


def _check_new_password(password: str) -> None:
    """The same length rules as registration (bcrypt only reads the first 72 bytes)."""
    if len(password) < _MIN_PASSWORD_LEN:
        raise HTTPException(status_code=422, detail=f"Password must be at least {_MIN_PASSWORD_LEN} characters")
    if len(password.encode()) > _MAX_PASSWORD_LEN:
        raise HTTPException(status_code=422, detail=f"Password must be at most {_MAX_PASSWORD_LEN} bytes")


def _send_password_reset_email(to_email: str, token: str) -> None:
    """Runs after the response, so the time to answer does not depend on whether the account exists or the
    mail server is slow. Never raises (the link is built here so an empty CORS_ORIGINS cannot fail the request)."""
    try:
        send_password_reset_email(to_email, f"{settings.cors_origins[0]}/reset-password?token={token}")
    except EmailNotConfigured:
        logger.warning("SMTP not configured -- cannot send a password reset email to %s", to_email)
    except Exception:
        logger.exception("failed to send a password reset email to %s", to_email)


@router.post("/forgot-password", response_model=VerifyEmailResponse, dependencies=[Depends(rate_limit())])
def forgot_password(body: ForgotPasswordRequest, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Email a password-reset link. Always answers the same 200, whether or not the account exists (or has a
    password at all; GitHub-only accounts have none to reset), so it cannot be used to find registered emails."""
    check_account_rate_limit(f"forgot-password:{body.email.lower()}")
    user = db.query(User).filter(func.lower(User.email) == body.email.lower()).first()
    if user is not None and user.password_hash:
        token = password_reset.make_token(user.id, user.password_hash, user.email)
        background.add_task(_send_password_reset_email, user.email, token)
    return {"ok": True}


@router.post("/reset-password", response_model=VerifyEmailResponse, dependencies=[Depends(rate_limit())])
def reset_password(body: ResetPasswordRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Set a new password with the emailed token. The token stops working once it is used (the password hash it
    was issued against has changed), every existing session is signed out, and, because the link reached the
    mailbox, the email is marked verified."""
    invalid = HTTPException(status_code=400, detail="This reset link is invalid or has expired")
    # A first-password link (POST /me/password-setup) is the same page and endpoint; it is good only while the
    # account still has no password, a reset link only while it has the one it was issued against.
    first_password = False
    parsed = password_reset.user_id_from_token(body.token)
    if parsed is None:
        parsed = password_reset.user_id_from_setup_token(body.token)
        first_password = parsed is not None
    if parsed is None:
        raise invalid
    user_id, fingerprint = parsed
    # Locked so an overlapping password change cannot leave a session that survives this reset.
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise invalid
    if first_password:
        if not password_reset.matches_no_password(fingerprint, user.password_hash, user.email):
            raise invalid
    elif not password_reset.matches_current_password(fingerprint, user.password_hash, user.email):
        raise invalid
    _check_new_password(body.password)
    user.password_hash = _hash_password(body.password)
    user.token_version += 1
    unlinked = _drop_unproven_github_link(db, user)
    user.email_verified = True
    user.email_verify_token = None
    user.email_verify_token_expires_at = None
    session_repo.forget_all(db, user.id)
    # Committed with the change: a reset is never applied without its audit row.
    auth_audit.record(
        db, user, "auth.password_set" if first_password else "auth.password_reset",
        request=request, extra=unlinked, commit=False,
    )
    db.commit()
    security_notice.queue(background, user, "password_reset", request)
    return {"ok": True}


@router.post("/me/password-setup", response_model=VerifyEmailResponse, dependencies=[Depends(rate_limit())])
def request_password_setup(
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Email the caller a link to set a first password, for an account that signs in with GitHub only. The link
    goes to the account's verified address, so a stolen session alone cannot set a password it then knows."""
    check_account_rate_limit(f"password-setup:{current_user.id}")
    user = db.query(User).filter(User.id == current_user.id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.password_hash:
        raise HTTPException(status_code=409, detail="This account already has a password")
    if not user.email_verified:
        raise HTTPException(status_code=409, detail="Verify your email address first")
    token = password_reset.make_setup_token(user.id, user.email)
    try:
        send_password_setup_email(user.email, f"{settings.cors_origins[0]}/reset-password?token={token}")
    except EmailNotConfigured:
        raise HTTPException(
            status_code=409, detail="This server can't send email, so the link can't be sent. Ask an admin to configure SMTP."
        ) from None
    except Exception:
        logger.exception("failed to send a password setup email to %s", user.email)
        raise HTTPException(status_code=502, detail="The email couldn't be sent. Try again.") from None
    return {"ok": True}


@router.post("/github/unlink", response_model=TokenResponse, dependencies=[Depends(rate_limit())])
def unlink_github(
    body: UnlinkGithubRequest,
    request: Request,
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Remove the GitHub identity from the caller's account. Needs the account password (so the account keeps
    another way in) and refuses when the account has none. Organization memberships that GitHub granted
    (``source="github"``) go with the identity: nothing can verify or revoke them any more. Refused when that would
    leave an organization with no admin. Every other session is signed out; the caller gets a fresh token.
    A POST with a body, like ``/me/delete``, so every client can send it."""
    check_account_rate_limit(f"github-unlink:{current_user.id}")
    user = db.query(User).filter(User.id == current_user.id).with_for_update().populate_existing().first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.github_user_id is None:
        raise HTTPException(status_code=409, detail="No GitHub account is linked")
    if not user.password_hash:
        raise HTTPException(status_code=409, detail="Set a password first, so you can still sign in after unlinking")
    if not _verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=400, detail="Password is incorrect")

    github_login = user.github_login
    granted = [
        (org, membership)
        for org, membership in tenant_repo.list_org_memberships_for_user(db, user.id)
        if membership.source == "github"
    ]
    blocked = []
    for org, membership in granted:
        if membership.role == "admin":
            # Admin rows are only visible under the org's tenant context (RLS), as in account deletion.
            db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
            if tenant_repo.count_admins_locked(db, org.tenant_id) <= 1:
                blocked.append(org.github_login)
    if blocked:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"You are the only admin of {', '.join(blocked)}; make someone else an admin first",
        )
    removed = []
    for org, membership in granted:
        db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
        tenant_repo.delete_membership(db, org.tenant_id, user.id, commit=False)
        audit_repo.write(
            db, user.email, "membership.github_unlinked", org.github_login,
            {"user_id": user.id, "previous_role": membership.role, "source": "github"},
            tenant_id=org.tenant_id, commit=False,
        )
        removed.append(org.github_login)

    user.github_user_id = None
    user.github_login = None
    user.avatar_url = None
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    # Last: it sets the session's tenant to the user's personal one for its own insert.
    auth_audit.record(
        db, user, "auth.github_unlinked", request=request,
        extra={"github_login": github_login, "memberships_removed": removed}, commit=False,
    )
    db.commit()
    db.refresh(user)
    token = start_session(db, request, user)
    return {
        "access_token": token,
        "user": UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin),
        "pending_invitations": [],
    }


@router.post("/me/password", response_model=TokenResponse, dependencies=[Depends(rate_limit())])
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    background: BackgroundTasks,
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Change the caller's password (their current one is required). Every other session is signed out; the
    caller gets a fresh token so this one stays signed in."""
    # A stolen session must not be able to guess the current password at full speed.
    check_account_rate_limit(f"change-password:{current_user.id}")
    # populate_existing: require_auth already loaded this row into the session, and a plain locked re-query
    # would hand back that possibly stale object, so a password change or sign-out-everywhere that committed
    # while this request waited for the lock would be checked against and overwritten from old values.
    user = db.query(User).filter(User.id == current_user.id).with_for_update().populate_existing().first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.password_hash:
        raise HTTPException(status_code=400, detail="This account signs in with GitHub and has no password")
    if not _verify_password(body.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    _check_new_password(body.new_password)
    user.password_hash = _hash_password(body.new_password)
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    auth_audit.record(db, user, "auth.password_changed", request=request, commit=False)
    db.commit()
    db.refresh(user)
    security_notice.queue(background, user, "password_changed", request)
    token = start_session(db, request, user)
    return {
        "access_token": token,
        "user": UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin),
        "pending_invitations": [],
    }


def _send_email_change_email(to_email: str, token: str, account_email: str) -> None:
    """Runs after the response. Never raises (the link is built here so an empty CORS_ORIGINS cannot fail the request)."""
    try:
        send_email_change_email(to_email, f"{settings.cors_origins[0]}/confirm-email-change?token={token}", account_email)
    except EmailNotConfigured:
        logger.warning("SMTP not configured -- cannot send an email-change confirmation to %s", to_email)
    except Exception:
        logger.exception("failed to send an email-change confirmation to %s", to_email)


def _send_email_changed_notice(old_email: str, new_email: str) -> None:
    """Runs after the response. Never raises: the change is already committed."""
    try:
        send_email_changed_notice(old_email, new_email)
    except EmailNotConfigured:
        logger.warning("SMTP not configured -- cannot tell %s that its account email was changed", old_email)
    except Exception:
        logger.exception("failed to tell %s that its account email was changed", old_email)


@router.post("/me/email", response_model=VerifyEmailResponse, dependencies=[Depends(rate_limit())])
def request_email_change(
    body: ChangeEmailRequest,
    background: BackgroundTasks,
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Ask to change the account email. A confirmation link goes to the NEW address and nothing changes until it
    is opened (so a typo can't lock the account out, and nobody can claim an address they don't control). Needs
    the account password and a configured mail server; pending invitations stay bound to the old address."""
    check_account_rate_limit(f"change-email:{current_user.id}")
    user = db.query(User).filter(User.id == current_user.id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.password_hash:
        raise HTTPException(status_code=400, detail="This account signs in with GitHub, and its email follows GitHub")
    if not _verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=400, detail="Password is incorrect")
    if not smtp_configured():
        raise HTTPException(
            status_code=409, detail="Email isn't configured on this server, so a confirmation link can't be sent"
        )
    new_email = body.new_email.lower()
    if new_email == user.email.lower():
        raise HTTPException(status_code=400, detail="That is already your email address")
    holder = db.query(User).filter(func.lower(User.email) == new_email).first()
    # An unclaimed self-registration does not block the address: whoever opens the link in this mailbox replaces it
    # (see confirm_email_change). Nothing is deleted here, since the requester has not proven the mailbox yet.
    if holder is not None and not account_deletion.is_unclaimed_registration(holder):
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    token = email_change.make_token(user, new_email)
    background.add_task(_send_email_change_email, new_email, token, user.email)
    return {"ok": True}


@router.post("/confirm-email-change", response_model=VerifyEmailResponse, dependencies=[Depends(rate_limit())])
def confirm_email_change(
    body: ConfirmEmailChangeRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)
):
    """Apply a confirmed email change. Takes the link *and* the account's password: the link proves the new
    mailbox, the password proves the person opening it is the one who asked, so a stranger who only opens an
    unsolicited link cannot hand the requester an account verified as them. Every
    session is signed out (the session tokens carry the old address), and the link works once. The old address
    is told afterwards, so an owner whose account was moved by someone else hears of it."""
    invalid = HTTPException(status_code=400, detail="This confirmation link is invalid or has expired")
    parsed = email_change.parse_token(body.token)
    if parsed is None:
        raise invalid
    user_id, new_email, fingerprint = parsed
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None or not email_change.matches_current_state(fingerprint, user):
        raise invalid
    check_account_rate_limit(f"confirm-email-change:{user.id}")
    if not user.password_hash or not _verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=400, detail="Password is incorrect")
    replaced_user_id: int | None = None
    holder = db.query(User).filter(func.lower(User.email) == new_email, User.id != user.id).with_for_update().first()
    if holder is not None:
        if not account_deletion.is_unclaimed_registration(holder):
            raise HTTPException(status_code=409, detail="An account with this email already exists")
        # The link reached this mailbox, which the unverified registrant never proved, so their row is replaced
        # (as a GitHub sign-in does): deleting it frees the address and ends its sessions.
        replaced_user_id = holder.id
        set_session_user(db, holder.id)
        try:
            account_deletion.delete_account(db, holder)
        except account_deletion.AccountDeletionRefused:
            db.rollback()
            raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    old_email, was_verified = user.email, user.email_verified
    unlinked = _drop_unproven_github_link(db, user)
    user.email = new_email
    user.email_verified = True
    user.email_verify_token = None
    user.email_verify_token_expires_at = None
    user.token_version += 1
    session_repo.forget_all(db, user.id)
    # Under the old address, so the account's history is not split at the change (from/to are in the payload).
    auth_audit.record(
        db, user, "auth.email_changed", request=request,
        extra={"from": old_email, "to": new_email, **(unlinked or {})}, commit=False, email=old_email,
    )
    if replaced_user_id is not None:
        auth_audit.record(db, user, "auth.unverified_registration_replaced", extra={"replaced_user_id": replaced_user_id}, commit=False)
    try:
        db.flush()
        # Only an address the account had proved carries over: an unverified one received nothing.
        if was_verified:
            email_change.move_org_alerts(db, user.id, old_email, new_email)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    background.add_task(_send_email_changed_notice, old_email, new_email)
    return {"ok": True}


@router.post("/me/delete", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(rate_limit())])
def delete_my_account(
    body: DeleteAccountRequest,
    response: Response,
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Delete the caller's own account and personal data (see ``services/account_deletion``). Needs the
    account's email typed back and, for a password account, the password. Refused (409) for the workspace admin
    and for the only admin of an organization. A POST, not a DELETE with a body, so every client can send it."""
    check_account_rate_limit(f"delete-account:{current_user.id}")
    user = db.query(User).filter(User.id == current_user.id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if body.confirm_email.strip().lower() != user.email.lower():
        raise HTTPException(status_code=400, detail="Type your account's email address to confirm")
    if user.password_hash and not _verify_password(body.password or "", user.password_hash):
        raise HTTPException(status_code=400, detail="Password is incorrect")
    try:
        account_deletion.delete_account(db, user)
        db.commit()
    except account_deletion.AccountDeletionRefused as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="; ".join(exc.reasons)) from None
    except IntegrityError:
        db.rollback()
        logger.exception("account deletion hit a reference it does not clear")
        raise HTTPException(
            status_code=409, detail="This account is still referenced by other data; ask an administrator to remove it"
        ) from None
    clear_session_cookie(response)


@router.post("/resend-verification", response_model=ResendVerificationResponse, dependencies=[Depends(rate_limit())])
def resend_verification(
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == current_user.id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.email_verified:
        return {"ok": True, "already_verified": True}
    if not smtp_configured():
        # Same answer as /auth/me/email: the mail can never arrive, so don't say it was sent.
        raise HTTPException(
            status_code=409,
            detail="Email isn't configured on this server, so a verification link can't be sent. Ask an administrator to verify your email",
        )
    check_account_rate_limit(f"resend-verification:{user.email.lower()}")
    _generate_verification_token(user)
    db.commit()
    _send_verification_email_best_effort(user)
    return {"ok": True}


_http_bearer = HTTPBearer(auto_error=False)


@router.post("/logout")
def logout(
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_http_bearer),
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    db: Session = Depends(get_db),
):
    """End this session: revoke the presented JWT(s) server-side and clear the httpOnly cookie.

    Both the Bearer token and the session cookie are revoked when present. A copied token stops working immediately; the user's other sessions are untouched (use
    ``/me/revoke-sessions`` to end them all). Succeeds even without a valid token; if the denylist
    write fails it still clears the cookie but answers 503.
    """
    try:
        revoke_presented_tokens(db, credentials.credentials if credentials else None, session)
    except Exception:
        # The denylist is unreachable. Still delete the cookie -- otherwise an unrevoked cookie would
        # sign the browser back in once the DB recovers -- and say so, so the client warns the user that
        # the server-side session may still be live. (An HTTPException would drop the cookie header.)
        logger.exception("logout could not revoke the presented session token(s)")
        try:
            db.rollback()
        except Exception:
            # A dead connection can fail the rollback too; that must not cost the cookie deletion.
            logger.exception("rollback failed after a logout revocation error")
        failed = JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Signed out locally, but the session could not be revoked on the server. Try again."},
        )
        clear_session_cookie(failed)
        return failed
    clear_session_cookie(response)
    return {"ok": True}


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(rate_limit())])
def login(body: LoginRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Returns a JWT on valid credentials. Always returns 401 on failure (no field leaking)."""
    # Per-account limit in addition to the per-IP one -- catches credential stuffing
    # spread across many source IPs targeting one victim.
    check_account_rate_limit(f"login:{body.email.lower()}")
    user = db.query(User).filter(func.lower(User.email) == body.email.lower()).first()
    # Called unconditionally (not short-circuited by "not user or ...") -- short-circuiting
    # would skip bcrypt for a nonexistent user, reopening the timing side-channel.
    password_ok = _verify_password(body.password, user.password_hash if user else None)
    if not user or not password_ok:
        # Only a real account has a trail to write to (an attacker-chosen email is not recorded), and the row
        # is throttled per account so guessing in a loop cannot flood the table.
        if user:
            auth_audit.record(db, user, "auth.login_failed", request=request, throttle=auth_audit.FAILED_LOGIN_WINDOW)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not user.email_verified and email_verification_required(db):
        # Only reached with the right password, so this tells nobody anything they could not already do. Without
        # SMTP nothing was sent: point at an admin instead of at a link that does not exist.
        detail = (
            "Verify your email first: follow the link we sent you"
            if smtp_configured()
            else "Ask a workspace admin to verify your account"
        )
        raise HTTPException(status_code=403, detail=detail)
    if user.totp_enabled_at is not None:
        # Only reached with the right password. A password reset or email change never gets around this: both
        # leave the second factor in place and neither starts a session.
        mfa.check_second_factor(db, request, user, body.code)
    # Before this sign-in's own audit row exists, so the device is compared with the earlier ones.
    security_notice.queue_if_new_device(db, background, user, request)
    token = start_session(db, request, user)
    auth_audit.record(db, user, "auth.login", request=request, extra={"method": "password"})
    return {
        "access_token": token,
        "user": UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin),
        # Same rule as register(): an unverified address isn't proof of inbox control, and
        # anyone can self-register with a victim's email, so don't list that email's invites.
        "pending_invitations": _pending_invitations_for(db, user.email) if user.email_verified else [],
    }


@router.get("/me", response_model=MeResponse)
def get_me(current_user: UserOut = Depends(require_auth), db: Session = Depends(get_db)):
    """Returns full profile of the authenticated user."""
    user = db.query(User).filter(User.id == current_user.id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.patch("/me", response_model=MeResponse)
def patch_me(
    body: PatchMeRequest,
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Update the authenticated user's display name."""
    user = db.query(User).filter(User.id == current_user.id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # An omitted name leaves it alone; null or blank clears it.
    if "name" in body.model_fields_set:
        user.name = body.name
    if body.notify_new_device is not None:
        user.notify_new_device = body.notify_new_device
    db.commit()
    db.refresh(user)
    return user


@router.post("/me/revoke-sessions")
def revoke_sessions(
    request: Request,
    background: BackgroundTasks,
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Invalidate every previously issued JWT for the caller (log out everywhere)."""
    # Locked and refreshed (see change_password): the bump is read-modify-write, so it must start from the
    # committed value or a concurrent bump would be overwritten with the same number and a new token survive.
    user = db.query(User).filter(User.id == current_user.id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.token_version += 1
    # Every token is dead now, so none of them belongs in the active-sessions list.
    session_repo.forget_all(db, user.id)
    # Committed with the revoke, so a signed-out-everywhere account always has its row.
    auth_audit.record(db, user, "auth.sessions_revoked_all", request=request, commit=False)
    db.commit()
    security_notice.queue(background, user, "sessions_revoked_all", request)
    return {"ok": True}


def _belongs_to(token: str | None, user_id: int) -> bool:
    """Whether ``token`` is a valid session JWT of this user (a browser can carry another account's cookie)."""
    if not token:
        return False
    try:
        return decode_access_token(token).get("sub") == str(user_id)
    except HTTPException:
        return False


class RevokeOthersResponse(TokenResponse):
    # Sessions Clevis had a record of, other than this one, that were ended. Sessions started before sessions were
    # recorded are ended too but cannot be counted.
    signed_out: int


@router.post("/me/revoke-other-sessions", response_model=RevokeOthersResponse, dependencies=[Depends(rate_limit())])
def revoke_other_sessions(
    request: Request,
    response: Response,
    current_user: UserOut = Depends(require_auth),
    current_id: str | None = Depends(current_session_id),
    claims: dict = Depends(current_session_claims),
    db: Session = Depends(get_db),
):
    """Sign out every device except this one (#1603). Like a password change, it bumps ``token_version`` so every
    token ends, including sessions that were never recorded, and hands the caller a fresh token so this device stays
    signed in. Revoking the listed sessions one by one would leave unrecorded ones valid."""
    # Locked and refreshed for the same reason as revoke_sessions: the bump is read-modify-write.
    user = db.query(User).filter(User.id == current_user.id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # require_auth read the version without the lock: a revocation committed since then must win, or this request
    # would hand a just-revoked (possibly stolen) token a fresh one.
    if claims.get("token_version", 0) != user.token_version:
        raise HTTPException(status_code=401, detail="Session revoked")
    others = sum(1 for s in session_repo.list_active(db, user.id) if s.jti != current_id)
    user.token_version = version = user.token_version + 1
    session_repo.forget_all(db, user.id)
    auth_audit.record(
        db, user, "auth.sessions_revoked_others", request=request, extra={"count": others}, commit=False
    )
    db.commit()
    db.refresh(user)
    # Issued for the version committed above, not the one just read back: a sign-out-all landing in between must
    # also end this token.
    token = start_session(db, request, user, token_version=version)
    if _belongs_to(request.cookies.get(SESSION_COOKIE_NAME), user.id):
        # A browser signed in through GitHub holds its token in a cookie, which the bump just ended.
        set_session_cookie(response, token)
    return RevokeOthersResponse(
        access_token=token,
        user=UserOut(
            id=user.id, email=user.email, name=user.name, is_workspace_admin=user.is_workspace_admin,
            github_login=user.github_login,
        ),
        signed_out=others,
    )


class SessionOut(BaseModel):
    # The session's jti: it identifies the session to its own user only, and cannot authenticate anything without
    # the signed token.
    id: str
    created_at: datetime
    last_seen_at: datetime
    user_agent: str | None
    ip: str | None
    # True for the session making this request.
    current: bool


@router.get("/me/sessions", response_model=list[SessionOut])
def list_sessions(
    current_user: UserOut = Depends(require_auth),
    current_id: str | None = Depends(current_session_id),
    db: Session = Depends(get_db),
):
    """The caller's active sessions that Clevis has a record of, most recently used first. Sessions started
    before sessions were recorded are not listed (they still work; "Sign out of all devices" ends them)."""
    return [
        SessionOut(
            id=s.jti,
            created_at=s.created_at,
            last_seen_at=s.last_seen_at,
            user_agent=s.user_agent,
            ip=s.ip,
            current=s.jti == current_id,
        )
        for s in session_repo.list_active(db, current_user.id)
    ]


class ActivityOut(BaseModel):
    id: int
    created_at: datetime | None
    # The audit action, e.g. "auth.login" or "auth.login_failed".
    event: str
    ip: str | None
    user_agent: str | None


@router.get("/me/activity", response_model=list[ActivityOut])
def my_activity(
    limit: int = Query(50, ge=1, le=200),
    before_id: int | None = Query(None, ge=1),
    current_user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """The caller's own sign-in security events (``auth.*``: sign-ins, failed attempts, password and email
    changes, revoked sessions), newest first, so a compromise can be noticed by its owner. Only the time, the
    event, the client IP and the user agent are returned. ``before_id`` pages back from the oldest id seen."""
    tenant = db.query(Tenant).filter(Tenant.kind == "personal", Tenant.personal_user_id == current_user.id).first()
    if tenant is None:
        return []
    set_session_user(db, current_user.id)
    set_session_tenant(db, tenant.id)
    out: list[ActivityOut] = []
    for row in audit_repo.list_for_tenant(db, tenant.id, action_prefix="auth.", before_id=before_id, limit=limit):
        try:
            payload = json.loads(row.payload) if row.payload else {}
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        ip, agent = payload.get("ip"), payload.get("user_agent")
        out.append(
            ActivityOut(
                id=row.id,
                created_at=row.created_at,
                event=row.action,
                ip=ip if isinstance(ip, str) else None,
                user_agent=agent if isinstance(agent, str) else None,
            )
        )
    return out


@router.delete("/me/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_session(
    session_id: str,
    request: Request,
    current_user: UserOut = Depends(require_auth),
    current_id: str | None = Depends(current_session_id),
    db: Session = Depends(get_db),
):
    """End one of the caller's other sessions. It stops working immediately; nothing else is signed out.
    Ending the current session is what /logout is for, and an id that is not the caller's is a plain 404."""
    if session_id == current_id:
        raise HTTPException(status_code=400, detail="This is your current session; use sign out instead")
    if not session_repo.revoke(db, current_user.id, session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    user = db.query(User).filter(User.id == current_user.id).first()
    if user is not None:
        auth_audit.record(db, user, "auth.session_revoked", request=request, extra={"session_id": session_id}, commit=False)
    db.commit()
