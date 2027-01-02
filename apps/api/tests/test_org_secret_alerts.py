"""Tests for the org-wide open secret-scanning alert list (admin only, from the ingested rows)."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import SecurityAlert, SecurityAlertSync, User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers.security import router as security_router

_USER = UserOut(id=1, email="org-secrets@example.com", name=None, is_workspace_admin=False)


def _client(db, user=_USER):
    app = FastAPI()
    app.include_router(security_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


@pytest.fixture()
def acme(db):
    db.add(User(id=_USER.id, email=_USER.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=_USER.id, role="admin")
    return org


def _secret(db, org, number, repo="acme/api", age=10, state="open", **details):
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    now = datetime.now(timezone.utc)
    db.add(
        SecurityAlert(
            tenant_id=org.tenant_id,
            repo=repo,
            kind="secret_scanning",
            number=number,
            state=state,
            severity=None,
            details=details or {"secret_type": "github_pat", "secret_type_display_name": "GitHub Personal Access Token"},
            created_at=now - timedelta(days=age),
            updated_at=now - timedelta(days=age),
        )
    )
    db.commit()


def _sync(db, org, repo="acme/api", kind="secret_scanning", days_ago=0):
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.add(
        SecurityAlertSync(
            tenant_id=org.tenant_id,
            repo=repo,
            kind=kind,
            synced_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
        )
    )
    db.commit()


def test_lists_open_secrets_oldest_first_with_metadata_only(db, acme):
    other = org_repo.get_or_create(db, github_login="other")
    _secret(db, acme, 3, age=1)
    _secret(db, acme, 1, age=30)
    _secret(db, acme, 2, age=7, state="resolved")  # no longer open
    _secret(db, other, 9, age=5)  # another tenant
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    resp = _client(db).get("/orgs/acme/security/secret-alerts")

    assert resp.status_code == 200
    body = resp.json()
    assert body["org"] == "acme"
    assert [a["number"] for a in body["alerts"]] == [1, 3]
    assert body["total"] == 2
    oldest = body["alerts"][0]
    assert oldest["repo"] == "acme/api"
    assert oldest["secret_type"] == "github_pat"
    assert oldest["secret_type_display"] == "GitHub Personal Access Token"
    assert oldest["age_days"] == 30
    assert oldest["url"] == "https://github.com/acme/api/security/secret-scanning/1"


def test_a_ghes_instance_links_to_its_own_web_host(db, acme, monkeypatch):
    from src.core.config import settings

    monkeypatch.setattr(settings, "github_api_base", "https://ghe.acme.com/api/v3")
    _secret(db, acme, 1)
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    body = _client(db).get("/orgs/acme/security/secret-alerts").json()

    assert body["alerts"][0]["url"] == "https://ghe.acme.com/acme/api/security/secret-scanning/1"


def test_a_member_gets_403(db, acme):
    member = UserOut(id=777101, email="member-secrets@example.com", name=None, is_workspace_admin=False)
    db.add(User(id=member.id, email=member.email, name=None, password_hash=None, is_workspace_admin=False))
    db.commit()
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=member.id, role="member")
    _secret(db, acme, 1)
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    assert _client(db, member).get("/orgs/acme/security/secret-alerts").status_code == 403


def test_a_stored_secret_literal_never_reaches_the_response(db, acme):
    # The worker stores only metadata (the backfill asks GitHub for hide_secret), but the endpoint must
    # stay metadata-only even if something else had put a literal in `details`.
    _secret(db, acme, 1, secret="ghp_live_literal", secret_type="github_pat")
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    resp = _client(db).get("/orgs/acme/security/secret-alerts")

    assert resp.status_code == 200
    assert "ghp_live_literal" not in resp.text
    assert set(resp.json()["alerts"][0]) == {
        "repo", "number", "secret_type", "secret_type_display", "created_at", "age_days", "url",
    }


def test_a_repo_with_no_sync_record_is_unknown_not_clean(db, acme):
    _secret(db, acme, 1, repo="acme/api")
    _secret(db, acme, 2, repo="acme/web")
    _sync(db, acme, repo="acme/api")
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    body = _client(db).get("/orgs/acme/security/secret-alerts").json()

    assert body["unsynced_repos"] == ["acme/web"]


def test_a_stale_or_another_kind_sync_does_not_count_as_synced(db, acme):
    _secret(db, acme, 1, repo="acme/api")
    _secret(db, acme, 2, repo="acme/web")
    _sync(db, acme, repo="acme/api", days_ago=31)  # past ALERT_SYNC_TTL
    _sync(db, acme, repo="acme/web", kind="dependabot")  # a different kind
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    body = _client(db).get("/orgs/acme/security/secret-alerts").json()

    assert body["unsynced_repos"] == ["acme/api", "acme/web"]


def test_paginates_oldest_first(db, acme):
    for number, age in [(1, 30), (2, 20), (3, 10)]:
        _secret(db, acme, number, age=age)
    db.execute(text(f"SET app.tenant_id = {int(acme.tenant_id)}"))

    body = _client(db).get("/orgs/acme/security/secret-alerts?limit=2&offset=2").json()

    assert [a["number"] for a in body["alerts"]] == [3]
    assert body["total"] == 3
