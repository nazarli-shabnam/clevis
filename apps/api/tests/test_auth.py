"""Tests for auth router and config router."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import bcrypt
import pytest
from pydantic import SecretStr
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Query

from src.core.auth import UserOut, require_auth, require_workspace_admin
from src.core.db import AuditLog, User, get_db
from src.core.rate_limit import _account_buckets as _account_rate_limit_buckets
from src.core.rate_limit import _buckets as _rate_limit_buckets
from src.repositories import org_membership_repo, invitation_repo, org_repo
from src.core.auth import SETUP_LOCK_KEY as _SETUP_LOCK_KEY
from src.routers.auth import _pending_invitations_for
from src.routers.auth import router as auth_router
from src.routers.config import router as config_router


# ── Auth router ───────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Reset the process-wide per-IP and per-email auth rate-limit buckets between tests."""
    _rate_limit_buckets.clear()
    _account_rate_limit_buckets.clear()
    yield
    _rate_limit_buckets.clear()
    _account_rate_limit_buckets.clear()


@pytest.fixture()
def auth_app(db):
    a = FastAPI()
    a.include_router(auth_router, prefix="/auth")
    a.dependency_overrides[get_db] = lambda: db
    return a


@pytest.fixture()
def auth_client(auth_app):
    return TestClient(auth_app)


def _setup_owner(client, email="owner@example.com", password="supersecret1234"):
    """POST /auth/setup and return the response body."""
    resp = client.post("/auth/setup", json={"email": email, "password": password})
    assert resp.status_code == 201
    return resp.json()


# setup-required

def test_setup_required_no_users(auth_client):
    resp = auth_client.get("/auth/setup-required")
    assert resp.status_code == 200
    assert resp.json()["setup_required"] is True


def test_setup_required_reports_github_app_slug_and_configuration(auth_client, monkeypatch):
    from src.core.config import settings
    from src.services import github_app

    monkeypatch.setattr(settings, "github_app_id", "123")
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr("pem"))
    monkeypatch.setattr(github_app, "get_app_slug_state", lambda: ("clevis-app", False, False))
    body = auth_client.get("/auth/setup-required").json()
    assert body["github_app_configured"] is True
    assert body["github_app_slug"] == "clevis-app"


def test_setup_required_github_app_unconfigured(auth_client, monkeypatch):
    from src.core.config import settings

    monkeypatch.setattr(settings, "github_app_id", None)
    monkeypatch.setattr(settings, "github_app_slug", None)
    body = auth_client.get("/auth/setup-required").json()
    assert body["github_app_configured"] is False
    assert body["github_app_slug"] is None


def test_setup_required_with_user(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.get("/auth/setup-required")
    assert resp.status_code == 200
    assert resp.json()["setup_required"] is False


def test_setup_required_reports_registration_and_github_capabilities(auth_client, db):
    from unittest.mock import patch

    body = auth_client.get("/auth/setup-required").json()
    assert body["registration_enabled"] is True  # no row = the code default

    db.execute(text("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_enabled', 'false', NOW())"))
    db.flush()
    with patch("src.routers.auth.github_oauth.is_configured", return_value=True):
        body = auth_client.get("/auth/setup-required").json()
    assert body["registration_enabled"] is False
    assert body["github_oauth_enabled"] is True

    with patch("src.routers.auth.github_oauth.is_configured", return_value=False):
        assert auth_client.get("/auth/setup-required").json()["github_oauth_enabled"] is False


def test_setup_required_still_answers_when_the_registration_flag_cannot_be_read(auth_client):
    from unittest.mock import patch

    from sqlalchemy.exc import SQLAlchemyError

    # Only a UI hint: a failed read must not take the login page down (register still fails closed).
    with patch("src.routers.auth.registration_enabled", side_effect=SQLAlchemyError("db blip")):
        resp = auth_client.get("/auth/setup-required")
    assert resp.status_code == 200
    assert resp.json()["registration_enabled"] is True


# setup

def test_setup_returns_token_and_owner(auth_client):
    body = _setup_owner(auth_client)
    assert "access_token" in body
    assert body["user"]["is_workspace_admin"] is True
    assert body["user"]["email"] == "owner@example.com"


def test_setup_creates_a_personal_tenant_and_self_membership(auth_client, db):
    from src.core.db import Membership, Tenant

    body = _setup_owner(auth_client)
    user_id = body["user"]["id"]

    tenant = db.query(Tenant).filter(Tenant.kind == "personal", Tenant.personal_user_id == user_id).first()
    assert tenant is not None
    membership = db.query(Membership).filter(Membership.tenant_id == tenant.id, Membership.user_id == user_id).first()
    assert membership is not None
    assert membership.role == "admin"


def test_setup_stores_email_lowercased(auth_client):
    resp = auth_client.post(
        "/auth/setup", json={"email": "Owner@Example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 201
    assert resp.json()["user"]["email"] == "owner@example.com"


def test_setup_rejects_short_password(auth_client):
    resp = auth_client.post("/auth/setup", json={"email": "a@b.com", "password": "tooshort"})
    assert resp.status_code == 422


def test_setup_rejects_password_over_72_bytes(auth_client):
    # bcrypt silently truncates past 72 bytes, so an oversized password must be a clean 422.
    resp = auth_client.post("/auth/setup", json={"email": "a@b.com", "password": "x" * 73})
    assert resp.status_code == 422


def test_setup_rejects_duplicate(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/setup", json={"email": "other@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 409


def test_setup_applies_a_per_ip_rate_limit(auth_client):
    # /auth/setup is rate-limited like its sibling auth endpoints.
    _setup_owner(auth_client)  # call 1 (201)
    for _ in range(9):  # calls 2-10 (409, setup already complete) -- still count toward the limit
        auth_client.post(
            "/auth/setup", json={"email": "other@example.com", "password": "supersecret1234"}
        )
    resp = auth_client.post(  # call 11 -- exceeds the default max_requests=10
        "/auth/setup", json={"email": "another@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 429


def test_setup_advisory_lock_serializes_concurrent_holders(_engine):
    # Concurrent setups with different emails both pass count()==0 and no unique constraint
    # catches it, so only the advisory lock can: a second connection must block until released.
    with _engine.connect() as conn1, _engine.connect() as conn2:
        conn1.begin()
        conn2.begin()
        try:
            got1 = conn1.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _SETUP_LOCK_KEY}
            ).scalar()
            got2 = conn2.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _SETUP_LOCK_KEY}
            ).scalar()
            assert got1 is True
            assert got2 is False

            conn1.commit()  # releases conn1's advisory lock

            got2_retry = conn2.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _SETUP_LOCK_KEY}
            ).scalar()
            assert got2_retry is True
        finally:
            conn2.rollback()


def test_setup_concurrent_duplicate_email_returns_409_not_500(auth_client, db):
    # Backstop behind the advisory lock for same-email racers: fake count() to a miss so the
    # insert hits the users.email unique constraint and returns 409, not 500.
    _setup_owner(auth_client, email="owner@example.com")
    from src.core.db import User

    def racy_count(self):
        return 0

    with patch.object(Query, "count", racy_count):
        resp = auth_client.post(
            "/auth/setup", json={"email": "owner@example.com", "password": "supersecret1234"}
        )
    assert resp.status_code == 409
    assert db.query(User).filter(User.email == "owner@example.com").count() == 1


# register

def test_register_creates_non_owner(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 201
    body = resp.json()
    assert "access_token" in body
    assert body["user"]["is_workspace_admin"] is False
    assert body["user"]["email"] == "member@example.com"


def test_register_creates_a_personal_tenant_and_self_membership(auth_client, db):
    from src.core.db import Membership, Tenant

    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 201
    user_id = resp.json()["user"]["id"]

    tenant = db.query(Tenant).filter(Tenant.kind == "personal", Tenant.personal_user_id == user_id).first()
    assert tenant is not None
    membership = db.query(Membership).filter(Membership.tenant_id == tenant.id, Membership.user_id == user_id).first()
    assert membership is not None
    assert membership.role == "admin"


def test_register_before_setup_rejected(auth_client):
    """/auth/setup must run first to create the workspace admin — registering before that
    would leave the instance with no admin, since /setup 409s once any user exists."""
    resp = auth_client.post(
        "/auth/register", json={"email": "first@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 409


def test_register_rejects_short_password(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post("/auth/register", json={"email": "a@b.com", "password": "tooshort"})
    assert resp.status_code == 422


def test_register_rejects_password_over_72_bytes(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post("/auth/register", json={"email": "a@b.com", "password": "x" * 73})
    assert resp.status_code == 422


def test_register_rejects_duplicate_email(auth_client):
    _setup_owner(auth_client, email="dupe@example.com")
    resp = auth_client.post(
        "/auth/register", json={"email": "dupe@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 409


def test_register_concurrent_same_email_returns_409_not_500(auth_client, db):
    # Simulates a same-email register race: the winner's row is committed and the existence
    # check faked to a miss, so the insert hits the unique constraint and must 409, not 500.
    _setup_owner(auth_client, email="owner@example.com")
    from src.core.db import User

    db.add(User(email="race@example.com", name=None, password_hash="x", is_workspace_admin=False))
    db.commit()

    def racy_first(self):
        return None

    with patch.object(Query, "first", racy_first):
        resp = auth_client.post(
            "/auth/register", json={"email": "race@example.com", "password": "supersecret1234"}
        )
    assert resp.status_code == 409
    assert db.query(User).filter(User.email == "race@example.com").count() == 1


def test_register_rejects_duplicate_email_different_case(auth_client):
    # Emails are case-insensitive: differently-cased duplicates must not both register.
    _setup_owner(auth_client, email="dupe@example.com")
    resp = auth_client.post(
        "/auth/register", json={"email": "Dupe@Example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 409


def test_register_stores_email_lowercased(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/register", json={"email": "MixedCase@Example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 201
    assert resp.json()["user"]["email"] == "mixedcase@example.com"


def test_register_disabled_returns_403(auth_client, db):
    _setup_owner(auth_client)
    db.execute(text("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_enabled', 'false', NOW())"))
    resp = auth_client.post("/auth/register", json={"email": "blocked@example.com", "password": "supersecret1234"})
    assert resp.status_code == 403


def test_an_invitation_token_opens_a_closed_registration_for_its_own_address_only(auth_client, db):
    owner = _setup_owner(auth_client)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation = invitation_repo.create(
        db, org_id=org.id, email="newcomer@example.com", invited_by_user_id=owner["user"]["id"]
    )
    token = invitation.token
    db.execute(text("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_enabled', 'false', NOW())"))

    def attempt(email, invite_token):
        return auth_client.post(
            "/auth/register",
            json={"email": email, "password": "supersecret1234", "invite_token": invite_token},
        )

    assert attempt("newcomer@example.com", None).status_code == 403  # no token: still closed
    assert attempt("newcomer@example.com", "not-the-token").status_code == 403
    assert attempt("newcomer@example.com", "\u00e9").status_code == 403  # non-ASCII: refused, not a 500
    assert attempt("someone-else@example.com", token).status_code == 403  # a token opens only its own address
    resp = attempt("Newcomer@Example.com", token)
    assert resp.status_code == 201 and resp.json()["user"]["email"] == "newcomer@example.com"


def test_a_revoked_invitation_token_no_longer_opens_registration(auth_client, db):
    owner = _setup_owner(auth_client)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation = invitation_repo.create(
        db, org_id=org.id, email="newcomer@example.com", invited_by_user_id=owner["user"]["id"]
    )
    invitation.status = "revoked"
    db.commit()
    db.execute(text("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_enabled', 'false', NOW())"))

    resp = auth_client.post(
        "/auth/register",
        json={"email": "newcomer@example.com", "password": "supersecret1234", "invite_token": invitation.token},
    )
    assert resp.status_code == 403


def test_register_ignores_a_stale_cached_enabled_value(auth_client, db):
    # Another replica switched registration off; this process still holds "true" in its 60s cache.
    import time

    from src.core import app_config

    _setup_owner(auth_client)
    app_config._cache["registration_enabled"] = ("true", time.monotonic())
    try:
        db.execute(text("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_enabled', 'false', NOW())"))
        resp = auth_client.post("/auth/register", json={"email": "late@example.com", "password": "supersecret1234"})
    finally:
        app_config._cache.pop("registration_enabled", None)
    assert resp.status_code == 403


# email verification

def test_setup_creates_a_verified_admin(auth_client, db):
    _setup_owner(auth_client, email="owner@example.com")
    user = db.query(User).filter(User.email == "owner@example.com").first()
    assert user.email_verified is True
    assert user.email_verify_token is None


def test_register_creates_an_unverified_user_with_a_pending_token(auth_client, db):
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 201
    user = db.query(User).filter(User.email == "member@example.com").first()
    assert user.email_verified is False
    assert user.email_verify_token is not None
    assert user.email_verify_token_expires_at is not None


def test_register_still_succeeds_when_smtp_is_not_configured(auth_client):
    # Default test settings have no SMTP configured -- registration must succeed
    # regardless (account creation must never depend on email sending working).
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 201


def test_register_logs_a_warning_but_does_not_fail_when_email_sending_raises(auth_client):
    _setup_owner(auth_client)
    with patch("src.routers.auth.send_verification_email", side_effect=RuntimeError("smtp exploded")):
        resp = auth_client.post(
            "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
        )
    assert resp.status_code == 201


def test_register_still_succeeds_when_cors_origins_is_misconfigured_empty(auth_client):
    # A misconfigured CORS_ORIGINS=[] may break the verification email, never registration.
    from src.core.config import settings

    _setup_owner(auth_client)
    with patch.object(settings, "cors_origins", []):
        resp = auth_client.post(
            "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
        )
    assert resp.status_code == 201


_NEW_PW = "brand-new-password-1"


def test_verify_email_replaces_the_password_and_ends_earlier_sessions(auth_client, db):
    # #1322: an attacker pre-registers the victim's address with their own password and keeps the session.
    _setup_owner(auth_client)
    reg = auth_client.post("/auth/register", json={"email": "member@example.com", "password": "attackers-password-1"})
    attacker_token = reg.json()["access_token"]
    user = db.query(User).filter(User.email == "member@example.com").first()
    token = user.email_verify_token

    assert auth_client.post("/auth/verify-email", json={"token": token, "password": _NEW_PW}).status_code == 200

    assert auth_client.get("/auth/me", headers={"Authorization": f"Bearer {attacker_token}"}).status_code == 401
    old = auth_client.post("/auth/login", json={"email": "member@example.com", "password": "attackers-password-1"})
    assert old.status_code == 401
    assert auth_client.post("/auth/login", json={"email": "member@example.com", "password": _NEW_PW}).status_code == 200


def test_verify_email_rejects_a_short_password_and_keeps_the_token(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    user = db.query(User).filter(User.email == "member@example.com").first()
    token = user.email_verify_token

    assert auth_client.post("/auth/verify-email", json={"token": token, "password": "short"}).status_code == 422

    db.refresh(user)
    assert user.email_verified is False and user.email_verify_token == token


def test_verify_email_marks_the_account_verified_and_clears_the_token(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    user = db.query(User).filter(User.email == "member@example.com").first()
    token = user.email_verify_token

    resp = auth_client.post("/auth/verify-email", json={"token": token, "password": _NEW_PW})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    db.refresh(user)
    assert user.email_verified is True
    assert user.email_verify_token is None
    assert user.email_verify_token_expires_at is None


def test_verify_email_is_audited(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    token = db.query(User).filter(User.email == "member@example.com").first().email_verify_token

    assert auth_client.post("/auth/verify-email", json={"token": token, "password": _NEW_PW}).status_code == 200

    rows = db.query(AuditLog).filter(AuditLog.action == "auth.email_verified").all()
    assert [r.actor for r in rows] == ["member@example.com"]
    # A rejected link leaves no row.
    auth_client.post("/auth/verify-email", json={"token": "not-a-real-token", "password": _NEW_PW})
    assert db.query(AuditLog).filter(AuditLog.action == "auth.email_verified").count() == 1


def test_verify_email_rejects_an_unknown_token(auth_client):
    resp = auth_client.post("/auth/verify-email", json={"token": "not-a-real-token", "password": _NEW_PW})
    assert resp.status_code == 400


def test_verify_email_rejects_an_expired_token(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    user = db.query(User).filter(User.email == "member@example.com").first()
    user.email_verify_token_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()

    resp = auth_client.post("/auth/verify-email", json={"token": user.email_verify_token, "password": _NEW_PW})
    assert resp.status_code == 400
    db.refresh(user)
    assert user.email_verified is False


def test_resend_verification_regenerates_the_token(auth_client, db):
    _setup_owner(auth_client)
    register_resp = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    token = register_resp.json()["access_token"]
    user = db.query(User).filter(User.email == "member@example.com").first()
    original_token = user.email_verify_token

    with patch("src.routers.auth.smtp_configured", return_value=True):
        resp = auth_client.post("/auth/resend-verification", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "already_verified": False}

    db.refresh(user)
    assert user.email_verify_token is not None
    assert user.email_verify_token != original_token


def test_resend_verification_is_a_409_when_the_server_has_no_smtp(auth_client, db):
    _setup_owner(auth_client)
    token = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    ).json()["access_token"]
    user = db.query(User).filter(User.email == "member@example.com").first()
    original_token = user.email_verify_token

    with patch("src.routers.auth.smtp_configured", return_value=False):
        resp = auth_client.post("/auth/resend-verification", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 409 and "isn't configured" in resp.json()["detail"]
    db.refresh(user)
    assert user.email_verify_token == original_token  # nothing was regenerated for a mail that cannot go out


def test_resend_verification_is_a_noop_for_an_already_verified_account(auth_client):
    token = _setup_owner(auth_client, email="owner@example.com")["access_token"]

    resp = auth_client.post("/auth/resend-verification", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "already_verified": True}


def test_resend_verification_requires_auth(auth_client):
    resp = auth_client.post("/auth/resend-verification")
    assert resp.status_code == 401


def test_workspace_admin_can_mark_an_email_verified_and_it_is_audited(auth_client, db):
    from src.core.db import AuditLog

    owner_token = _setup_owner(auth_client)["access_token"]
    auth_client.post("/auth/register", json={"email": "Member@example.com", "password": "supersecret1234"})
    user = db.query(User).filter(User.email == "member@example.com").first()
    assert user.email_verified is False and user.email_verify_token is not None

    resp = auth_client.post(
        "/auth/admin/verify-email", json={"email": "MEMBER@example.com"}, headers={"Authorization": f"Bearer {owner_token}"}
    )
    assert resp.status_code == 200 and resp.json() == {"ok": True, "already_verified": False}

    db.refresh(user)
    assert user.email_verified is True and user.email_verify_token is None
    row = db.query(AuditLog).filter(AuditLog.action == "user.email_verified_by_admin").one()
    assert row.actor == "owner@example.com" and row.target == "member@example.com"

    again = auth_client.post(
        "/auth/admin/verify-email", json={"email": "member@example.com"}, headers={"Authorization": f"Bearer {owner_token}"}
    )
    assert again.json() == {"ok": True, "already_verified": True}


def test_admin_verify_email_is_refused_when_smtp_is_configured(auth_client, db, monkeypatch):
    from src.core.config import settings

    owner_token = _setup_owner(auth_client)["access_token"]
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")

    resp = auth_client.post(
        "/auth/admin/verify-email", json={"email": "member@example.com"}, headers={"Authorization": f"Bearer {owner_token}"}
    )
    assert resp.status_code == 409
    assert db.query(User).filter(User.email == "member@example.com").one().email_verified is False


def test_admin_verify_email_is_workspace_admin_only_and_404s_for_an_unknown_account(auth_client):
    owner_token = _setup_owner(auth_client)["access_token"]
    member_token = auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    ).json()["access_token"]

    as_member = auth_client.post(
        "/auth/admin/verify-email", json={"email": "member@example.com"}, headers={"Authorization": f"Bearer {member_token}"}
    )
    assert as_member.status_code == 403
    unauthenticated = auth_client.post("/auth/admin/verify-email", json={"email": "member@example.com"})
    assert unauthenticated.status_code == 401
    unknown = auth_client.post(
        "/auth/admin/verify-email", json={"email": "nobody@example.com"}, headers={"Authorization": f"Bearer {owner_token}"}
    )
    assert unknown.status_code == 404


# password reset and change

def _reset_token_from(mock_send) -> str:
    return mock_send.call_args.args[1].split("token=", 1)[1]


def test_forgot_password_answers_the_same_for_known_unknown_and_passwordless_accounts(auth_client, db):
    _setup_owner(auth_client)
    db.add(User(email="gh-only@example.com", name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    with patch("src.routers.auth.send_password_reset_email") as send:
        known = auth_client.post("/auth/forgot-password", json={"email": "Owner@example.com"})
        unknown = auth_client.post("/auth/forgot-password", json={"email": "nobody@example.com"})
        passwordless = auth_client.post("/auth/forgot-password", json={"email": "gh-only@example.com"})
    assert known.status_code == unknown.status_code == passwordless.status_code == 200
    assert known.json() == unknown.json() == passwordless.json()
    send.assert_called_once()  # only the account that has a password gets a link
    assert send.call_args.args[0] == "owner@example.com" and "/reset-password?token=" in send.call_args.args[1]


def test_forgot_password_still_answers_200_for_a_real_account_when_cors_origins_is_empty(auth_client):
    from src.core.config import settings

    _setup_owner(auth_client)
    with patch.object(settings, "cors_origins", []), patch("src.routers.auth.send_password_reset_email") as send:
        resp = auth_client.post("/auth/forgot-password", json={"email": "owner@example.com"})
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    send.assert_not_called()  # no UI origin to build a link from; logged, not a 500


def test_reset_password_sets_the_password_once_signs_everyone_out_and_verifies_the_email(auth_client, db):
    from src.core.db import AuditLog

    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    with patch("src.routers.auth.send_password_reset_email") as send:
        auth_client.post("/auth/forgot-password", json={"email": "member@example.com"})
    token = _reset_token_from(send)
    assert db.query(User).filter(User.email == "member@example.com").one().email_verified is False

    resp = auth_client.post("/auth/reset-password", json={"token": token, "password": "a-brand-new-password"})
    assert resp.status_code == 200
    db.expire_all()
    member = db.query(User).filter(User.email == "member@example.com").one()
    assert member.email_verified is True and member.token_version == 1
    assert db.query(AuditLog).filter(AuditLog.action == "auth.password_reset").one().actor == "member@example.com"

    assert auth_client.post("/auth/login", json={"email": "member@example.com", "password": "a-brand-new-password"}).status_code == 200
    assert auth_client.post("/auth/login", json={"email": "member@example.com", "password": "supersecret1234"}).status_code == 401
    # Single use: the password hash it was issued against has changed.
    again = auth_client.post("/auth/reset-password", json={"token": token, "password": "another-new-password"})
    assert again.status_code == 400


def _link_squatter_github(db, email):
    user = db.query(User).filter(User.email == email).one()
    user.github_user_id, user.github_login, user.avatar_url = 987654, "squatter", "https://example.test/a.png"
    db.commit()
    return user


def _assert_github_link_gone(db, email):
    db.expire_all()
    user = db.query(User).filter(User.email == email).one()
    assert user.email_verified is True
    assert (user.github_user_id, user.github_login, user.avatar_url) == (None, None, None)


def test_reset_password_drops_a_github_identity_linked_while_the_email_was_unverified(auth_client, db):
    # #1383: a squatter links their GitHub account to a row for an address they do not own.
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    _link_squatter_github(db, "member@example.com")
    with patch("src.routers.auth.send_password_reset_email") as send:
        auth_client.post("/auth/forgot-password", json={"email": "member@example.com"})
    resp = auth_client.post("/auth/reset-password", json={"token": _reset_token_from(send), "password": "a-brand-new-password"})
    assert resp.status_code == 200
    _assert_github_link_gone(db, "member@example.com")


def test_verify_email_drops_a_github_identity_linked_while_the_email_was_unverified(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "attackers-password-1"})
    user = _link_squatter_github(db, "member@example.com")
    resp = auth_client.post("/auth/verify-email", json={"token": user.email_verify_token, "password": _NEW_PW})
    assert resp.status_code == 200
    _assert_github_link_gone(db, "member@example.com")


def test_reset_password_keeps_the_github_link_of_an_already_verified_account(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post("/auth/register", json={"email": "member@example.com", "password": "supersecret1234"})
    user = _link_squatter_github(db, "member@example.com")
    user.email_verified = True
    db.commit()
    with patch("src.routers.auth.send_password_reset_email") as send:
        auth_client.post("/auth/forgot-password", json={"email": "member@example.com"})
    auth_client.post("/auth/reset-password", json={"token": _reset_token_from(send), "password": "a-brand-new-password"})
    db.expire_all()
    assert db.query(User).filter(User.email == "member@example.com").one().github_user_id == 987654


def test_reset_password_rejects_bad_expired_and_session_tokens_and_keeps_a_valid_token_after_a_weak_password(auth_client, db):
    owner = _setup_owner(auth_client)
    with patch("src.routers.auth.send_password_reset_email") as send:
        auth_client.post("/auth/forgot-password", json={"email": "owner@example.com"})
    token = _reset_token_from(send)

    assert auth_client.post("/auth/reset-password", json={"token": "garbage", "password": "a-brand-new-password"}).status_code == 400
    # A session token is signed with a different key and can't reset a password...
    assert auth_client.post("/auth/reset-password", json={"token": owner["access_token"], "password": "a-brand-new-password"}).status_code == 400
    # ...and a reset token can't authenticate a request.
    assert auth_client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    short = auth_client.post("/auth/reset-password", json={"token": token, "password": "short"})
    assert short.status_code == 422
    assert auth_client.post("/auth/reset-password", json={"token": token, "password": "a-brand-new-password"}).status_code == 200

    from datetime import timedelta as _td
    from src.services import password_reset

    user = db.query(User).filter(User.email == "owner@example.com").one()
    with patch.object(password_reset, "TOKEN_TTL", _td(seconds=-5)):
        expired = password_reset.make_token(user.id, user.password_hash, user.email)
    assert auth_client.post("/auth/reset-password", json={"token": expired, "password": "yet-another-password"}).status_code == 400


def test_change_password_needs_the_current_password_and_keeps_only_the_callers_session(auth_client, db):
    first = _setup_owner(auth_client)["access_token"]
    other = auth_client.post("/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {first}"}

    wrong = auth_client.post("/auth/me/password", headers=headers, json={"current_password": "not-it-at-all-1", "new_password": "a-brand-new-password"})
    assert wrong.status_code == 400
    weak = auth_client.post("/auth/me/password", headers=headers, json={"current_password": "supersecret1234", "new_password": "short"})
    assert weak.status_code == 422

    ok = auth_client.post("/auth/me/password", headers=headers, json={"current_password": "supersecret1234", "new_password": "a-brand-new-password"})
    assert ok.status_code == 200
    fresh = {"Authorization": f"Bearer {ok.json()['access_token']}"}
    assert auth_client.get("/auth/me", headers=fresh).status_code == 200
    assert auth_client.get("/auth/me", headers={"Authorization": f"Bearer {other}"}).status_code == 401
    assert auth_client.get("/auth/me", headers=headers).status_code == 401  # the old token of this very session
    assert auth_client.post("/auth/login", json={"email": "owner@example.com", "password": "a-brand-new-password"}).status_code == 200
    assert len(_auth_rows(db, "auth.password_changed")) == 1


def _commit_concurrently(db, sql, **params):
    """Stand in for another request committing between require_auth's read and the handler's locked read: a Core
    UPDATE changes the row but leaves the already-loaded User object in the session as it was (#1257)."""
    db.execute(text(sql), params)


def test_change_password_checks_the_committed_password_not_a_stale_loaded_user(auth_client, db):
    token = _setup_owner(auth_client)["access_token"]
    user = db.query(User).filter(User.email == "owner@example.com").one()
    old_version = user.token_version
    # The victim resets the password after the stolen session passed require_auth.
    from src.routers.auth import _hash_password

    reset_hash = _hash_password("the-victims-new-password")
    _commit_concurrently(
        db, "UPDATE users SET password_hash = :h, token_version = :v WHERE id = :i",
        h=reset_hash, v=old_version + 1, i=user.id,
    )
    resp = auth_client.post(
        "/auth/me/password",
        headers={"Authorization": f"Bearer {token}"},
        json={"current_password": "supersecret1234", "new_password": "a-brand-new-password"},
    )
    assert resp.status_code == 400 and "incorrect" in resp.json()["detail"]
    assert db.execute(text("SELECT password_hash FROM users WHERE id = :i"), {"i": user.id}).scalar() == reset_hash


def test_revoke_sessions_builds_on_the_committed_token_version(auth_client, db):
    token = _setup_owner(auth_client)["access_token"]
    user = db.query(User).filter(User.email == "owner@example.com").one()
    version = user.token_version
    # Another request (a password change, say) bumped the version after this one was authenticated.
    _commit_concurrently(db, f"UPDATE users SET token_version = {version + 1} WHERE id = {user.id}")
    assert auth_client.post("/auth/me/revoke-sessions", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    # Written as N+1 from the stale copy it would equal the concurrent bump, and tokens issued after it would live.
    assert db.execute(text("SELECT token_version FROM users WHERE id = :i"), {"i": user.id}).scalar() == version + 2


def test_change_password_is_refused_for_an_account_without_a_password(auth_client, db):
    from src.core.auth import create_access_token

    user = User(email="gh-only@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    token = create_access_token(user.id, user.email, False)
    resp = auth_client.post(
        "/auth/me/password",
        headers={"Authorization": f"Bearer {token}"},
        json={"current_password": "whatever-it-is-1", "new_password": "a-brand-new-password"},
    )
    assert resp.status_code == 400 and "GitHub" in resp.json()["detail"]


# login

def test_login_valid(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


def test_login_valid_with_different_case_email(auth_client):
    # login must match the stored (lowercased) email regardless of submitted case.
    _setup_owner(auth_client, email="owner@example.com")
    resp = auth_client.post(
        "/auth/login", json={"email": "Owner@Example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


def test_login_wrong_password(auth_client):
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "wrongpassword12"}
    )
    assert resp.status_code == 401


def test_login_rejects_password_over_72_bytes(auth_client):
    # Stored passwords are <=72 bytes, so an oversized guess must 401 rather than match a
    # shared 72-byte prefix via bcrypt truncation.
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "x" * 200}
    )
    assert resp.status_code == 401


def test_login_unknown_email(auth_client):
    resp = auth_client.post(
        "/auth/login", json={"email": "nobody@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 401


def test_login_unknown_email_still_pays_the_bcrypt_cost(auth_client):
    # Unknown emails still run one bcrypt check so timing doesn't reveal registration.
    with patch("src.routers.auth.bcrypt.checkpw", wraps=bcrypt.checkpw) as mock_checkpw:
        resp = auth_client.post(
            "/auth/login", json={"email": "nobody@example.com", "password": "supersecret1234"}
        )
    assert resp.status_code == 401
    mock_checkpw.assert_called_once()


def test_login_applies_a_per_account_rate_limit(auth_client):
    with patch("src.routers.auth.check_account_rate_limit") as mock_limit:
        auth_client.post(
            "/auth/login", json={"email": "Someone@Example.com", "password": "supersecret1234"}
        )
    # Lowercased so "Someone@Example.com" and "someone@example.com" share a bucket.
    mock_limit.assert_called_once_with("login:someone@example.com")


def test_login_github_only_user_returns_401(auth_client, db):
    from src.core.db import User

    db.add(User(email="github-only@example.com", password_hash=None, is_workspace_admin=False))
    db.commit()
    resp = auth_client.post(
        "/auth/login", json={"email": "github-only@example.com", "password": "anypassword12"}
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid credentials"


# pending invitations surfaced at register/login

def test_register_never_surfaces_pending_invitation(auth_client, db):
    """A just-registered email isn't proof of inbox control, so the register response must
    never expose a matching pending invitation to someone who merely knows the email."""
    owner = _setup_owner(auth_client, email="owner@example.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation_repo.create(db, org_id=org.id, email="newmember@example.com", invited_by_user_id=owner["user"]["id"])

    # Sanity check: the invitation genuinely exists and matches — this isn't a case
    # of "there was nothing to leak".
    assert len(invitation_repo.list_pending_for_email(db, "newmember@example.com")) == 1

    resp = auth_client.post(
        "/auth/register", json={"email": "newmember@example.com", "password": "supersecret1234"}
    )

    assert resp.status_code == 201
    assert resp.json()["pending_invitations"] == []


def test_login_surfaces_pending_invitation_for_verified_account(auth_client, db):
    owner = _setup_owner(auth_client, email="owner@example.com")
    auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    db.query(User).filter(User.email == "member@example.com").update({"email_verified": True})
    db.flush()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation_repo.create(db, org_id=org.id, email="member@example.com", invited_by_user_id=owner["user"]["id"])

    resp = auth_client.post(
        "/auth/login", json={"email": "member@example.com", "password": "supersecret1234"}
    )

    assert resp.status_code == 200
    pending = resp.json()["pending_invitations"]
    assert len(pending) == 1
    assert pending[0]["org_login"] == "acme"


def test_login_never_surfaces_pending_invitation_for_unverified_account(auth_client, db):
    """Anyone can self-register with a victim's email; login must not then list that
    address's pending invites (the same rule register() applies)."""
    owner = _setup_owner(auth_client, email="owner@example.com")
    auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation_repo.create(db, org_id=org.id, email="member@example.com", invited_by_user_id=owner["user"]["id"])
    assert len(invitation_repo.list_pending_for_email(db, "member@example.com")) == 1

    resp = auth_client.post(
        "/auth/login", json={"email": "member@example.com", "password": "supersecret1234"}
    )

    assert resp.status_code == 200
    assert resp.json()["pending_invitations"] == []


def test_pending_invitations_for_batches_org_lookup_across_multiple_orgs():
    """_pending_invitations_for's batched org lookup still maps each invitation to its own org.

    Uses a mocked Session: invitations' RLS matches a single app.tenant_id, so a live query
    under CI's clevis_api role can't see two orgs' rows at once."""
    acme = SimpleNamespace(id=1, github_login="acme")
    globex = SimpleNamespace(id=2, github_login="globex")
    now = datetime.now(timezone.utc)
    inv_acme = SimpleNamespace(org_id=1, expires_at=now)
    inv_globex = SimpleNamespace(org_id=2, expires_at=now)

    fake_db = MagicMock()
    fake_db.query.return_value.filter.return_value.all.return_value = [acme, globex]

    with patch("src.routers.auth.invitation_repo.list_pending_for_email", return_value=[inv_acme, inv_globex]):
        summaries = _pending_invitations_for(fake_db, "member@example.com")

    assert {s.org_login for s in summaries} == {"acme", "globex"}
    fake_db.query.assert_called_once()


def test_login_omits_expired_invitation(auth_client, db):
    owner = _setup_owner(auth_client, email="owner@example.com")
    auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation = invitation_repo.create(
        db, org_id=org.id, email="member@example.com", invited_by_user_id=owner["user"]["id"]
    )
    invitation.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db.commit()

    resp = auth_client.post(
        "/auth/login", json={"email": "member@example.com", "password": "supersecret1234"}
    )

    assert resp.status_code == 200
    assert resp.json()["pending_invitations"] == []


def test_login_omits_accepted_invitation(auth_client, db):
    owner = _setup_owner(auth_client, email="owner@example.com")
    auth_client.post(
        "/auth/register", json={"email": "member@example.com", "password": "supersecret1234"}
    )
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    invitation = invitation_repo.create(
        db, org_id=org.id, email="member@example.com", invited_by_user_id=owner["user"]["id"]
    )
    invitation.status = "accepted"
    db.commit()

    resp = auth_client.post(
        "/auth/login", json={"email": "member@example.com", "password": "supersecret1234"}
    )

    assert resp.status_code == 200
    assert resp.json()["pending_invitations"] == []


def test_login_with_no_pending_invitations_returns_empty_list(auth_client):
    _setup_owner(auth_client, email="owner@example.com")
    resp = auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"}
    )
    assert resp.status_code == 200
    assert resp.json()["pending_invitations"] == []


# me

def test_me_unauthenticated(auth_client):
    resp = auth_client.get("/auth/me")
    assert resp.status_code == 401


def test_me_returns_profile(auth_client):
    token = _setup_owner(auth_client)["access_token"]
    resp = auth_client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["email"] == "owner@example.com"
    assert data["is_workspace_admin"] is True


def test_patch_me_unauthenticated(auth_client):
    resp = auth_client.patch("/auth/me", json={"name": "Alice"})
    assert resp.status_code == 401


def test_patch_me_updates_name(auth_client):
    token = _setup_owner(auth_client)["access_token"]
    resp = auth_client.patch(
        "/auth/me",
        json={"name": "Alice"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "Alice"


def test_patch_me_rejects_overlong_name(auth_client):
    token = _setup_owner(auth_client)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert auth_client.patch("/auth/me", json={"name": "A" * 101}, headers=headers).status_code == 422
    assert auth_client.patch("/auth/me", json={"name": "A" * 100}, headers=headers).status_code == 200


def test_patch_me_strips_and_can_clear_the_name_but_an_omitted_name_is_left_alone(auth_client):
    token = _setup_owner(auth_client)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    def patch(body):
        return auth_client.patch("/auth/me", json=body, headers=headers).json()["name"]

    assert patch({"name": "  Alice  "}) == "Alice"
    assert patch({}) == "Alice"
    assert patch({"name": "   "}) is None
    assert patch({"name": "Bob"}) == "Bob"
    assert patch({"name": None}) is None


def test_setup_and_register_reject_overlong_name(auth_client):
    long_name = "A" * 101
    resp = auth_client.post(
        "/auth/setup", json={"email": "o@example.com", "password": "supersecret1234", "name": long_name}
    )
    assert resp.status_code == 422
    _setup_owner(auth_client)
    resp = auth_client.post(
        "/auth/register", json={"email": "u@example.com", "password": "supersecret1234", "name": long_name}
    )
    assert resp.status_code == 422


def test_session_token_bounds_the_name_claim_whatever_its_source():
    """A GitHub profile name (or one stored before the request limit) must not bloat the session JWT."""
    import jwt

    from src.core.auth import _ALGORITHM, create_access_token
    from src.core.config import settings

    token = create_access_token(1, "a@example.com", False, "N" * 5000, 0)
    claims = jwt.decode(token, settings.auth_secret.get_secret_value(), algorithms=[_ALGORITHM])
    assert claims["name"] == "N" * 100 and len(token) < 1000
    assert jwt.decode(create_access_token(1, "a@example.com", False, None, 0), settings.auth_secret.get_secret_value(), algorithms=[_ALGORITHM])["name"] is None


# revoke-sessions

def test_revoke_sessions_unauthenticated(auth_client):
    resp = auth_client.post("/auth/me/revoke-sessions")
    assert resp.status_code == 401


def test_revoke_sessions_invalidates_existing_token(auth_client):
    token = _setup_owner(auth_client)["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    resp = auth_client.post("/auth/me/revoke-sessions", headers=headers)
    assert resp.status_code == 200

    resp = auth_client.get("/auth/me", headers=headers)
    assert resp.status_code == 401


def _auth_rows(db, action):
    from src.core.db import AuditLog

    return db.query(AuditLog).filter(AuditLog.action == action).order_by(AuditLog.id).all()


def test_successful_login_is_audited_with_the_client_but_no_credentials(auth_client, db):
    _setup_owner(auth_client)
    auth_client.post(
        "/auth/login",
        json={"email": "owner@example.com", "password": "supersecret1234"},
        headers={"User-Agent": "pytest-agent"},
    )
    row = _auth_rows(db, "auth.login")[-1]
    payload = json.loads(row.payload)
    assert row.actor == "owner@example.com" and row.target == "owner@example.com" and row.tenant_id is not None
    assert payload["method"] == "password" and payload["user_agent"] == "pytest-agent"
    assert "supersecret1234" not in row.payload


def test_failed_logins_are_audited_per_account_without_flooding_or_recording_unknown_emails(auth_client, db):
    _setup_owner(auth_client)
    for _ in range(5):
        assert auth_client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-1"}).status_code == 401
    for i in range(3):
        auth_client.post("/auth/login", json={"email": f"nobody{i}@example.com", "password": "wrong-password-1"})

    rows = _auth_rows(db, "auth.login_failed")
    assert [r.actor for r in rows] == ["owner@example.com"]  # one row for five failures; unknown emails not recorded
    assert "wrong-password-1" not in rows[0].payload

    # Once the window passes, the next failure is recorded again. Audit rows cannot be backdated, so end the window.
    with patch("src.services.auth_audit.FAILED_LOGIN_WINDOW", timedelta(0)):
        auth_client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-1"})
    assert len(_auth_rows(db, "auth.login_failed")) == 2


def test_sign_out_everywhere_and_single_session_revoke_are_audited(auth_client, db):
    token = _setup_owner(auth_client)["access_token"]
    auth_client.post("/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"})  # a second session
    headers = {"Authorization": f"Bearer {token}"}
    sessions = auth_client.get("/auth/me/sessions", headers=headers).json()
    other_id = next(s["id"] for s in sessions if not s["current"])

    assert auth_client.delete(f"/auth/me/sessions/{other_id}", headers=headers).status_code == 204
    revoked = _auth_rows(db, "auth.session_revoked")
    assert [json.loads(r.payload)["session_id"] for r in revoked] == [other_id]

    assert auth_client.post("/auth/me/revoke-sessions", headers=headers).status_code == 200
    assert len(_auth_rows(db, "auth.sessions_revoked_all")) == 1


def test_a_failed_audit_write_does_not_block_signing_in(auth_client, db):
    _setup_owner(auth_client)
    with patch("src.services.auth_audit.audit_repo.write", side_effect=RuntimeError("audit down")):
        resp = auth_client.post("/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"})
    assert resp.status_code == 200 and resp.json()["access_token"]


def test_revoke_sessions_new_login_still_works(auth_client):
    _setup_owner(auth_client)
    auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"}
    )
    first_token = auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"}
    ).json()["access_token"]
    auth_client.post(
        "/auth/me/revoke-sessions", headers={"Authorization": f"Bearer {first_token}"}
    )
    new_token = auth_client.post(
        "/auth/login", json={"email": "owner@example.com", "password": "supersecret1234"}
    ).json()["access_token"]
    resp = auth_client.get("/auth/me", headers={"Authorization": f"Bearer {new_token}"})
    assert resp.status_code == 200


# ── Config router ─────────────────────────────────────────────────────────────

_OWNER = UserOut(id=1, email="owner@example.com", name=None, is_workspace_admin=True)
_VIEWER = UserOut(id=2, email="viewer@example.com", name=None, is_workspace_admin=False)

_MOCK_CONFIG = {
    "worker_poll_seconds": "5",
}


@pytest.fixture()
def config_client():
    """No auth override — all protected endpoints return 401."""
    a = FastAPI()
    a.include_router(config_router, prefix="/config")
    return TestClient(a)


@pytest.fixture()
def config_client_viewer():
    """Authenticated as a non-owner user."""
    a = FastAPI()
    a.dependency_overrides[require_auth] = lambda: _VIEWER
    a.include_router(config_router, prefix="/config")
    return TestClient(a)


@pytest.fixture()
def config_owner(db):
    u = User(email="cfg-owner@example.com", password_hash=None, is_workspace_admin=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    return UserOut(id=u.id, email=u.email, name=None, is_workspace_admin=True)


@pytest.fixture()
def config_client_owner(db, config_owner):
    """Authenticated as the owner (a real user row, so the update's audit write can land)."""
    a = FastAPI()
    a.dependency_overrides[require_auth] = lambda: config_owner
    a.dependency_overrides[require_workspace_admin] = lambda: config_owner
    a.dependency_overrides[get_db] = lambda: db
    a.include_router(config_router, prefix="/config")
    return TestClient(a)


def test_update_config_is_audited(config_client_owner, db):
    from src.core.db import AuditLog

    with patch("src.routers.config.set_config"), patch("src.routers.config.read_all", return_value={}):
        resp = config_client_owner.put("/config/registration_enabled", json={"value": "false"})
    assert resp.status_code == 200
    row = db.query(AuditLog).filter(AuditLog.action == "config.update").one()
    assert row.target == "registration_enabled" and row.actor == "cfg-owner@example.com"


def test_get_config_unauthenticated(config_client):
    resp = config_client.get("/config")
    assert resp.status_code == 401


def test_get_config_non_owner_forbidden(config_client_viewer):
    resp = config_client_viewer.get("/config")
    assert resp.status_code == 403


def test_get_config_owner(config_client_owner):
    with patch("src.routers.config.read_all", return_value=_MOCK_CONFIG):
        resp = config_client_owner.get("/config")
    assert resp.status_code == 200
    assert resp.json()["worker_poll_seconds"] == "5"


def test_update_config_unauthenticated(config_client):
    resp = config_client.put("/config/worker_poll_seconds", json={"value": "10"})
    assert resp.status_code == 401


def test_update_config_non_owner_forbidden(config_client_viewer):
    resp = config_client_viewer.put("/config/worker_poll_seconds", json={"value": "10"})
    assert resp.status_code == 403


def test_update_config_unknown_key(config_client_owner):
    resp = config_client_owner.put("/config/unknown_key", json={"value": "x"})
    assert resp.status_code == 400


def test_update_config_invalid_int(config_client_owner):
    resp = config_client_owner.put("/config/worker_poll_seconds", json={"value": "notanint"})
    assert resp.status_code == 422


@pytest.mark.parametrize("value", ["0", "-5"])
def test_update_config_int_below_minimum(config_client_owner, value):
    resp = config_client_owner.put("/config/worker_poll_seconds", json={"value": value})
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "key,value",
    [
        ("dependabot_sla_critical_days", "1000000"),
        ("dependabot_sla_high_days", "3651"),
        ("pr_nudge_stale_days", "3651"),
        ("gap_heal_stale_hours", "87601"),
        ("retention_jobs_days", "3651"),
        ("invitation_lifetime_days", "91"),
        ("stale_scan_days", "366"),
    ],
)
def test_update_config_day_and_hour_settings_have_an_upper_bound(config_client_owner, key, value):
    # A huge value would overflow `now - timedelta(...)` in the SLA sweep, notification feed and digest.
    resp = config_client_owner.put(f"/config/{key}", json={"value": value})
    assert resp.status_code == 422
    assert "at most" in resp.json()["detail"]


def test_update_config_valid_worker_poll_seconds(config_client_owner):
    with (
        patch("src.routers.config.set_config") as mock_set,
        patch("src.routers.config.read_all", return_value=_MOCK_CONFIG),
    ):
        resp = config_client_owner.put("/config/worker_poll_seconds", json={"value": "10"})
    assert resp.status_code == 200
    mock_set.assert_called_once_with("worker_poll_seconds", "10", db=ANY)


# github_api_base and cors_origins are env-only, not runtime-editable.
@pytest.mark.parametrize("key", ["github_api_base", "cors_origins"])
def test_update_config_removed_keys_rejected(config_client_owner, key):
    resp = config_client_owner.put(f"/config/{key}", json={"value": "https://x.com"})
    assert resp.status_code == 400


def test_update_config_digest_cadence_rejects_bad_value(config_client_owner):
    resp = config_client_owner.put("/config/digest_cadence", json={"value": "daily"})
    assert resp.status_code == 422
    assert "one of" in resp.json()["detail"]


@pytest.mark.parametrize("value", ["off", "weekly", "monthly"])
def test_update_config_digest_cadence_accepts_valid_values(config_client_owner, value):
    with (
        patch("src.routers.config.set_config") as mock_set,
        patch("src.routers.config.read_all", return_value=_MOCK_CONFIG),
    ):
        resp = config_client_owner.put("/config/digest_cadence", json={"value": value})
    assert resp.status_code == 200
    mock_set.assert_called_once_with("digest_cadence", value, db=ANY)


@pytest.mark.parametrize("value", ["yes", "1", ""])
def test_update_config_invalid_bool(config_client_owner, value):
    resp = config_client_owner.put("/config/registration_enabled", json={"value": value})
    assert resp.status_code == 422


def test_update_config_valid_bool(config_client_owner):
    with (
        patch("src.routers.config.set_config") as mock_set,
        patch("src.routers.config.read_all", return_value={**_MOCK_CONFIG, "registration_enabled": "false"}),
    ):
        resp = config_client_owner.put("/config/registration_enabled", json={"value": "false"})
    assert resp.status_code == 200
    mock_set.assert_called_once_with("registration_enabled", "false", db=ANY)


@pytest.mark.parametrize("value", ["weekly", "yes", ""])
def test_update_config_invalid_pr_nudge_mode(config_client_owner, value):
    resp = config_client_owner.put("/config/pr_nudge_mode", json={"value": value})
    assert resp.status_code == 422


@pytest.mark.parametrize("value", ["off", "comment", "label"])
def test_update_config_valid_pr_nudge_mode(config_client_owner, value):
    with (
        patch("src.routers.config.set_config") as mock_set,
        patch("src.routers.config.read_all", return_value={**_MOCK_CONFIG, "pr_nudge_mode": value}),
    ):
        resp = config_client_owner.put("/config/pr_nudge_mode", json={"value": value})
    assert resp.status_code == 200
    mock_set.assert_called_once_with("pr_nudge_mode", value, db=ANY)


def test_update_config_pr_nudge_stale_days_is_int_validated(config_client_owner):
    resp = config_client_owner.put("/config/pr_nudge_stale_days", json={"value": "0"})
    assert resp.status_code == 422


@pytest.mark.parametrize("key", ["membership_reconcile_poll_seconds", "membership_reconcile_stale_hours"])
def test_update_config_membership_reconcile_keys_are_int_validated(config_client_owner, key):
    # These keys must be int-validated so a non-numeric value 422s at write time instead of
    # silently falling back to the default on every loop iteration.
    resp = config_client_owner.put(f"/config/{key}", json={"value": "notanint"})
    assert resp.status_code == 422


def test_update_config_success(config_client_owner):
    with (
        patch("src.routers.config.set_config") as mock_set,
        patch("src.routers.config.read_all", return_value={**_MOCK_CONFIG, "worker_poll_seconds": "10"}),
    ):
        resp = config_client_owner.put("/config/worker_poll_seconds", json={"value": "10"})
    assert resp.status_code == 200
    mock_set.assert_called_once_with("worker_poll_seconds", "10", db=ANY)
    assert resp.json()["worker_poll_seconds"] == "10"


def test_require_auth_trusts_db_admin_flag_over_token_claim(db):
    from fastapi.security import HTTPAuthorizationCredentials

    from src.core.auth import create_access_token, require_auth

    user = User(email="plain@example.com", password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    forged_claims = create_access_token(user.id, "other@example.com", True, None, user.token_version)

    out = require_auth(HTTPAuthorizationCredentials(scheme="Bearer", credentials=forged_claims), None, db)

    assert out.is_workspace_admin is False
    assert out.email == "plain@example.com"


# ── retention windows (days; 0 switches the purge off) ───────────────────────

_RETENTION_KEYS = ("retention_webhook_deliveries_days", "retention_jobs_days", "retention_repo_events_days")


@pytest.mark.parametrize("key", _RETENTION_KEYS)
@pytest.mark.parametrize("value", ["0", "30", "3650"])
def test_update_config_accepts_retention_windows_including_zero(config_client_owner, key, value):
    with patch("src.routers.config.set_config") as set_config, patch("src.routers.config.read_all", return_value={}):
        resp = config_client_owner.put(f"/config/{key}", json={"value": value})
    assert resp.status_code == 200
    assert set_config.call_args.args[:2] == (key, value)


@pytest.mark.parametrize("key", _RETENTION_KEYS)
@pytest.mark.parametrize("value, fragment", [("-1", "at least 0"), ("3651", "at most 3650"), ("soon", "integer")])
def test_update_config_rejects_invalid_retention_windows(config_client_owner, key, value, fragment):
    with patch("src.routers.config.set_config") as set_config:
        resp = config_client_owner.put(f"/config/{key}", json={"value": value})
    assert resp.status_code == 422
    assert fragment in resp.json()["detail"]
    set_config.assert_not_called()


def test_update_config_still_rejects_zero_for_other_integer_keys(config_client_owner):
    resp = config_client_owner.put("/config/worker_poll_seconds", json={"value": "0"})
    assert resp.status_code == 422
    assert "at least 1" in resp.json()["detail"]


def _set_allowed_domains(db, value):
    db.execute(
        text("INSERT INTO app_config (key, value, updated_at) VALUES ('allowed_registration_domains', :v, NOW())"),
        {"v": value},
    )


def _register(client, email, invite_token=None):
    return client.post(
        "/auth/register", json={"email": email, "password": "supersecret1234", "invite_token": invite_token}
    )


def test_registration_is_limited_to_the_allowed_domains(auth_client, db):
    _setup_owner(auth_client)
    _set_allowed_domains(db, "corp.example,partner.example")

    assert _register(auth_client, "ann@corp.example").status_code == 201
    assert _register(auth_client, "Bob@PARTNER.example").status_code == 201
    assert _register(auth_client, "eve@other.example").status_code == 403
    assert _register(auth_client, "eve@sub.corp.example").status_code == 403  # a subdomain must be listed itself
    assert _register(auth_client, "eve@corp.example.evil.example").status_code == 403


def test_an_unset_or_empty_domain_list_keeps_registration_open(auth_client, db):
    _setup_owner(auth_client)
    assert _register(auth_client, "anyone@example.org").status_code == 201
    _set_allowed_domains(db, "")
    assert _register(auth_client, "someone@example.net").status_code == 201


def test_an_invitation_still_opens_registration_outside_the_allowed_domains(auth_client, db):
    owner = _setup_owner(auth_client)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    token = invitation_repo.create(
        db, org_id=org.id, email="guest@elsewhere.example", invited_by_user_id=owner["user"]["id"]
    ).token
    _set_allowed_domains(db, "corp.example")

    assert _register(auth_client, "guest@elsewhere.example").status_code == 403
    resp = _register(auth_client, "guest@elsewhere.example", token)
    assert resp.status_code == 201
    # ...but the account still has to verify its email before it can accept the invitation.
    assert db.query(User).filter(User.email == "guest@elsewhere.example").one().email_verified is False


def test_a_matching_domain_does_not_open_a_closed_registration(auth_client, db):
    _setup_owner(auth_client)
    db.execute(text("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_enabled', 'false', NOW())"))
    _set_allowed_domains(db, "corp.example")
    assert _register(auth_client, "ann@corp.example").status_code == 403


def test_allowed_registration_domains_are_normalised_before_saving(config_client_owner, db):
    from src.core.db import AuditLog

    with patch("src.routers.config.set_config") as save, patch("src.routers.config.read_all", return_value={}):
        resp = config_client_owner.put(
            "/config/allowed_registration_domains", json={"value": " @Corp.Example, partner.example\ncorp.example "}
        )
    assert resp.status_code == 200
    assert save.call_args.args[:2] == ("allowed_registration_domains", "corp.example,partner.example")
    import json

    payload = db.query(AuditLog).filter(AuditLog.action == "config.update").one().payload
    assert json.loads(payload) == {"value": "corp.example,partner.example"}


def test_allowed_registration_domains_reject_a_malformed_entry(config_client_owner):
    resp = config_client_owner.put("/config/allowed_registration_domains", json={"value": "corp.example, not a domain!"})
    assert resp.status_code == 422


def _login(client, email):
    return client.post("/auth/login", json={"email": email, "password": "supersecret1234"})


def test_open_instance_without_smtp_keeps_instant_signup(auth_client, db):
    _setup_owner(auth_client)
    with patch("src.routers.auth.smtp_configured", return_value=False):
        resp = _register(auth_client, "anyone@example.org")
        assert resp.status_code == 201 and "access_token" in resp.json()
        assert _login(auth_client, "anyone@example.org").status_code == 200


def test_a_domain_restricted_instance_gives_no_session_until_the_email_is_verified(auth_client, db):
    _setup_owner(auth_client)
    _set_allowed_domains(db, "corp.example")
    with patch("src.routers.auth.smtp_configured", return_value=False):
        resp = _register(auth_client, "ann@corp.example")
        assert resp.status_code == 201
        assert resp.json() == {"verification_required": True, "email": "ann@corp.example", "email_sent": False}
        assert "access_token" not in resp.json()

        login = _login(auth_client, "ann@corp.example")
        assert login.status_code == 403
        # No SMTP, so no link exists to follow: the message points at an admin instead.
        assert login.json()["detail"] == "Ask a workspace admin to verify your account"
        user = db.query(User).filter(User.email == "ann@corp.example").one()
        user.email_verified = True
        db.commit()
        assert _login(auth_client, "ann@corp.example").status_code == 200


def test_a_wrong_password_on_an_unverified_account_is_still_a_plain_401(auth_client, db):
    _setup_owner(auth_client)
    _set_allowed_domains(db, "corp.example")
    _register(auth_client, "ann@corp.example")
    resp = auth_client.post("/auth/login", json={"email": "ann@corp.example", "password": "not-the-password-1"})
    assert resp.status_code == 401


def test_a_configured_smtp_also_requires_verification_without_a_domain_list(auth_client, db):
    _setup_owner(auth_client)
    with patch("src.routers.auth.smtp_configured", return_value=True), patch(
        "src.routers.auth._send_verification_email_best_effort"
    ):
        resp = _register(auth_client, "anyone@example.org")
        assert resp.status_code == 201 and resp.json()["verification_required"] is True
        assert resp.json()["email_sent"] is True
        login = _login(auth_client, "anyone@example.org")
        assert login.status_code == 403
        assert login.json()["detail"] == "Verify your email first: follow the link we sent you"


def test_an_invited_registrant_is_gated_too_and_the_workspace_admin_is_not(auth_client, db):
    owner = _setup_owner(auth_client)
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=owner["user"]["id"], role="admin")
    token = invitation_repo.create(
        db, org_id=org.id, email="guest@elsewhere.example", invited_by_user_id=owner["user"]["id"]
    ).token
    _set_allowed_domains(db, "corp.example")
    with patch("src.routers.auth.smtp_configured", return_value=False):
        resp = _register(auth_client, "guest@elsewhere.example", token)
        assert resp.json()["verification_required"] is True
        assert _login(auth_client, "guest@elsewhere.example").status_code == 403
        assert _login(auth_client, "owner@example.com").status_code == 200  # created by /auth/setup, verified

