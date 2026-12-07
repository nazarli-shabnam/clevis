"""Tests for src.core.rbac's org-role dependency."""

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.core import rbac
from src.core.rbac import (
    OrgContext,
    assert_owner_matches_org,
    audit_tenant,
    audit_write_tenant,
    require_org_role,
    require_personal_tenant,
)
from src.repositories import audit_repo, org_membership_repo, org_repo, tenant_repo

_OUTSIDER = UserOut(id=99999, email="outsider@e.com", name=None, is_workspace_admin=False)


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


@pytest.fixture()
def rbac_app(db):
    app = FastAPI()

    @app.get("/orgs/{org_login}/member-only")
    def member_route(ctx=Depends(require_org_role(min_role="member"))):
        return {"org": ctx.org.github_login, "role": ctx.membership.role}

    @app.get("/orgs/{org_login}/admin-only")
    def admin_route(ctx=Depends(require_org_role(min_role="admin"))):
        return {"org": ctx.org.github_login, "role": ctx.membership.role}

    app.dependency_overrides[get_db] = lambda: db
    return app


@pytest.fixture()
def acme_org(db):
    admin = _make_user(db, "admin@e.com")
    member = _make_user(db, "member@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return org, admin, member


def _client(app, user):
    app.dependency_overrides[require_auth] = lambda: user
    return TestClient(app)


def test_member_route_allows_member(rbac_app, acme_org):
    _, _admin, member = acme_org
    resp = _client(rbac_app, member).get("/orgs/acme/member-only")
    assert resp.status_code == 200
    assert resp.json() == {"org": "acme", "role": "member"}


def test_member_route_allows_admin(rbac_app, acme_org):
    _, admin, _member = acme_org
    resp = _client(rbac_app, admin).get("/orgs/acme/member-only")
    assert resp.status_code == 200


def test_member_route_rejects_outsider(rbac_app, acme_org):
    resp = _client(rbac_app, _OUTSIDER).get("/orgs/acme/member-only")
    assert resp.status_code == 404


def test_admin_route_rejects_member(rbac_app, acme_org):
    _, _admin, member = acme_org
    resp = _client(rbac_app, member).get("/orgs/acme/admin-only")
    assert resp.status_code == 403


def test_admin_route_allows_admin(rbac_app, acme_org):
    _, admin, _member = acme_org
    resp = _client(rbac_app, admin).get("/orgs/acme/admin-only")
    assert resp.status_code == 200


def test_route_rejects_unknown_org(rbac_app, acme_org):
    _, admin, _member = acme_org
    resp = _client(rbac_app, admin).get("/orgs/does-not-exist/member-only")
    assert resp.status_code == 404


def test_route_requires_auth(rbac_app, acme_org):
    resp = TestClient(rbac_app).get("/orgs/acme/member-only")
    assert resp.status_code == 401


# ── assert_owner_matches_org ────────────────────────────────────────────────────

def test_assert_owner_matches_org_allows_exact_match(db):
    org = org_repo.get_or_create(db, github_login="acme")
    assert_owner_matches_org("acme", OrgContext(org=org, membership=None))


def test_assert_owner_matches_org_is_case_insensitive(db):
    # GitHub logins are case-insensitive (Acme and acme are the same account).
    org = org_repo.get_or_create(db, github_login="acme")
    assert_owner_matches_org("Acme", OrgContext(org=org, membership=None))
    assert_owner_matches_org("ACME", OrgContext(org=org, membership=None))


def test_assert_owner_matches_org_rejects_a_different_org(db):
    org = org_repo.get_or_create(db, github_login="acme")
    with pytest.raises(HTTPException) as exc_info:
        assert_owner_matches_org("widgets-inc", OrgContext(org=org, membership=None))
    assert exc_info.value.status_code == 403


# ── tenant-context session-variable wiring ─────────────────────────────────────────
#
# Asserts require_org_role's SET app.tenant_id / app.user_id side effect directly.

def _current_setting(db, name: str) -> str | None:
    value = db.execute(text("SELECT current_setting(:name, true)"), {"name": name}).scalar()
    return value or None


def test_require_org_role_sets_tenant_and_user_session_vars(db):
    org = org_repo.get_or_create(db, github_login="widgets")
    user = _make_user(db, "alice@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")

    dependency = require_org_role("member")
    ctx = dependency(org_login="widgets", db=db, user=user)

    assert ctx.org.id == org.id
    assert _current_setting(db, "app.tenant_id") == str(org.tenant_id)
    assert _current_setting(db, "app.user_id") == str(user.id)


def test_require_org_role_does_not_set_session_vars_when_it_refuses(db):
    org_repo.get_or_create(db, github_login="widgets")
    user = _make_user(db, "bob@example.com")  # no membership

    # Org creation's SET LOCAL app.tenant_id stays visible under the savepoint fixture (no real
    # COMMIT), so snapshot it and assert the dependency doesn't change it.
    baseline = _current_setting(db, "app.tenant_id")

    dependency = require_org_role("member")
    with pytest.raises(HTTPException) as exc_info:
        dependency(org_login="widgets", db=db, user=user)

    assert exc_info.value.status_code == 404
    assert _current_setting(db, "app.tenant_id") == baseline


def test_require_personal_tenant_sets_session_vars(db):
    user = _make_user(db, "carol@example.com")

    ctx = require_personal_tenant(db=db, user=user)

    assert ctx.tenant.kind == "personal"
    assert ctx.tenant.personal_user_id == user.id
    assert _current_setting(db, "app.tenant_id") == str(ctx.tenant.id)
    assert _current_setting(db, "app.user_id") == str(user.id)


def test_require_personal_tenant_is_idempotent(db):
    user = _make_user(db, "dave@example.com")

    first = require_personal_tenant(db=db, user=user)
    second = require_personal_tenant(db=db, user=user)

    assert second.tenant.id == first.tenant.id


def test_an_outsider_cannot_tell_a_connected_org_from_one_that_is_not_connected(rbac_app, acme_org):
    connected = _client(rbac_app, _OUTSIDER).get("/orgs/acme/member-only")
    unknown = _client(rbac_app, _OUTSIDER).get("/orgs/no-such-org/member-only")
    assert connected.status_code == unknown.status_code == 404
    assert connected.json()["detail"].replace("acme", "X") == unknown.json()["detail"].replace("no-such-org", "X")
def _audit_rows(db, tenant_id):
    """A tenant's audit rows, read under that tenant's context (audit_logs is row-level secured by tenant)."""
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    return audit_repo.list_for_tenant(db, tenant_id)


def test_a_members_write_audits_under_the_orgs_tenant_with_no_mirror(db):
    org = org_repo.get_or_create(db, github_login="widgets")
    user = _make_user(db, "member@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")

    assert audit_write_tenant(db, user.id, "widgets") == org.tenant_id
    assert _current_setting(db, "app.tenant_id") == str(org.tenant_id)
    assert audit_repo.OUTSIDER_MIRROR_KEY not in db.info


def test_an_outsiders_write_keeps_the_personal_tenant_and_only_the_audit_row_reaches_the_orgs_log(db):
    org = org_repo.get_or_create(db, github_login="widgets")
    user = _make_user(db, "outsider@example.com")
    personal = tenant_repo.ensure_personal_tenant(db, user.id).id

    # The id every caller uses for jobs, notifications and reads is the caller's own tenant...
    assert audit_write_tenant(db, user.id, "widgets") == personal == audit_tenant(db, user.id, "widgets")
    assert _current_setting(db, "app.tenant_id") == str(personal)

    # ...and the audit write is the only thing that also lands in the org's log, flagged.
    audit_repo.write(db, user.email, "issues.create", "widgets/api", {"title": "t"}, tenant_id=personal)
    # The mirrored insert did not leave the session on the org's tenant.
    assert _current_setting(db, "app.tenant_id") == str(personal)
    own, theirs = _audit_rows(db, personal), _audit_rows(db, org.tenant_id)
    assert [r.action for r in own] == ["issues.create"] and "outsider" not in own[0].payload
    assert [r.action for r in theirs] == ["issues.create"] and '"outsider": true' in theirs[0].payload


def test_an_audit_row_for_another_tenant_is_not_mirrored(db):
    org = org_repo.get_or_create(db, github_login="widgets")
    user = _make_user(db, "outsider2@example.com")
    personal = tenant_repo.ensure_personal_tenant(db, user.id).id
    audit_write_tenant(db, user.id, "widgets")
    audit_repo.write(db, "x", "something.else", "t", {}, tenant_id=org.tenant_id)
    assert [r.action for r in _audit_rows(db, org.tenant_id)] == ["something.else"]
    assert _audit_rows(db, personal) == []


def test_an_unconnected_owner_audits_under_the_personal_tenant_with_no_mirror(db):
    user = _make_user(db, "solo@example.com")
    assert audit_write_tenant(db, user.id, "not-a-clevis-org") == tenant_repo.ensure_personal_tenant(db, user.id).id
    assert audit_repo.OUTSIDER_MIRROR_KEY not in db.info


def test_an_outsider_cannot_flood_an_orgs_audit_log(db, monkeypatch):
    org_repo.get_or_create(db, github_login="widgets")
    user = _make_user(db, "spammer@example.com")
    monkeypatch.setattr(rbac, "_OUTSIDER_WRITES_PER_MINUTE", 2)
    audit_write_tenant(db, user.id, "widgets")
    audit_write_tenant(db, user.id, "widgets")
    with pytest.raises(HTTPException) as exc:
        audit_write_tenant(db, user.id, "widgets")
    assert exc.value.status_code == 429
