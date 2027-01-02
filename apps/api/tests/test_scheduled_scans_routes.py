"""Tests for GET/PUT /orgs/{org}/scheduled-scans and GET /orgs/{org}/analytics/changes."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import ScanResult, User, get_db
from src.repositories import installation_repo, org_membership_repo, org_repo, scan_results_repo
from src.routers.scheduled_scans import router

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member", "outsider"):
        u = User(email=f"{name}@e.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    for u in users.values():
        db.refresh(u)
    acme = org_repo.get_or_create(db, github_login="acme")
    globex = org_repo.get_or_create(db, github_login="globex")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["member"].id, role="member")
    org_membership_repo.get_or_create(db, org_id=globex.id, user_id=users["outsider"].id, role="admin")
    return {"users": users, "acme": acme, "globex": globex}


def _client(db, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    # Overriding require_auth skips its SET app.user_id side effect, which RLS (membership lookups) depends on.
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _scan(db, org, checks, score, age_days):
    scan_results_repo.insert(db, owner=org.github_login, score=score, total_checks=len(checks),
                             failed_checks=0, checks=checks, tenant_id=org.tenant_id)
    row = db.query(ScanResult).order_by(ScanResult.id.desc()).first()
    row.created_at = NOW - timedelta(days=age_days)
    db.commit()


def _check(cid, status, repos=None, title=None):
    c = {"id": cid, "title": title or cid.upper(), "severity": "high", "status": status, "scored": True}
    c["value"] = {"repos": repos} if repos else {}
    return c


# --- settings ----------------------------------------------------------------------------------------


def test_settings_default_follows_the_instance(db, world):
    with patch("src.services.scan_schedule.get_config", return_value="weekly"):
        body = _client(db, world["users"]["admin"]).get("/orgs/acme/scheduled-scans").json()
    assert body == {"enabled": None, "effective": True, "cadence": "weekly", "instance_cadence": "weekly"}


def test_admin_can_override_clear_it_and_each_change_is_audited(db, world):
    admin = _client(db, world["users"]["admin"])
    with patch("src.services.scan_schedule.get_config", return_value="off"):
        on = admin.put("/orgs/acme/scheduled-scans", json={"enabled": True}).json()
        assert on == {"enabled": True, "effective": True, "cadence": "weekly", "instance_cadence": "off"}
        same = admin.put("/orgs/acme/scheduled-scans", json={"enabled": True}).json()  # no change: no new audit row
        cleared = admin.put("/orgs/acme/scheduled-scans", json={"enabled": None}).json()
    assert same["enabled"] is True
    assert cleared == {"enabled": None, "effective": False, "cadence": None, "instance_cadence": "off"}
    from src.repositories import audit_repo

    rows = [r for r in audit_repo.list_for_tenant(db, world["acme"].tenant_id) if r.action == "scheduled_scans.updated"]
    assert len(rows) == 2


def test_only_org_admins_can_read_or_change_the_setting(db, world):
    # A member below admin is refused (403); an outsider gets the same 404 as an org that is not connected.
    for who, refused in (("member", 403), ("outsider", 404)):
        c = _client(db, world["users"][who])
        assert c.get("/orgs/acme/scheduled-scans").status_code == refused
        assert c.put("/orgs/acme/scheduled-scans", json={"enabled": True}).status_code == refused


# --- changes -----------------------------------------------------------------------------------------


def test_changes_with_no_scans_or_one_scan_has_no_previous(db, world):
    member = _client(db, world["users"]["member"])
    assert member.get("/orgs/acme/analytics/changes").json()["has_previous"] is False
    _scan(db, world["acme"], [_check("a", "pass")], 100, 1)
    body = member.get("/orgs/acme/analytics/changes").json()
    assert body["has_previous"] is False and body["score"] == 100


def test_changes_classifies_checks_and_lists_affected_repos(db, world):
    acme = world["acme"]
    _scan(db, acme, [_check("a", "pass"), _check("b", "fail", ["x"]), _check("c", "fail", ["y"]), _check("d", "pass")], 50, 2)
    _scan(db, acme, [_check("a", "fail", ["api", "web"]), _check("b", "pass"), _check("c", "fail", ["y", "z"]), _check("d", "pass")], 40, 1)
    body = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()
    assert body["has_previous"] and body["comparable"] is True
    assert (body["previous_score"], body["score"]) == (50, 40)
    got = {c["id"]: (c["change"], c["repos"]) for c in body["changes"]}
    assert got == {"a": ("newly_failing", ["api", "web"]), "b": ("newly_passing", []), "c": ("still_failing", ["y", "z"])}
    assert [c["change"] for c in body["changes"]] == ["newly_failing", "still_failing", "newly_passing"]  # worst first


def test_changes_date_the_current_failing_streak_and_skip_errored_scans(db, world):
    acme = world["acme"]
    _scan(db, acme, [_check("a", "fail"), _check("b", "fail"), _check("c", "pass")], 40, 50)
    _scan(db, acme, [_check("a", "pass"), _check("b", "fail"), _check("c", "pass")], 50, 40)
    _scan(db, acme, [_check("a", "fail"), _check("b", "error"), _check("c", "pass")], 45, 30)
    _scan(db, acme, [_check("a", "fail"), _check("b", "fail"), _check("c", "fail")], 30, 1)
    body = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()
    since = {c["id"]: c["failing_since"] for c in body["changes"]}
    # a: failing again since 30 days ago (it passed at 40); b: an error at 30 days does not end a streak that began
    # 50 days ago; c: began with the latest scan.
    assert since["a"].startswith((NOW - timedelta(days=30)).strftime("%Y-%m-%d"))
    assert since["b"].startswith((NOW - timedelta(days=50)).strftime("%Y-%m-%d"))
    assert since["c"].startswith((NOW - timedelta(days=1)).strftime("%Y-%m-%d"))
    assert not any(c["failing_since_capped"] for c in body["changes"])


def test_a_passing_check_has_no_failing_since(db, world):
    acme = world["acme"]
    _scan(db, acme, [_check("a", "fail")], 50, 2)
    _scan(db, acme, [_check("a", "pass")], 100, 1)
    change = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()["changes"][0]
    assert change["change"] == "newly_passing" and change["failing_since"] is None


def test_changes_skip_stored_check_elements_that_are_not_objects(db, world):
    acme = world["acme"]
    _scan(db, acme, ["junk", 3, None, _check("a", "pass")], 100, 2)
    _scan(db, acme, [["nested"], _check("a", "fail", ["api"]), "x"], 50, 1)
    resp = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes")
    assert resp.status_code == 200
    assert {c["id"]: c["change"] for c in resp.json()["changes"]} == {"a": "newly_failing"}


def test_a_waived_failing_check_is_not_listed_as_a_change(db, world):
    acme = world["acme"]
    _scan(db, acme, [_check("a", "pass"), _check("b", "pass")], 100, 2)
    waived = {**_check("a", "fail", ["legacy"]), "scored": False, "waived": {"until": "2030-01-01T00:00:00+00:00"}}
    _scan(db, acme, [waived, _check("b", "fail", ["web"])], 50, 1)
    body = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()
    assert {c["id"]: c["change"] for c in body["changes"]} == {"b": "newly_failing"}


def test_changes_flags_scans_that_are_not_comparable(db, world):
    acme = world["acme"]
    _scan(db, acme, [_check("a", "pass")], 100, 2)
    _scan(db, acme, [_check("a", "error")], 0, 1)  # an errored check is not a real regression
    body = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()
    assert body["comparable"] is False


def test_changes_are_tenant_scoped_and_need_membership(db, world):
    _scan(db, world["globex"], [_check("a", "pass")], 90, 2)
    _scan(db, world["globex"], [_check("a", "fail")], 10, 1)
    assert _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()["has_previous"] is False
    assert _client(db, world["users"]["member"]).get("/orgs/globex/analytics/changes").status_code == 404


def test_an_earlier_transient_error_that_now_passes_is_not_reported_as_fixed(db, world):
    acme = world["acme"]
    _scan(db, acme, [_check("a", "error"), _check("b", "fail")], 50, 2)
    _scan(db, acme, [_check("a", "pass"), _check("b", "pass")], 100, 1)
    body = _client(db, world["users"]["member"]).get("/orgs/acme/analytics/changes").json()
    assert {c["id"]: c["change"] for c in body["changes"]} == {"b": "newly_passing"}


# --- status (#1737) ----------------------------------------------------------------------------------


def _audit(db, org, action, age, payload=None):
    from src.core.db import AuditLog
    import json
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    db.add(AuditLog(actor="system:scheduled_scan", action=action, target=org.github_login, tenant_id=org.tenant_id,
                    payload=json.dumps(payload or {}), created_at=NOW - age))
    db.commit()


def _install(db, org):
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))  # the insert policy checks the row's tenant
    installation_repo.upsert(db, "acme", "Organization", "app", installation_id=4242, org_id=org.id)


def _status(db, world):
    return _client(db, world["users"]["admin"]).get("/orgs/acme/scheduled-scans/status").json()


def test_status_is_off_when_nothing_is_scheduled(db, world):
    with patch("src.services.scan_schedule.get_config", return_value="off"):
        assert _status(db, world)["state"] == "off"


def test_status_says_when_there_is_no_installation_to_scan_with(db, world):
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        assert _status(db, world)["state"] == "no_installation"


def test_status_has_no_due_time_while_the_installation_is_suspended(db, world):
    _install(db, world["acme"])
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        installation_repo.set_suspended(db, 4242, NOW, actor="github")
        paused = _status(db, world)
        assert paused["state"] == "no_installation" and paused["next_due_at"] is None

        installation_repo.set_suspended(db, 4242, None, actor="github")
        resumed = _status(db, world)
        assert resumed["state"] == "scheduled" and resumed["next_due_at"] is not None


def test_status_reports_the_next_due_time_from_the_last_scan(db, world):
    _install(db, world["acme"])
    _scan(db, world["acme"], [_check("a", "pass")], 100, age_days=0.5)
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        body = _status(db, world)
    assert body["state"] == "scheduled" and body["cadence"] == "daily" and body["last_failure_at"] is None
    due = datetime.fromisoformat(body["next_due_at"])
    assert timedelta(hours=10) < due - NOW < timedelta(hours=12)


def test_status_shows_a_failure_and_the_retry_delay(db, world):
    _install(db, world["acme"])
    _audit(db, world["acme"], "scan.scheduled_failed", timedelta(hours=1), {"error": "X", "reason": "GitHub said no"})
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        body = _status(db, world)
    assert body["state"] == "retrying" and body["last_failure_reason"] == "GitHub said no"
    assert timedelta(hours=4) < datetime.fromisoformat(body["next_due_at"]) - NOW < timedelta(hours=6)


def test_status_is_not_running_once_the_start_has_failed(db, world):
    _install(db, world["acme"])
    _audit(db, world["acme"], "scan.scheduled_started", timedelta(minutes=10))
    _audit(db, world["acme"], "scan.scheduled_failed", timedelta(minutes=5), {"error": "X", "reason": "boom"})
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        body = _status(db, world)
    assert body["state"] == "retrying" and body["next_due_at"] is not None


def test_status_is_scheduled_not_retrying_after_a_later_manual_scan(db, world):
    _install(db, world["acme"])
    _audit(db, world["acme"], "scan.scheduled_failed", timedelta(hours=2), {"error": "X", "reason": "boom"})
    _scan(db, world["acme"], [_check("a", "pass")], 100, age_days=1 / 24)
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        body = _status(db, world)
    assert body["state"] == "scheduled" and body["last_failure_reason"] == "boom"
    assert datetime.fromisoformat(body["next_due_at"]) - NOW > timedelta(hours=12)


def test_status_survives_a_failure_recorded_before_reasons_were_kept(db, world):
    _install(db, world["acme"])
    _audit(db, world["acme"], "scan.scheduled_failed", timedelta(hours=20), {"error": "X"})
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        body = _status(db, world)
    assert body["state"] == "scheduled" and body["last_failure_reason"] is None


def test_status_shows_a_scan_in_progress_and_is_admin_only(db, world):
    _install(db, world["acme"])
    _audit(db, world["acme"], "scan.scheduled_started", timedelta(minutes=5))
    with patch("src.services.scan_schedule.get_config", return_value="daily"):
        assert _status(db, world)["state"] == "running"
        assert _client(db, world["users"]["member"]).get("/orgs/acme/scheduled-scans/status").status_code == 403
