"""POST /orgs/{org}/scoring-preview (#1741): re-score the newest stored scan under a proposed policy, read-only."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import CheckWaiver, ScanResult, User, get_db
from src.repositories import org_membership_repo, org_repo, scan_results_repo
from src.routers.analytics import router as analytics_router

BP = "repository_default_branch_protection_enabled"
LICENSE = "repository_license_present"  # a hygiene check
IDENTITY = "organization_members_2fa_enabled"  # informational, but not a hygiene check


def _chk(cid, status, *, scored=True, informational=False, repos=None):
    value = {"repos": repos} if repos is not None else {}
    return {"id": cid, "status": status, "scored": scored, "informational": informational, "value": value}


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member"):
        u = User(email=f"{name}@sp.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    for u in users.values():
        db.refresh(u)
    acme = org_repo.get_or_create(db, github_login="acme-sp")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["member"].id, role="member")
    return {"users": users, "org": acme}


def _client(db, user):
    app = FastAPI()
    app.include_router(analytics_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _scan(db, org, checks, score, scored, failed):
    scan_results_repo.insert(db, owner=org.github_login, score=score, total_checks=scored, failed_checks=failed, checks=checks, tenant_id=org.tenant_id)
    db.commit()


def _preview(db, world, body):
    return _client(db, world["users"]["admin"]).post("/orgs/acme-sp/scoring-preview", json=body)


def test_no_scan_is_404(db, world):
    assert _preview(db, world, {}).status_code == 404


def test_only_admins_may_preview(db, world):
    assert _client(db, world["users"]["member"]).post("/orgs/acme-sp/scoring-preview", json={}).status_code == 403


def test_turning_hygiene_scoring_off_drops_informational_failures_exactly(db, world):
    checks = [_chk(BP, "pass"), _chk("organization_members_mfa_required", "pass"), _chk(LICENSE, "fail", informational=True)]
    _scan(db, world["org"], checks, score=67, scored=3, failed=1)
    db.execute(text("UPDATE orgs SET score_hygiene_checks = true WHERE github_login = 'acme-sp'"))
    db.commit()

    res = _preview(db, world, {"hygiene": "off"}).json()
    assert res["exact"] is True and res["reasons"] == []
    assert res["before"] == {"score": 67, "scored_checks": 3, "failed_checks": 1}
    assert res["after"] == {"score": 100, "scored_checks": 2, "failed_checks": 0}


def test_turning_hygiene_scoring_on_needs_the_hygiene_checks_to_be_in_the_scan(db, world):
    _scan(db, world["org"], [_chk(BP, "fail"), _chk(IDENTITY, "fail", scored=False, informational=True)], score=0, scored=1, failed=1)
    res = _preview(db, world, {"hygiene": "on"}).json()
    assert res["exact"] is False and res["after"] is None
    assert "hygiene" in res["reasons"][0]


def test_turning_hygiene_scoring_on_is_exact_when_the_scan_ran_those_checks(db, world):
    checks = [_chk(BP, "pass"), _chk(LICENSE, "fail", scored=False, informational=True)]
    _scan(db, world["org"], checks, score=100, scored=1, failed=0)
    res = _preview(db, world, {"hygiene": "on"}).json()
    assert res["exact"] is True
    assert res["after"] == {"score": 50, "scored_checks": 2, "failed_checks": 1}


def test_a_changed_exclusion_list_cannot_be_previewed_but_the_same_list_can(db, world):
    _scan(db, world["org"], [_chk(BP, "fail", repos=["x"])], score=0, scored=1, failed=1)
    changed = _preview(db, world, {"exclusions": {"patterns": ["legacy-*"]}}).json()
    assert changed["exact"] is False and changed["after"] is None and "exclusion" in changed["reasons"][0]
    same = _preview(db, world, {"exclusions": {"patterns": []}}).json()
    assert same["exact"] is True and same["after"]["score"] == 0


def test_a_waiver_created_after_the_scan_is_reflected(db, world):
    org = world["org"]
    _scan(db, org, [_chk(BP, "fail", repos=["api"]), _chk("repository_secret_scanning_enabled", "pass")], score=50, scored=2, failed=1)
    db.add(
        CheckWaiver(
            tenant_id=org.tenant_id, check_id=BP, repos=["api"], reason="legacy", owner="ops",
            expires_at=datetime.now(timezone.utc) + timedelta(days=10), created_by="admin@sp.com",
        )
    )
    db.commit()
    res = _preview(db, world, {}).json()
    assert res["exact"] is True
    assert res["before"]["score"] == 50
    assert res["after"] == {"score": 100, "scored_checks": 1, "failed_checks": 0}


def test_an_expired_waiver_baked_into_the_scan_is_not_kept(db, world):
    waived = {**_chk(BP, "fail", scored=False, repos=["api"]), "waived": {"until": "2020-01-01T00:00:00+00:00"}}
    _scan(db, world["org"], [waived, _chk("repository_secret_scanning_enabled", "pass")], score=100, scored=1, failed=0)
    res = _preview(db, world, {}).json()
    assert res["after"] == {"score": 50, "scored_checks": 2, "failed_checks": 1}


def test_previewing_changes_nothing(db, world):
    _scan(db, world["org"], [_chk(BP, "fail")], score=0, scored=1, failed=1)
    before = db.query(ScanResult).count()
    _preview(db, world, {"hygiene": "off", "exclusions": {"patterns": ["x"]}})
    db.refresh(world["org"])
    assert db.query(ScanResult).count() == before
    assert world["org"].score_hygiene_checks is None and not world["org"].scoring_excluded_repos


def test_an_exclusion_list_changed_after_the_scan_blocks_an_exact_preview(db, world):
    from src.core.db import AuditLog, set_session_tenant
    _scan(db, world["org"], [_chk(BP, "fail", repos=["x"])], score=0, scored=1, failed=1)
    later = datetime.now(timezone.utc) + timedelta(minutes=1)  # the test transaction's now() is frozen at its start
    set_session_tenant(db, world["org"].tenant_id)
    db.add(AuditLog(actor="a", action="scoring_exclusions.updated", target="acme-sp", tenant_id=world["org"].tenant_id, payload="{}", created_at=later))
    db.commit()
    for body in ({}, {"exclusions": {"patterns": ["legacy-*"]}}):
        out = _preview(db, world, body).json()
        assert out["exact"] is False and out["after"] is None
        assert any("changed after the latest scan" in r for r in out["reasons"])
