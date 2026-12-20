"""Unlinking the GitHub identity from an account, and setting a first password on a GitHub-only account (#1403)."""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import create_access_token
from src.core.db import AuditLog, Membership, User, get_db, set_session_tenant
from src.core.rate_limit import _account_buckets as _account_rate_limit_buckets
from src.core.rate_limit import _buckets as _rate_limit_buckets
from src.repositories import org_membership_repo, org_repo
from src.routers.auth import _hash_password
from src.routers.auth import router as auth_router
from src.services import password_reset
from src.services.email import EmailNotConfigured

PASSWORD = "supersecret1234"


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _rate_limit_buckets.clear()
    _account_rate_limit_buckets.clear()
    yield
    _rate_limit_buckets.clear()
    _account_rate_limit_buckets.clear()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _user(db, email="octo@example.com", *, password=True, github=True, verified=True) -> User:
    user = User(
        email=email,
        name=None,
        password_hash=_hash_password(PASSWORD) if password else None,
        email_verified=verified,
        github_user_id=4242 if github else None,
        github_login="octo" if github else None,
        avatar_url="https://avatars.example/octo" if github else None,
    )
    db.add(user)
    db.commit()
    return user


def _headers(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.email, False, token_version=user.token_version)}"}


def _audit(db, action):
    return db.query(AuditLog).filter(AuditLog.action == action).all()


def test_unlink_clears_the_identity_and_the_github_granted_memberships(client, db):
    user = _user(db)
    github_org = org_repo.get_or_create(db, github_login="gh-org")
    invited_org = org_repo.get_or_create(db, github_login="invited-org")
    org_membership_repo.get_or_create(db, org_id=github_org.id, user_id=user.id, role="member", source="github")
    org_membership_repo.get_or_create(db, org_id=invited_org.id, user_id=user.id, role="member", source="invite")
    old_headers = _headers(user)

    resp = client.post("/auth/github/unlink", json={"password": PASSWORD}, headers=old_headers)

    assert resp.status_code == 200
    db.refresh(user)
    assert (user.github_user_id, user.github_login, user.avatar_url) == (None, None, None)
    # Only the two orgs' rows: the account's own personal-tenant membership is not a GitHub grant and stays.
    org_tenants = [github_org.tenant_id, invited_org.tenant_id]
    sources = {m.tenant_id: m.source for m in db.query(Membership).filter(Membership.user_id == user.id, Membership.tenant_id.in_(org_tenants)).all()}
    assert sources == {invited_org.tenant_id: "invite"}
    assert len(_audit(db, "auth.github_unlinked")) == 1
    set_session_tenant(db, github_org.tenant_id)  # the row is written under the org's tenant, which RLS scopes reads to
    assert len(_audit(db, "membership.github_unlinked")) == 1
    # The earlier session is signed out; the token in the response is the new one.
    assert client.get("/auth/me", headers=old_headers).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {resp.json()['access_token']}"}).status_code == 200


def test_unlink_with_a_wrong_password_changes_nothing(client, db):
    user = _user(db)

    resp = client.post("/auth/github/unlink", json={"password": "not-the-password"}, headers=_headers(user))

    assert resp.status_code == 400
    db.refresh(user)
    assert user.github_user_id == 4242


def test_unlink_is_refused_for_an_account_without_a_password(client, db):
    user = _user(db, password=False)

    resp = client.post("/auth/github/unlink", json={"password": PASSWORD}, headers=_headers(user))

    assert resp.status_code == 409
    db.refresh(user)
    assert user.github_user_id == 4242


def test_unlink_is_refused_when_nothing_is_linked(client, db):
    user = _user(db, github=False)

    assert client.post("/auth/github/unlink", json={"password": PASSWORD}, headers=_headers(user)).status_code == 409


def test_unlink_is_refused_for_the_only_admin_of_an_org(client, db):
    user = _user(db)
    org = org_repo.get_or_create(db, github_login="solo-org")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin", source="github")

    resp = client.post("/auth/github/unlink", json={"password": PASSWORD}, headers=_headers(user))

    assert resp.status_code == 409 and "solo-org" in resp.json()["detail"]
    db.refresh(user)
    assert user.github_user_id == 4242
    assert db.query(Membership).filter(Membership.user_id == user.id).count() >= 1


def test_password_setup_link_sets_a_first_password_once(client, db, monkeypatch):
    user = _user(db, password=False)
    sent = MagicMock()
    monkeypatch.setattr("src.routers.auth.send_password_setup_email", sent)

    assert client.post("/auth/me/password-setup", headers=_headers(user)).status_code == 200
    to_email, url = sent.call_args.args
    assert to_email == user.email
    token = url.split("token=")[1]

    assert client.post("/auth/reset-password", json={"token": token, "password": PASSWORD}).status_code == 200
    db.refresh(user)
    assert user.password_hash is not None
    assert len(_audit(db, "auth.password_set")) == 1
    # Single use: the account has a password now, so the same link is dead.
    assert client.post("/auth/reset-password", json={"token": token, "password": "another-pass-1234"}).status_code == 400
    assert client.post("/auth/me/password-setup", headers=_headers(user)).status_code == 409


def test_password_setup_needs_working_email(client, db, monkeypatch):
    user = _user(db, password=False)
    monkeypatch.setattr("src.routers.auth.send_password_setup_email", MagicMock(side_effect=EmailNotConfigured()))

    assert client.post("/auth/me/password-setup", headers=_headers(user)).status_code == 409


def test_a_setup_link_cannot_replace_an_existing_password(client, db):
    user = _user(db)
    before = user.password_hash
    token = password_reset.make_setup_token(user.id, user.email)

    assert client.post("/auth/reset-password", json={"token": token, "password": "another-pass-1234"}).status_code == 400
    db.refresh(user)
    assert user.password_hash == before


def test_a_reset_link_cannot_set_a_password_on_a_passwordless_account(client, db):
    user = _user(db, password=False)
    token = password_reset.make_token(user.id, "x", user.email)

    assert client.post("/auth/reset-password", json={"token": token, "password": PASSWORD}).status_code == 400
