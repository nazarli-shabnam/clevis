"""Workspace-admin user management (#1510): list, force sign-out, disable/enable, delete an unverified account."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import func
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.db import AuditLog, User, get_db, set_session_tenant
from src.repositories import org_membership_repo, org_repo, tenant_repo
from src.core.rate_limit import _account_buckets, _buckets
from src.core.rbac import set_tenant_session_context
from src.routers.admin_users import router as admin_users_router
from src.routers.auth import router as auth_router

PASSWORD = "supersecret1234"


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _buckets.clear()
    _account_buckets.clear()
    yield
    _buckets.clear()
    _account_buckets.clear()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.include_router(admin_users_router, prefix="/auth/admin/users")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _h(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def admin(client):
    resp = client.post("/auth/setup", json={"email": "root@example.com", "password": PASSWORD})
    assert resp.status_code == 201
    return resp.json()["access_token"]


@pytest.fixture()
def victim(client, admin):
    resp = client.post("/auth/register", json={"email": "squat@example.com", "password": PASSWORD})
    assert resp.status_code == 201, resp.text
    return {"token": resp.json()["access_token"], "id": resp.json()["user"]["id"]}


def _users(client, admin, **params):
    resp = client.get("/auth/admin/users", headers=_h(admin), params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_the_list_shows_state_and_is_for_workspace_admins_only(client, admin, victim):
    rows = {u["email"]: u for u in _users(client, admin)}

    assert rows["squat@example.com"]["email_verified"] is False and rows["squat@example.com"]["disabled"] is False
    assert rows["root@example.com"]["is_workspace_admin"] is True and rows["squat@example.com"]["last_seen_at"] is not None
    assert [u["email"] for u in _users(client, admin, q="SQUAT")] == ["squat@example.com"]
    assert client.get("/auth/admin/users", headers=_h(victim["token"])).status_code == 403
    assert client.get("/auth/admin/users").status_code == 401


def test_the_list_filters_by_unverified_disabled_and_admin(client, db, admin, victim):
    resp = client.post("/auth/register", json={"email": "off@example.com", "password": PASSWORD})
    off_id = resp.json()["user"]["id"]
    assert client.post(f"/auth/admin/users/{off_id}/disable", headers=_h(admin)).json() == {"ok": True}
    assert client.post("/auth/register", json={"email": "checked@example.com", "password": PASSWORD}).status_code == 201
    db.query(User).filter(User.email == "checked@example.com").update({"email_verified": True})
    db.commit()

    # A disabled account is still unverified: registration never verified it, and disabling does not either.
    assert sorted(u["email"] for u in _users(client, admin, state="unverified")) == ["off@example.com", "squat@example.com"]
    assert [u["email"] for u in _users(client, admin, state="disabled")] == ["off@example.com"]
    assert [u["email"] for u in _users(client, admin, state="admin")] == ["root@example.com"]
    assert len(_users(client, admin)) == 4  # unfiltered still lists every state
    assert len(_users(client, admin, state="unverified", q="CHECKED")) == 0  # the filters combine


def test_the_state_filter_keeps_paging(client, admin, victim):
    for email in ("a@example.com", "b@example.com"):
        assert client.post("/auth/register", json={"email": email, "password": PASSWORD}).status_code == 201

    first = _users(client, admin, state="unverified", limit=1)
    second = _users(client, admin, state="unverified", limit=1, before_id=first[0]["id"])

    assert first[0]["id"] > second[0]["id"]
    assert first[0]["email"] != second[0]["email"]


def test_disabling_ends_sessions_refuses_sign_in_and_enabling_restores_it(client, db, admin, victim):
    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).json() == {"ok": True}

    assert client.get("/auth/me", headers=_h(victim["token"])).status_code == 401
    login = client.post("/auth/login", json={"email": "squat@example.com", "password": PASSWORD})
    assert login.status_code == 403 and "disabled" in login.json()["detail"]
    assert next(u for u in _users(client, admin) if u["id"] == victim["id"])["disabled"] is True

    client.post(f"/auth/admin/users/{victim['id']}/enable", headers=_h(admin))

    assert client.post("/auth/login", json={"email": "squat@example.com", "password": PASSWORD}).status_code == 200
    admin_id = db.query(User).filter(User.email == "root@example.com").one().id
    set_session_tenant(db, tenant_repo.ensure_personal_tenant(db, admin_id).id)  # audit_logs is tenant-scoped
    actions = [r.action for r in db.query(AuditLog).filter(AuditLog.action.like("user.%")).order_by(AuditLog.id)]
    assert actions == ["user.disabled", "user.enabled"]


def test_disabling_revokes_the_tokens_it_created_only_in_orgs_that_opted_in(client, db, admin, victim):
    from src.repositories import api_token_repo, org_membership_repo, org_repo

    tokens, org_tenants = {}, {}
    for login, opted_in in (("opted-in", True), ("not-opted", False)):
        org = org_repo.get_or_create(db, github_login=login)
        org.revoke_tokens_on_creator_leave = opted_in
        org_tenants[login] = org.tenant_id
        org_membership_repo.get_or_create(db, org_id=org.id, user_id=victim["id"], role="admin")
        tokens[login], _ = api_token_repo.create(
            db, tenant_id=org.tenant_id, name="ci", created_by="squat@example.com", created_by_user_id=victim["id"]
        )
    db.commit()

    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).status_code == 200

    for login in tokens:  # api_tokens is tenant-scoped: read each under its own org's tenant
        set_session_tenant(db, org_tenants[login])
        db.refresh(tokens[login])
    assert tokens["opted-in"].revoked_at is not None
    assert tokens["not-opted"].revoked_at is None  # an org that did not opt in keeps its tokens: its call
    set_session_tenant(db, org_tenants["opted-in"])
    row = db.query(AuditLog).filter(AuditLog.action == "api_token.auto_revoked").one()
    assert row.payload and "creator_disabled" in row.payload


def test_an_admin_account_cannot_be_disabled_or_deleted(client, admin):
    root_id = next(u["id"] for u in _users(client, admin) if u["email"] == "root@example.com")

    assert client.post(f"/auth/admin/users/{root_id}/disable", headers=_h(admin)).status_code == 409
    assert client.delete(f"/auth/admin/users/{root_id}", headers=_h(admin)).status_code == 409


def test_revoke_sessions_signs_the_account_out_without_disabling_it(client, admin, victim):
    assert client.post(f"/auth/admin/users/{victim['id']}/revoke-sessions", headers=_h(admin)).status_code == 200

    assert client.get("/auth/me", headers=_h(victim["token"])).status_code == 401
    assert client.post("/auth/login", json={"email": "squat@example.com", "password": PASSWORD}).status_code == 200


def test_only_an_unverified_account_can_be_deleted(client, db, admin, victim):
    db.query(User).filter(User.id == victim["id"]).update({"email_verified": True})
    db.commit()
    assert client.delete(f"/auth/admin/users/{victim['id']}", headers=_h(admin)).status_code == 409

    db.query(User).filter(User.id == victim["id"]).update({"email_verified": False})
    db.commit()
    assert client.delete(f"/auth/admin/users/{victim['id']}", headers=_h(admin)).status_code == 204

    assert db.query(User).filter(User.id == victim["id"]).count() == 0
    set_session_tenant(db, tenant_repo.ensure_personal_tenant(db, db.query(User).filter(User.email == "root@example.com").one().id).id)
    row = db.query(AuditLog).filter(AuditLog.action == "user.deleted_unverified").one()
    assert row.target == "squat@example.com"
    assert client.delete("/auth/admin/users/999999", headers=_h(admin)).status_code == 404


# --- workspace admin hand-over (#1404) ------------------------------------------------------------------

def _verify(db, user_id):
    db.query(User).filter(User.id == user_id).update({"email_verified": True})
    db.commit()


def _is_admin(db, user_id) -> bool:
    db.expire_all()
    return db.query(User).filter(User.id == user_id).one().is_workspace_admin


def _root_id(db):
    return db.query(User).filter(User.email == "root@example.com").one().id


def test_a_second_workspace_admin_can_be_added_and_both_keep_the_role(client, db, admin, victim):
    _verify(db, victim["id"])

    resp = client.post(f"/auth/admin/users/{victim['id']}/make-admin", headers=_h(admin), json={"password": PASSWORD})

    assert resp.status_code == 200 and resp.json()["demoted_self"] is False
    assert _is_admin(db, victim["id"]) and _is_admin(db, _root_id(db))
    # The new admin can use admin routes straight away.
    assert client.get("/auth/admin/users", headers=_h(victim["token"])).status_code == 200


def test_transfer_hands_the_role_over_in_one_step(client, db, admin, victim):
    _verify(db, victim["id"])

    resp = client.post(
        f"/auth/admin/users/{victim['id']}/make-admin", headers=_h(admin), json={"password": PASSWORD, "demote_self": True}
    )

    assert resp.status_code == 200
    assert _is_admin(db, victim["id"]) and not _is_admin(db, _root_id(db))
    assert client.get("/auth/admin/users", headers=_h(admin)).status_code == 403
    set_session_tenant(db, tenant_repo.ensure_personal_tenant(db, _root_id(db)).id)
    assert db.query(AuditLog).filter(AuditLog.action == "user.workspace_admin_transferred").count() == 1


def test_making_an_admin_needs_the_admins_password_and_a_verified_enabled_target(client, db, admin, victim):
    url = f"/auth/admin/users/{victim['id']}/make-admin"

    assert client.post(url, headers=_h(admin), json={"password": "not-the-password"}).status_code == 400
    assert client.post(url, headers=_h(admin), json={"password": PASSWORD}).status_code == 409  # unverified
    _verify(db, victim["id"])
    db.query(User).filter(User.id == victim["id"]).update({"disabled_at": func.now()})
    db.commit()
    assert client.post(url, headers=_h(admin), json={"password": PASSWORD}).status_code == 409  # disabled
    assert not _is_admin(db, victim["id"])
    assert client.post(url, headers=_h(victim["token"]), json={"password": PASSWORD}).status_code in (401, 403)


def test_a_workspace_admin_can_revoke_another_but_never_the_last(client, db, admin, victim):
    _verify(db, victim["id"])
    client.post(f"/auth/admin/users/{victim['id']}/make-admin", headers=_h(admin), json={"password": PASSWORD})

    # The new admin takes the role back from the first one.
    revoke = client.post(f"/auth/admin/users/{_root_id(db)}/revoke-admin", headers=_h(victim["token"]), json={"password": PASSWORD})

    assert revoke.status_code == 200 and not _is_admin(db, _root_id(db))
    # One admin is left: they cannot revoke themselves, and the only way out is a hand-over.
    own = client.post(f"/auth/admin/users/{victim['id']}/revoke-admin", headers=_h(victim["token"]), json={"password": PASSWORD})
    assert own.status_code == 409
    assert _is_admin(db, victim["id"])


def test_deleting_a_workspace_admin_account_is_allowed_once_another_admin_exists(client, db, admin, victim):
    body = {"confirm_email": "root@example.com", "password": PASSWORD}
    assert client.post("/auth/me/delete", headers=_h(admin), json=body).status_code == 409

    _verify(db, victim["id"])
    client.post(f"/auth/admin/users/{victim['id']}/make-admin", headers=_h(admin), json={"password": PASSWORD})

    assert client.post("/auth/me/delete", headers=_h(admin), json=body).status_code == 204


# --- security notices for admin state changes (#2320) ---------------------------------------------------

@pytest.fixture()
def sent(monkeypatch):
    from unittest.mock import MagicMock

    mail = MagicMock()
    monkeypatch.setattr("src.services.security_notice.send_email", mail)
    monkeypatch.setattr("src.services.security_notice.is_configured", lambda: True)
    return mail


def _notices(sent):
    return [(call.args[0], call.args[1]) for call in sent.call_args_list]


def test_disabling_and_enabling_a_verified_account_are_announced_once(client, db, admin, victim, sent):
    _verify(db, victim["id"])

    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).status_code == 200
    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).status_code == 200
    assert client.post(f"/auth/admin/users/{victim['id']}/enable", headers=_h(admin)).status_code == 200
    assert client.post(f"/auth/admin/users/{victim['id']}/enable", headers=_h(admin)).status_code == 200

    assert _notices(sent) == [
        ("squat@example.com", "Your Clevis account was disabled"),
        ("squat@example.com", "Your Clevis account was enabled"),
    ]
    for call in sent.call_args_list:
        assert "IP address:" not in call.args[2]
        assert "Browser or app:" not in call.args[2]
        assert "change your password" not in call.args[2]


def test_no_notice_for_an_unverified_account_or_without_smtp(client, db, admin, victim, sent, monkeypatch):
    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).status_code == 200
    assert client.post(f"/auth/admin/users/{victim['id']}/enable", headers=_h(admin)).status_code == 200
    assert sent.call_count == 0

    _verify(db, victim["id"])
    monkeypatch.setattr("src.services.security_notice.is_configured", lambda: False)
    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).status_code == 200
    assert sent.call_count == 0


def test_a_failing_mail_server_does_not_break_disabling(client, db, admin, victim, sent):
    _verify(db, victim["id"])
    sent.side_effect = RuntimeError("smtp down")

    assert client.post(f"/auth/admin/users/{victim['id']}/disable", headers=_h(admin)).status_code == 200
    assert next(u for u in _users(client, admin) if u["id"] == victim["id"])["disabled"] is True


def test_granting_and_revoking_workspace_admin_are_announced_once(client, db, admin, victim, sent):
    _verify(db, victim["id"])
    url = f"/auth/admin/users/{victim['id']}/make-admin"

    assert client.post(url, headers=_h(admin), json={"password": PASSWORD}).status_code == 200
    assert client.post(url, headers=_h(admin), json={"password": PASSWORD}).status_code == 200
    revoke = f"/auth/admin/users/{victim['id']}/revoke-admin"
    assert client.post(revoke, headers=_h(admin), json={"password": PASSWORD}).status_code == 200

    assert _notices(sent) == [
        ("squat@example.com", "You are now a Clevis workspace admin"),
        ("squat@example.com", "Your Clevis workspace admin access was removed"),
    ]


def test_a_hand_over_announces_the_grant_and_the_removal(client, db, admin, victim, sent):
    _verify(db, victim["id"])

    resp = client.post(
        f"/auth/admin/users/{victim['id']}/make-admin", headers=_h(admin),
        json={"password": PASSWORD, "demote_self": True},
    )

    assert resp.status_code == 200
    assert _notices(sent) == [
        ("squat@example.com", "You are now a Clevis workspace admin"),
        ("root@example.com", "Your Clevis workspace admin access was removed"),
    ]
    grant_body = sent.call_args_list[0].args[2]            
    removal_body = sent.call_args_list[1].args[2]
    assert "IP address:" not in grant_body
    assert "Browser or app:" not in grant_body
    assert "IP address:" in removal_body
    assert "Browser or app:" in removal_body
    assert "If this was you" in removal_body


def test_the_list_shows_each_accounts_orgs_roles_and_two_factor_state(client, admin, victim, db):
    org = org_repo.ensure_tenant_linked(db, org_repo.get_or_create(db, github_login="listed-org"))
    set_tenant_session_context(db, org.tenant_id, victim["id"])
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=victim["id"], role="member", source="invite")
    db.get(User, victim["id"]).totp_enabled_at = datetime.now(timezone.utc)
    db.commit()

    rows = {u["email"]: u for u in _users(client, admin)}

    assert rows["squat@example.com"]["orgs"] == [{"org": "listed-org", "role": "member"}]
    assert rows["squat@example.com"]["two_factor"] is True
    assert rows["root@example.com"]["orgs"] == []
    assert rows["root@example.com"]["two_factor"] is False
