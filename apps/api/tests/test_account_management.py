"""Changing the account email (confirmed through a link to the new address) and deleting one's own account."""

import json
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import create_access_token
from src.core._crypto import decrypt_job_token, encrypt_job_token
from src.core.config import settings
from src.core.db import AuditLog, Membership, NotificationDestination, ScanResult, Tenant, User, UserSession, get_db, set_session_tenant
from src.core.rate_limit import _account_buckets as _account_rate_limit_buckets
from src.core.rate_limit import _buckets as _rate_limit_buckets
from src.repositories import audit_repo, invitation_repo, org_membership_repo, org_repo
from src.routers.auth import router as auth_router
from src.services import email_change, password_reset
from src.services.email import EmailNotConfigured


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _rate_limit_buckets.clear()
    _account_rate_limit_buckets.clear()
    yield
    _rate_limit_buckets.clear()
    _account_rate_limit_buckets.clear()


@pytest.fixture(autouse=True)
def notice(monkeypatch):
    """The "your email was changed" notice goes to the old address after the response; never reach a real SMTP server."""
    sent = MagicMock()
    monkeypatch.setattr("src.routers.auth.send_email_changed_notice", sent)
    return sent


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _setup_owner(client):
    resp = client.post("/auth/setup", json={"email": "owner@example.com", "password": "supersecret1234"})
    assert resp.status_code == 201
    return resp.json()


def _register(client, email="member@example.com"):
    resp = client.post("/auth/register", json={"email": email, "password": "supersecret1234"})
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _smtp_on(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", "clevis@example.com")


def _rows(db, action):
    return db.query(AuditLog).filter(AuditLog.action == action).order_by(AuditLog.id).all()


def _github_only_headers(db):
    user = User(email="gh-only@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    return user.id, {"Authorization": f"Bearer {create_access_token(user.id, user.email, False)}"}


# --- change email ---------------------------------------------------------------------------------------

def test_email_change_is_confirmed_through_a_link_sent_to_the_new_address(client, db, monkeypatch):
    _setup_owner(client)
    headers = _register(client)
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        resp = client.post("/auth/me/email", headers=headers, json={"new_email": "New@Example.com", "password": "supersecret1234"})
    assert resp.status_code == 200
    assert send.call_args.args[0] == "new@example.com" and "/confirm-email-change?token=" in send.call_args.args[1]
    token = send.call_args.args[1].split("token=", 1)[1]
    # Nothing changes until the link is opened.
    assert db.query(User).filter(User.email == "member@example.com").one().email_verified is False

    assert client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"}).status_code == 200
    db.expire_all()
    changed = db.query(User).filter(User.email == "new@example.com").one()
    assert changed.email_verified is True and changed.token_version == 1
    row = _rows(db, "auth.email_changed")[0]
    assert row.actor == "member@example.com" and row.target == "member@example.com"  # the account's earlier rows' address
    payload = json.loads(row.payload)
    assert payload["from"] == "member@example.com" and payload["to"] == "new@example.com"

    assert client.get("/auth/me", headers=headers).status_code == 401  # signed out: session tokens carried the old email
    assert client.post("/auth/login", json={"email": "new@example.com", "password": "supersecret1234"}).status_code == 200
    assert client.post("/auth/login", json={"email": "member@example.com", "password": "supersecret1234"}).status_code == 401
    assert client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"}).status_code == 400  # single use


def test_opening_the_link_without_the_accounts_password_changes_nothing(client, db, monkeypatch):
    _setup_owner(client)
    headers = _register(client)
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        client.post("/auth/me/email", headers=headers, json={"new_email": "new@example.com", "password": "supersecret1234"})
    assert send.call_args.args[2] == "member@example.com"  # the mail says which account asked
    token = send.call_args.args[1].split("token=", 1)[1]

    assert client.post("/auth/confirm-email-change", json={"token": token}).status_code == 422
    wrong = client.post("/auth/confirm-email-change", json={"token": token, "password": "not-the-password"})
    assert wrong.status_code == 400
    db.expire_all()
    user = db.query(User).filter(User.email == "member@example.com").one()
    assert user.email_verified is False and user.token_version == 0


def test_the_old_address_is_told_when_the_email_is_changed(client, db, monkeypatch, notice):
    _setup_owner(client)
    headers = _register(client)
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        client.post("/auth/me/email", headers=headers, json={"new_email": "new@example.com", "password": "supersecret1234"})
    token = send.call_args.args[1].split("token=", 1)[1]
    notice.assert_not_called()  # asking is not changing

    assert client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"}).status_code == 200
    notice.assert_called_once_with("member@example.com", "new@example.com")


def test_a_failing_notice_does_not_undo_the_email_change(client, db, monkeypatch, notice):
    _setup_owner(client)
    headers = _register(client)
    _smtp_on(monkeypatch)
    notice.side_effect = RuntimeError("smtp down")
    with patch("src.routers.auth.send_email_change_email") as send:
        client.post("/auth/me/email", headers=headers, json={"new_email": "new@example.com", "password": "supersecret1234"})
    token = send.call_args.args[1].split("token=", 1)[1]

    assert client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"}).status_code == 200
    assert db.query(User).filter(User.email == "new@example.com").count() == 1


def test_an_unconfigured_smtp_does_not_undo_the_email_change(client, db, monkeypatch, notice):
    _setup_owner(client)
    headers = _register(client)
    _smtp_on(monkeypatch)
    notice.side_effect = EmailNotConfigured()
    with patch("src.routers.auth.send_email_change_email") as send:
        client.post("/auth/me/email", headers=headers, json={"new_email": "new@example.com", "password": "supersecret1234"})
    token = send.call_args.args[1].split("token=", 1)[1]

    assert client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"}).status_code == 200
    assert db.query(User).filter(User.email == "new@example.com").count() == 1


def test_email_change_requests_are_checked(client, db, monkeypatch):
    _setup_owner(client)
    headers = _register(client)
    body = {"new_email": "new@example.com", "password": "supersecret1234"}

    assert client.post("/auth/me/email", headers=headers, json=body).status_code == 409  # no SMTP: no link can be sent
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        assert client.post("/auth/me/email", headers=headers, json={**body, "password": "wrong-password-1"}).status_code == 400
        assert client.post("/auth/me/email", headers=headers, json={**body, "new_email": "MEMBER@example.com"}).status_code == 400
        assert client.post("/auth/me/email", headers=headers, json={**body, "new_email": "Owner@example.com"}).status_code == 409
        _, gh_headers = _github_only_headers(db)
        assert client.post("/auth/me/email", headers=gh_headers, json=body).status_code == 400
    send.assert_not_called()


def test_email_change_links_are_rejected_when_forged_or_taken(client, db):
    _setup_owner(client)
    headers = _register(client)
    member = db.query(User).filter(User.email == "member@example.com").one()

    assert client.post("/auth/confirm-email-change", json={"token": "garbage", "password": "supersecret1234"}).status_code == 400
    # A password-reset token is not an email-change token.
    reset = password_reset.make_token(member.id, member.password_hash, member.email)
    assert client.post("/auth/confirm-email-change", json={"token": reset, "password": "supersecret1234"}).status_code == 400
    # The address was taken between the request and the click.
    taken = email_change.make_token(member, "owner@example.com")
    assert client.post("/auth/confirm-email-change", json={"token": taken, "password": "supersecret1234"}).status_code == 409
    assert db.query(User).filter(User.id == member.id).one().email == "member@example.com"
    assert client.get("/auth/me", headers=headers).status_code == 200


def test_a_reset_link_issued_before_an_email_change_stops_working(client, db):
    _setup_owner(client)
    _register(client)
    member = db.query(User).filter(User.email == "member@example.com").one()
    reset = password_reset.make_token(member.id, member.password_hash, member.email)
    member.email = "moved@example.com"
    db.flush()
    r = client.post("/auth/reset-password", json={"token": reset, "password": "brand-new-pass-1"})
    assert r.status_code == 400


def test_a_pending_email_change_is_cancelled_by_a_password_reset_or_sign_out_everywhere(client, db):
    _setup_owner(client)
    headers = _register(client)
    member = db.query(User).filter(User.email == "member@example.com").one()
    token = email_change.make_token(member, "new@example.com")
    assert client.post("/auth/me/password", headers=headers, json={"current_password": "supersecret1234", "new_password": "a-brand-new-password"}).status_code == 200
    r = client.post("/auth/confirm-email-change", json={"token": token, "password": "a-brand-new-password"})
    assert r.status_code == 400 and "link" in r.json()["detail"].lower()

    db.expire_all()
    member = db.query(User).filter(User.email == "member@example.com").one()
    token = email_change.make_token(member, "new@example.com")
    member.token_version += 1  # signed out everywhere
    db.commit()
    r = client.post("/auth/confirm-email-change", json={"token": token, "password": "a-brand-new-password"})
    assert r.status_code == 400 and "link" in r.json()["detail"].lower()
    assert db.query(User).filter(User.email == "member@example.com").first() is not None


# --- delete account -------------------------------------------------------------------------------------

def _org_with(db, *members):
    org = org_repo.get_or_create(db, github_login="acme-del")
    for user_id, role in members:
        org_membership_repo.get_or_create(db, org_id=org.id, user_id=user_id, role=role, source="invite")
    return org


def test_a_member_deletes_their_account_and_what_hangs_off_it(client, db):
    owner = _setup_owner(client)
    headers = _register(client)
    member_id = db.query(User).filter(User.email == "member@example.com").one().id
    org = _org_with(db, (owner["user"]["id"], "admin"), (member_id, "member"))
    org_tenant = org.tenant_id
    invitation_repo.create(db, org_id=org.id, email="friend@example.com", invited_by_user_id=member_id)
    db.add(
        ScanResult(
            owner="acme-del", score=90, total_checks=1, failed_checks=0, checks_json="[]",
            tenant_id=org_tenant, scanned_by_user_id=member_id,
        )
    )
    db.commit()
    personal = db.query(Tenant).filter(Tenant.personal_user_id == member_id).one().id

    resp = client.post("/auth/me/delete", headers=headers, json={"confirm_email": "Member@Example.com", "password": "supersecret1234"})
    assert resp.status_code == 204

    db.expire_all()
    assert db.query(User).filter(User.id == member_id).first() is None
    assert db.query(Tenant).filter(Tenant.id == personal).first() is None
    assert db.query(Membership).filter(Membership.user_id == member_id).count() == 0
    assert db.query(UserSession).filter(UserSession.user_id == member_id).count() == 0
    set_session_tenant(db, org_tenant)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org_tenant).one().scanned_by_user_id is None
    assert not invitation_repo.list_pending_for_email(db, "friend@example.com")
    assert db.query(AuditLog).filter(AuditLog.tenant_id == personal).count() == 0  # nothing points at the deleted tenant
    set_session_tenant(db, org_tenant)  # RLS: the session still points at the deleted personal tenant
    left = db.query(AuditLog).filter(AuditLog.action == "account.deleted").one()
    assert left.actor == "member@example.com" and left.tenant_id == org_tenant  # the org keeps a trace
    assert client.get("/auth/me", headers=headers).status_code == 401


def test_deleting_an_account_keeps_its_audit_rows_for_the_workspace_admin(client, db):
    _setup_owner(client)
    headers = _register(client)
    member_id = db.query(User).filter(User.email == "member@example.com").one().id
    personal = db.query(Tenant).filter(Tenant.personal_user_id == member_id).one().id
    audit_repo.write(db, "member@example.com", "security.remediate", "outside/repo", {}, tenant_id=personal)  # sets the RLS tenant
    before = db.query(AuditLog).filter(AuditLog.tenant_id == personal).count()
    assert before >= 1  # the row above plus any sign-in rows

    resp = client.post("/auth/me/delete", headers=headers, json={"confirm_email": "member@example.com", "password": "supersecret1234"})
    assert resp.status_code == 204

    db.expire_all()
    assert db.query(Tenant).filter(Tenant.id == personal).first() is None
    # Detached rows have no tenant, which audit_logs' RLS hides from ordinary reads by design; the workspace admin
    # reads them through the SECURITY DEFINER view (no tenant context), so assert through that.
    kept = db.execute(
        text("SELECT action, tenant_id FROM audit_logs_for_admin(NULL, 1000) WHERE actor = 'member@example.com'")
    ).all()
    assert len(kept) == before and all(tenant_id is None for _, tenant_id in kept)
    assert "security.remediate" in {action for action, _ in kept}


def test_deleting_an_account_also_clears_references_left_in_an_org_they_already_left(client, db):
    owner = _setup_owner(client)
    headers = _register(client)
    member_id = db.query(User).filter(User.email == "member@example.com").one().id
    org = _org_with(db, (owner["user"]["id"], "admin"))  # the member is no longer in it
    invitation_repo.create(db, org_id=org.id, email="friend@example.com", invited_by_user_id=member_id)
    db.add(ScanResult(owner="acme-del", score=90, total_checks=1, failed_checks=0, checks_json="[]", tenant_id=org.tenant_id, scanned_by_user_id=member_id))
    db.commit()

    resp = client.post("/auth/me/delete", headers=headers, json={"confirm_email": "member@example.com", "password": "supersecret1234"})
    assert resp.status_code == 204
    db.expire_all()
    assert db.query(User).filter(User.id == member_id).first() is None
    set_session_tenant(db, org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).one().scanned_by_user_id is None


def test_account_deletion_is_confirmed_and_refused_when_it_would_strand_something(client, db):
    owner = _setup_owner(client)
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    headers = _register(client)
    member_id = db.query(User).filter(User.email == "member@example.com").one().id
    _org_with(db, (member_id, "admin"))  # the only admin of acme-del

    typed_wrong = client.post("/auth/me/delete", headers=headers, json={"confirm_email": "nope@example.com", "password": "supersecret1234"})
    assert typed_wrong.status_code == 400
    wrong_password = client.post("/auth/me/delete", headers=headers, json={"confirm_email": "member@example.com", "password": "wrong-password-1"})
    assert wrong_password.status_code == 400
    sole_admin = client.post("/auth/me/delete", headers=headers, json={"confirm_email": "member@example.com", "password": "supersecret1234"})
    assert sole_admin.status_code == 409 and "acme-del" in sole_admin.json()["detail"]
    workspace_admin = client.post("/auth/me/delete", headers=owner_headers, json={"confirm_email": "owner@example.com", "password": "supersecret1234"})
    assert workspace_admin.status_code == 409 and "workspace admin" in workspace_admin.json()["detail"]
    assert db.query(User).filter(User.id == member_id).first() is not None  # nothing was deleted


def test_a_github_only_account_deletes_with_just_its_email(client, db):
    _setup_owner(client)
    user_id, headers = _github_only_headers(db)
    assert client.post("/auth/me/delete", headers=headers, json={"confirm_email": "gh-only@example.com"}).status_code == 204
    db.expire_all()
    assert db.query(User).filter(User.id == user_id).first() is None


def test_me_says_whether_the_account_has_a_password(client, db):
    """The UI hides the password and email forms for a GitHub-only account (#1163)."""
    _setup_owner(client)
    assert client.get("/auth/me", headers=_register(client)).json()["has_password"] is True
    _, gh_headers = _github_only_headers(db)
    assert client.get("/auth/me", headers=gh_headers).json()["has_password"] is False


# --- an unverified squatter does not block the real owner's email change (#1500) -------------------------

def _squat(client, db, email="owner-corp@example.com"):
    """A self-registered, never-verified account holding an address it does not own."""
    _register(client, email)
    squatter = db.query(User).filter(User.email == email).one()
    assert not squatter.email_verified and squatter.github_user_id is None and not squatter.is_workspace_admin
    return squatter


def test_an_unclaimed_registration_does_not_block_an_email_change_and_is_replaced_on_confirm(client, db, monkeypatch):
    _setup_owner(client)
    headers = _register(client)
    squatter = _squat(client, db)
    squatter_id = squatter.id
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        resp = client.post("/auth/me/email", headers=headers, json={"new_email": "owner-corp@example.com", "password": "supersecret1234"})
    assert resp.status_code == 200
    token = send.call_args.args[1].split("token=", 1)[1]
    # Asking proves nothing about the mailbox, so the squatter's row is still there.
    assert db.query(User).filter(User.id == squatter_id).count() == 1

    assert client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"}).status_code == 200
    db.expire_all()
    assert db.query(User).filter(User.id == squatter_id).count() == 0
    assert db.query(User).filter(User.email == "owner-corp@example.com").one().email_verified is True
    assert json.loads(_rows(db, "auth.unverified_registration_replaced")[0].payload)["replaced_user_id"] == squatter_id


def test_a_verified_holder_still_blocks_an_email_change(client, db, monkeypatch):
    _setup_owner(client)
    headers = _register(client)
    holder = _squat(client, db)
    holder.email_verified = True
    db.commit()
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        resp = client.post("/auth/me/email", headers=headers, json={"new_email": holder.email, "password": "supersecret1234"})
    assert resp.status_code == 409
    send.assert_not_called()


def test_a_confirmed_email_change_is_refused_when_the_unclaimed_holder_cannot_be_deleted(client, db, monkeypatch):
    from src.services import account_deletion

    _setup_owner(client)
    headers = _register(client)
    squatter = _squat(client, db)
    squatter_id = squatter.id
    _smtp_on(monkeypatch)
    with patch("src.routers.auth.send_email_change_email") as send:
        client.post("/auth/me/email", headers=headers, json={"new_email": "owner-corp@example.com", "password": "supersecret1234"})
    token = send.call_args.args[1].split("token=", 1)[1]
    monkeypatch.setattr(
        account_deletion, "delete_account", lambda *_a, **_k: (_ for _ in ()).throw(account_deletion.AccountDeletionRefused(["x"]))
    )
    resp = client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"})
    assert resp.status_code == 409
    db.expire_all()
    assert db.query(User).filter(User.id == squatter_id).count() == 1


# --- an unproven GitHub link does not survive the account being taken over --------------------------------------

def _squat_with_github(db, *, admin_count=1):
    """An unverified account with a linked GitHub identity and the org memberships that identity granted."""
    user = User(
        email="victim@example.com", name=None, password_hash=None, is_workspace_admin=False, email_verified=False,
        github_user_id=999, github_login="attacker",
    )
    other = User(email="other-admin@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add_all([user, other])
    db.commit()
    orgs = {}
    for login, role in (("shared-co", "member"), ("solo-co", "admin")):
        org = org_repo.get_or_create(db, login)
        org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role=role)
        orgs[login] = org
    org_membership_repo.get_or_create(db, org_id=orgs["shared-co"].id, user_id=other.id, role="admin")
    return user, orgs


def test_dropping_an_unproven_link_removes_what_it_granted_but_keeps_an_org_manageable(db):
    from src.routers.auth import _drop_unproven_github_link

    user, orgs = _squat_with_github(db)
    invited = org_repo.get_or_create(db, "invited-co")  # not granted by GitHub, so it is not the link's to remove
    org_membership_repo.get_or_create(db, org_id=invited.id, user_id=user.id, role="member", source="invite")
    dropped = _drop_unproven_github_link(db, user)
    db.commit()
    assert dropped["memberships_removed"] == ["shared-co"] and dropped["memberships_kept"] == ["solo-co"]
    assert user.github_user_id is None and user.github_login is None
    assert org_membership_repo.get(db, orgs["shared-co"].id, user.id) is None
    kept = org_membership_repo.get(db, orgs["solo-co"].id, user.id)
    assert kept.role == "admin" and kept.source == "invite"  # never leaves an org without an admin
    for org in orgs.values():  # each org's row is read under that org
        set_session_tenant(db, org.tenant_id)
        assert len([r for r in _rows(db, "membership.github_unlinked") if r.tenant_id == org.tenant_id]) == 1


def test_admin_verify_drops_an_unproven_link(client, db, monkeypatch):
    admin = {"Authorization": f"Bearer {_setup_owner(client)['access_token']}"}
    monkeypatch.setattr(settings, "smtp_host", None)
    user, orgs = _squat_with_github(db)
    resp = client.post("/auth/admin/verify-email", headers=admin, json={"email": user.email})
    assert resp.status_code == 200
    db.expire_all()
    assert user.github_user_id is None and user.token_version == 1


@pytest.mark.parametrize("role", [None, "clevis_api"])
def test_an_email_change_moves_the_digest_and_email_alert_recipients(client, db, role):
    owner = _setup_owner(client)
    user = db.query(User).filter(User.id == owner["user"]["id"]).one()
    user.email_verified = True
    old = user.email
    org = _org_with(db, (user.id, "admin"))
    other = org_repo.get_or_create(db, github_login="unrelated")
    # Each org row is only writable under its own tenant (CI runs the suite as clevis_api).
    set_session_tenant(db, other.tenant_id)
    other.digest_recipients = [old]  # not their org: left alone
    db.flush()
    set_session_tenant(db, org.tenant_id)
    org.digest_recipients = [old.upper(), "keep@example.com"]
    db.flush()
    key = settings.job_secret_key.get_secret_value()
    set_session_tenant(db, org.tenant_id)
    destination = NotificationDestination(
        tenant_id=org.tenant_id, kind="email", name="on-call", encrypted_url=encrypt_job_token(json.dumps([old]), key), events=[]
    )
    # A Slack destination, another person's email list and an unreadable one are all left as they were.
    others = [
        NotificationDestination(tenant_id=org.tenant_id, kind=kind, name=name, encrypted_url=url, events=[])
        for kind, name, url in (
            ("slack", "chat", encrypt_job_token("https://hooks.example.com/x", key)),
            ("email", "others", encrypt_job_token(json.dumps(["keep@example.com"]), key)),
            ("email", "broken", "v2:not-a-token"),
        )
    ]
    before = [d.encrypted_url for d in others]
    destination.last_status, destination.consecutive_failures = "failed", 9  # the old mailbox was bouncing
    db.add_all([destination, *others])
    db.commit()
    token = email_change.make_token(user, "moved@example.com")
    if role:
        if not db.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
            pytest.skip("the clevis_api role is not provisioned in this database")
        db.execute(text(f"SET ROLE {role}"))
    try:
        response = client.post("/auth/confirm-email-change", json={"token": token, "password": "supersecret1234"})
    finally:
        db.execute(text("RESET ROLE"))
    assert response.status_code == 200, response.text
    set_session_tenant(db, org.tenant_id)
    db.refresh(org)
    db.refresh(destination)
    assert org.digest_recipients == ["keep@example.com", "moved@example.com"]
    assert json.loads(decrypt_job_token(destination.encrypted_url, key)) == ["moved@example.com"]
    assert destination.last_status is None and destination.consecutive_failures == 0
    assert [db.get(NotificationDestination, d.id).encrypted_url for d in others] == before
    (row,) = _rows(db, "notification.recipient_email_changed")
    assert row.tenant_id == org.tenant_id
    set_session_tenant(db, other.tenant_id)
    db.refresh(other)
    assert other.digest_recipients == [old]
