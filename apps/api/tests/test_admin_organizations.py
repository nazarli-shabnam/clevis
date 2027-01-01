"""Workspace organization inventory must include organizations outside the caller's memberships."""

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import GitHubInstallation, Org, ScanResult, User, WebhookDelivery, get_db, set_session_tenant
from src.repositories import org_repo, tenant_repo
from src.routers import admin_organizations

URL = "/admin/organizations"


def _client(db, admin=True):
    app = FastAPI()
    app.include_router(admin_organizations.router)
    app.dependency_overrides[get_db] = lambda: db
    if admin is not None:
        app.dependency_overrides[require_auth] = lambda: UserOut(
            id=999, email="operator@example.org", name=None, is_workspace_admin=admin
        )
    return TestClient(app)


def test_workspace_admin_only(db):
    assert _client(db, None).get(URL).status_code == 401
    assert _client(db, False).get(URL).status_code == 403
    assert _client(db).get(URL).json() == []


def test_inventory_includes_unowned_orgs_and_only_their_own_activity(db):
    disabled = User(email="disabled@example.org", disabled_at=datetime.now(timezone.utc))
    active = User(email="active@example.org")
    db.add_all([active, disabled, Org(github_login="unlinked")])
    db.commit()
    personal = tenant_repo.ensure_personal_tenant(db, active.id)
    org = org_repo.get_or_create(db, github_login="alpha")
    other = org_repo.get_or_create(db, github_login="Bravo")
    org_repo.get_or_create(db, github_login="empty")
    tenant_repo.get_or_create_membership(db, org.tenant_id, disabled.id, "admin")
    tenant_repo.get_or_create_membership(db, org.tenant_id, active.id, "member")
    tenant_repo.get_or_create_membership(db, other.tenant_id, active.id, "admin")
    set_session_tenant(db, org.tenant_id)
    db.add(GitHubInstallation(
        tenant_id=org.tenant_id, org_id=org.id, account_login="alpha", account_type="Organization",
        installation_id=123, auth_mode="app", token_ref="private",
    ))
    for day in (2, 1):
        db.add(ScanResult(
            tenant_id=org.tenant_id, owner="alpha", created_at=datetime(2026, 1, day, tzinfo=timezone.utc),
            score=90, total_checks=10, failed_checks=1, checks_json="[]",
        ))
        db.add(WebhookDelivery(
            tenant_id=org.tenant_id, delivery_id=str(day), event_type="push", payload=b"private",
            received_at=datetime(2026, 2, day, tzinfo=timezone.utc),
        ))
    db.commit()
    set_session_tenant(db, other.tenant_id)
    db.add(GitHubInstallation(
        tenant_id=other.tenant_id, org_id=other.id, account_login="Bravo", account_type="Organization",
        installation_id=None, auth_mode="pat", token_ref="private",
    ))
    db.commit()
    set_session_tenant(db, personal.id)
    response = _client(db).get(URL)
    assert response.status_code == 200, response.text
    assert db.info["tenant_id"] == personal.id
    assert db.scalar(text("SELECT current_setting('app.tenant_id')")) == str(personal.id)
    empty = dict(admin_count=0, member_count=0, has_enabled_admin=False, has_installation=False,
                 last_scan_at=None, last_webhook_at=None)
    assert response.json() == [
        dict(login="alpha", admin_count=1, member_count=1, has_enabled_admin=False, has_installation=True,
             last_scan_at="2026-01-02T00:00:00Z", last_webhook_at="2026-02-02T00:00:00Z"),
        {**empty, "login": "Bravo", "admin_count": 1, "has_enabled_admin": True},
        {**empty, "login": "empty"},
        {**empty, "login": "unlinked"},
    ]
