"""Tests for GET/POST /orgs/{org}/notifications (derived feed + per-user read marker)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, Job, ScanResult, SecurityAlert, User, get_db
from src.repositories import audit_repo, automation_settings_repo, installation_repo, job_repo, org_membership_repo, org_repo, scan_results_repo
from src.routers.org_notifications import router

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member", "other_admin"):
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
    org_membership_repo.get_or_create(db, org_id=globex.id, user_id=users["other_admin"].id, role="admin")
    return {"users": users, "acme": acme, "globex": globex}


def _client(db, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user.id, email=user.email, name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    # Overriding require_auth skips its SET app.user_id side effect, which RLS (membership lookups) depends on.
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _alert(db, tenant_id, *, number, severity="critical", state="open", kind="dependabot", when=None, repo="acme/api", ingested=None):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    db.execute(
        text(
            "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, severity, details, created_at, updated_at, ingested_at) "
            "VALUES (:t, :repo, :kind, :n, :state, :sev, :d, :at, :at, :ing)"
        ),
        {"t": tenant_id, "repo": repo, "kind": kind, "n": number, "state": state, "sev": severity,
         "d": json.dumps({"action": "created", "security_advisory": {"summary": "RCE in lib"}}), "at": when or NOW, "ing": ingested or when or NOW},
    )
    db.commit()


def _scan(db, tenant_id, score, *, age_days=0, checks=None):
    checks = checks if checks is not None else [{"id": "a", "status": "pass", "scored": True}]
    scan_results_repo.insert(db, owner="acme", score=score, total_checks=10, failed_checks=10 - score // 10,
                             checks=checks, tenant_id=tenant_id)
    row = db.query(ScanResult).order_by(ScanResult.id.desc()).first()
    row.created_at = NOW - timedelta(days=age_days)
    db.commit()


def _failed_job(db, tenant_id, *, age_days=0, result="boom"):
    jid = job_repo.enqueue(db, "github.backfill_repo_events", {"x": 1}, tenant_id=tenant_id)
    db.query(Job).filter(Job.id == jid).update({"status": "failed", "result": result, "updated_at": NOW - timedelta(days=age_days)})
    db.commit()
    return jid


def _kinds(resp):
    return sorted(i["kind"] for i in resp.json()["items"])


def test_members_see_alerts_and_score_drops_but_not_admin_only_items(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1)
    _scan(db, t, 90, age_days=2)
    _scan(db, t, 70, age_days=1)
    _failed_job(db, t)

    member = _client(db, world["users"]["member"]).get("/orgs/acme/notifications")
    admin = _client(db, world["users"]["admin"]).get("/orgs/acme/notifications")

    assert _kinds(member) == ["critical_alert", "score_drop"]
    assert _kinds(admin) == ["critical_alert", "job_failed", "score_drop"]
    assert member.json()["unread_count"] == 2
    drop = next(i for i in member.json()["items"] if i["kind"] == "score_drop")
    assert drop["title"] == "Security score dropped from 90 to 70"


def test_items_link_to_the_specific_scan_job_and_waiver(db, world):
    from src.core.db import CheckWaiver, ScanResult

    t = world["acme"].tenant_id
    _scan(db, t, 90, age_days=2)
    _scan(db, t, 70, age_days=1)
    older, newer = [r.id for r in db.query(ScanResult).order_by(ScanResult.created_at).all()]
    job = _failed_job(db, t)
    waiver = CheckWaiver(
        tenant_id=t, check_id="repository_license_present", repos=None, reason="legacy", owner="platform",
        expires_at=NOW - timedelta(hours=1), created_by="a@e.com",
    )
    db.add(waiver)
    db.commit()

    items = {i["kind"]: i["href"] for i in _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()["items"]}

    assert items["score_drop"] == f"/security?scan={newer}&owner=acme&compare={older}"
    assert items["job_failed"] == f"/settings/org/acme/activity?job={job}"
    assert items["waiver_expired"] == f"/settings/org/acme/members?waiver={waiver.id}"


def test_only_new_open_critical_dependabot_and_code_scanning_alerts_count(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, severity="high")
    _alert(db, t, number=2, state="fixed")
    _alert(db, t, number=3, kind="code_scanning")
    _alert(db, t, number=4, when=NOW - timedelta(days=30))
    _alert(db, t, number=5)
    resp = _client(db, world["users"]["member"]).get("/orgs/acme/notifications")
    items = resp.json()["items"]
    assert sorted(i["title"] for i in items) == [
        "New critical Code scanning alert in acme/api",
        "New critical Dependabot alert in acme/api",
    ]
    # The seeded rows carry only a Dependabot advisory, so the code-scanning item has no rule description.
    assert sorted(i["detail"] for i in items) == ["", "RCE in lib"]
    # The code-scanning item opens the code-scanning burn-down: the page defaults to Dependabot without `kind`.
    assert {i["title"]: i["href"] for i in items} == {
        "New critical Code scanning alert in acme/api": "/security/burndown?repo=acme%2Fapi&kind=code_scanning",
        "New critical Dependabot alert in acme/api": "/security/burndown?repo=acme%2Fapi",
    }


def test_open_secret_alert_shows_to_org_admins_only_until_resolved_muted_or_snoozed(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, kind="secret_scanning", severity=None)
    admin = _client(db, world["users"]["admin"])
    feed = admin.get("/orgs/acme/notifications").json()
    assert [(i["kind"], i["title"], i["href"]) for i in feed["items"]] == [
        ("critical_alert", "New secret-scanning alert in acme/api", "/security?secrets=acme%2Fapi")
    ]
    assert feed["unread_count"] == 1
    # The row limit must not lose it from the unread count.
    _alert(db, t, number=2, kind="secret_scanning", severity=None)
    assert admin.get("/orgs/acme/notifications?limit=1").json()["unread_count"] == 2

    admin.put("/orgs/acme/notifications/snoozes", json={"scope": "repo", "target": "acme/api", "days": 1})
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0
    admin.delete("/orgs/acme/notifications/snoozes?scope=repo&target=acme/api")
    admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["critical_alert"]})
    assert admin.get("/orgs/acme/notifications").json()["items"] == []
    admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": []})

    member = _client(db, world["users"]["member"]).get("/orgs/acme/notifications").json()
    assert (member["items"], member["unread_count"]) == ([], 0)
    hidden = feed["items"][0]["id"]
    assert _client(db, world["users"]["member"]).post(f"/orgs/acme/notifications/{hidden}/dismiss").status_code == 404

    db.execute(text("UPDATE security_alerts SET state = 'resolved' WHERE tenant_id = :t"), {"t": t})
    db.commit()
    assert _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()["items"] == []


def test_score_changes_that_are_not_real_drops_are_ignored(db, world):
    t = world["acme"].tenant_id
    _scan(db, t, 60, age_days=4)
    _scan(db, t, 80, age_days=3)  # improvement
    _scan(db, t, 50, age_days=2, checks=[{"id": "a", "status": "error"}])  # errored check: not comparable
    _scan(db, t, 40, age_days=1, checks=[{"id": "b", "status": "fail", "scored": True}])  # different scored set
    resp = _client(db, world["users"]["member"]).get("/orgs/acme/notifications")
    assert _kinds(resp) == []


def test_failed_jobs_are_tenant_scoped_recent_and_hide_nothing_sensitive(db, world):
    t = world["acme"].tenant_id
    mine = _failed_job(db, t)
    _failed_job(db, world["globex"].tenant_id)
    _failed_job(db, t, age_days=30)
    items = _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()["items"]
    assert [i["id"] for i in items] == [f"job_failed:{mine}"]
    assert set(items[0]) == {"id", "kind", "at", "title", "detail", "href", "read"}


def test_permission_drift_shows_for_admins_when_automations_are_blocked(db, world):
    db.execute(text(f"SET app.tenant_id = {world['acme'].tenant_id}"))  # RLS: the row's tenant must be the session's
    inst = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=world["acme"].id
    )
    inst.granted_permissions = {"metadata": "read"}
    inst.permissions_synced_at = NOW
    inst.permissions_changed_at = NOW
    db.commit()
    admin = _client(db, world["users"]["admin"]).get("/orgs/acme/notifications")
    member = _client(db, world["users"]["member"]).get("/orgs/acme/notifications")
    assert _kinds(admin) == ["permission_drift"]
    assert _kinds(member) == []


def test_unchanged_permissions_resync_does_not_reflag_drift_as_unread(db, world):
    db.execute(text(f"SET app.tenant_id = {world['acme'].tenant_id}"))
    inst = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=world["acme"].id
    )
    inst.granted_permissions = {"metadata": "read"}
    inst.permissions_synced_at = inst.permissions_changed_at = NOW - timedelta(hours=2)
    db.commit()
    admin = _client(db, world["users"]["admin"])
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 1
    admin.post("/orgs/acme/notifications/read")

    _, changed = installation_repo.update_permissions(db, installation_id=7, permissions={"metadata": "read"})
    assert changed is False
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0

    # A real change of the granted permissions is new again.
    _, changed = installation_repo.update_permissions(db, installation_id=7, permissions={"metadata": "read", "issues": "read"})
    assert changed is True
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 1


def test_alert_ingested_after_the_read_marker_is_unread_even_if_github_created_it_earlier(db, world):
    t = world["acme"].tenant_id
    admin = _client(db, world["users"]["admin"])
    admin.post("/orgs/acme/notifications/read")
    # GitHub opened the alert 3 days ago, but a delayed webhook / backfill only stored it just now.
    _alert(db, t, number=1, when=NOW - timedelta(days=3), ingested=datetime.now(timezone.utc) + timedelta(seconds=5))
    feed = admin.get("/orgs/acme/notifications").json()
    assert feed["unread_count"] == 1
    assert feed["items"][0]["read"] is False


def test_mark_read_is_per_user_and_per_org(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW - timedelta(minutes=5))
    admin, member = _client(db, world["users"]["admin"]), _client(db, world["users"]["member"])

    assert admin.post("/orgs/acme/notifications/read").status_code == 204

    after = admin.get("/orgs/acme/notifications").json()
    assert after["unread_count"] == 0 and after["items"][0]["read"] is True and after["last_read_at"] is not None
    assert member.get("/orgs/acme/notifications").json()["unread_count"] == 1  # another user's marker is untouched

    _alert(db, t, number=2, when=datetime.now(timezone.utc) + timedelta(minutes=5))  # newer than the marker
    again = admin.get("/orgs/acme/notifications").json()
    assert again["unread_count"] == 1


def test_mark_read_up_to_leaves_later_items_unread_and_is_clamped_to_now(db, world):
    t = world["acme"].tenant_id
    seen = NOW - timedelta(minutes=10)
    _alert(db, t, number=1, when=seen)
    _alert(db, t, number=2, when=NOW - timedelta(minutes=1))  # arrived after the feed was loaded
    admin = _client(db, world["users"]["admin"])

    assert admin.post("/orgs/acme/notifications/read", json={"up_to": seen.isoformat()}).status_code == 204
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 1

    far_future = (NOW + timedelta(days=365)).isoformat()
    assert admin.post("/orgs/acme/notifications/read", json={"up_to": far_future}).status_code == 204
    marker = admin.get("/orgs/acme/notifications").json()["last_read_at"]
    assert datetime.fromisoformat(marker) <= datetime.now(timezone.utc)


def test_unread_count_is_not_cut_off_by_the_item_limit(db, world):
    t = world["acme"].tenant_id
    for n in range(40):
        _alert(db, t, number=n)
    for n in range(40):
        _failed_job(db, t)
    feed = _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()
    assert len(feed["items"]) == 50
    assert feed["unread_count"] == 80


def test_unread_count_includes_rows_past_the_per_source_limit(db, world):
    t = world["acme"].tenant_id
    for n in range(45):
        _alert(db, t, number=n)
    for _ in range(45):
        _failed_job(db, t)
    admin = _client(db, world["users"]["admin"])
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 90
    # A member cannot see jobs, so they are not counted for them either.
    assert _client(db, world["users"]["member"]).get("/orgs/acme/notifications").json()["unread_count"] == 45
    admin.post("/orgs/acme/notifications/read")
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0


def test_the_read_marker_only_moves_forward(db, world):
    from src.repositories import notification_read_repo as repo

    t, uid = world["acme"].tenant_id, world["users"]["admin"].id
    db.execute(text(f"SET app.tenant_id = {t}"))
    repo.mark_read(db, uid, t, NOW)
    repo.mark_read(db, uid, t, NOW - timedelta(hours=1))
    assert repo.get_last_read(db, uid, t) == NOW


def test_muted_kinds_leave_the_feed_and_the_unread_count_for_that_user_only(db, world):
    t = world["acme"].tenant_id
    for n in range(45):  # past the per-source limit, so the beyond-limit count is exercised too
        _alert(db, t, number=n)
    _scan(db, t, 90, age_days=2)
    _scan(db, t, 70, age_days=1)
    for _ in range(3):
        _failed_job(db, t)
    admin, member = _client(db, world["users"]["admin"]), _client(db, world["users"]["member"])
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 45 + 1 + 3

    resp = admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["critical_alert", "job_failed"]})
    assert resp.status_code == 200 and resp.json() == {"muted_kinds": ["critical_alert", "job_failed"]}

    feed = admin.get("/orgs/acme/notifications").json()
    assert {i["kind"] for i in feed["items"]} == {"score_drop"}
    assert feed["unread_count"] == 1  # the badge agrees with the list, including the rows past the limit
    # Another user's view is untouched.
    assert member.get("/orgs/acme/notifications").json()["unread_count"] == 45 + 1


def test_preferences_default_to_nothing_muted_and_can_be_cleared(db, world):
    admin = _client(db, world["users"]["admin"])
    assert admin.get("/orgs/acme/notifications/preferences").json() == {"muted_kinds": []}
    admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["score_drop", "score_drop"]})
    assert admin.get("/orgs/acme/notifications/preferences").json() == {"muted_kinds": ["score_drop"]}
    admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": []})
    assert admin.get("/orgs/acme/notifications/preferences").json() == {"muted_kinds": []}


def test_preferences_are_per_org_and_reject_unknown_kinds_and_outsiders(db, world):
    admin = _client(db, world["users"]["admin"])
    assert admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["nope"]}).status_code == 422
    admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["score_drop"]})
    other = _client(db, world["users"]["other_admin"])
    assert other.get("/orgs/globex/notifications/preferences").json() == {"muted_kinds": []}
    assert other.get("/orgs/acme/notifications/preferences").status_code in (403, 404)
    assert other.put("/orgs/acme/notifications/preferences", json={"muted_kinds": []}).status_code in (403, 404)


def test_access_is_limited_to_org_members(db, world):
    assert _client(db, world["users"]["other_admin"]).get("/orgs/acme/notifications").status_code == 404
    assert _client(db, world["users"]["other_admin"]).post("/orgs/acme/notifications/read").status_code == 404
    assert _client(db, world["users"]["member"]).get("/orgs/nosuch/notifications").status_code == 404


def test_requires_auth(db):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    assert TestClient(app).get("/orgs/acme/notifications").status_code == 401


# ── per-item dismissal and the wider window ──────────────────────────────────────────────────────────


def _ids(feed):
    return [i["id"] for i in feed["items"]]


def test_dismissing_one_item_marks_only_it_read_and_leaves_the_cursor_alone(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW - timedelta(minutes=5))
    _alert(db, t, number=2, when=NOW - timedelta(minutes=4))
    admin, member = _client(db, world["users"]["admin"]), _client(db, world["users"]["member"])
    first, second = admin.get("/orgs/acme/notifications").json()["items"][::-1]

    assert admin.post(f"/orgs/acme/notifications/{first['id']}/dismiss").status_code == 204

    feed = admin.get("/orgs/acme/notifications").json()
    by_id = {i["id"]: i for i in feed["items"]}
    assert by_id[first["id"]]["read"] is True and by_id[second["id"]]["read"] is False
    assert feed["unread_count"] == 1
    assert feed["last_read_at"] is None  # "Mark all read" is a different action
    # It is this user's mark only.
    assert member.get("/orgs/acme/notifications").json()["unread_count"] == 2


def test_marking_a_kind_read_dismisses_only_that_kinds_unread_items_for_the_caller(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW - timedelta(minutes=5))
    _alert(db, t, number=2, when=NOW - timedelta(minutes=4))
    _failed_job(db, t)
    admin, member = _client(db, world["users"]["admin"]), _client(db, world["users"]["member"])

    assert admin.post("/orgs/acme/notifications/read-kind", json={"kind": "critical_alert"}).status_code == 204

    feed = admin.get("/orgs/acme/notifications").json()
    assert {i["kind"]: i["read"] for i in feed["items"]} == {"critical_alert": True, "job_failed": False}
    assert feed["unread_count"] == 1
    assert feed["last_read_at"] is None  # the read-up-to marker is a different action
    assert member.get("/orgs/acme/notifications").json()["unread_count"] == 2  # this user's mark only
    # Repeating it, or naming a kind with nothing unread, is harmless.
    assert admin.post("/orgs/acme/notifications/read-kind", json={"kind": "critical_alert"}).status_code == 204
    assert admin.post("/orgs/acme/notifications/read-kind", json={"kind": "score_drop"}).status_code == 204


def test_marking_a_kind_read_covers_more_items_than_one_feed_page(db, world):
    from unittest.mock import patch

    from src.routers import org_notifications

    t = world["acme"].tenant_id
    for n in range(5):
        _alert(db, t, number=n, when=NOW - timedelta(minutes=n + 1))
    admin = _client(db, world["users"]["admin"])

    with patch.object(org_notifications, "MAX_LIMIT", 2):
        assert admin.post("/orgs/acme/notifications/read-kind", json={"kind": "critical_alert"}).status_code == 204

    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0


def test_marking_a_kind_read_rejects_an_unknown_kind_and_non_members(db, world):
    assert _client(db, world["users"]["admin"]).post("/orgs/acme/notifications/read-kind", json={"kind": "nope"}).status_code == 422
    other = _client(db, world["users"]["other_admin"])
    assert other.post("/orgs/acme/notifications/read-kind", json={"kind": "critical_alert"}).status_code in (403, 404)


def test_dismissing_is_idempotent_and_does_not_hide_the_item(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW - timedelta(minutes=5))
    admin = _client(db, world["users"]["admin"])
    item_id = admin.get("/orgs/acme/notifications").json()["items"][0]["id"]

    assert admin.post(f"/orgs/acme/notifications/{item_id}/dismiss").status_code == 204
    assert admin.post(f"/orgs/acme/notifications/{item_id}/dismiss").status_code == 204

    feed = admin.get("/orgs/acme/notifications").json()
    assert _ids(feed) == [item_id] and feed["unread_count"] == 0


def test_a_dismissed_item_past_the_per_source_limit_does_not_hide_unread_ones(db, world):
    t = world["acme"].tenant_id
    for n in range(45):
        _alert(db, t, number=n, when=NOW - timedelta(minutes=n + 1))
    admin = _client(db, world["users"]["admin"])
    newest = admin.get("/orgs/acme/notifications").json()["items"][0]["id"]

    admin.post(f"/orgs/acme/notifications/{newest}/dismiss")

    # 44 unread: 39 still listed + 5 the per-source limit cut; the dismissed one is not mistaken for a cut row.
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 44


def test_a_dismissed_item_pushed_out_of_the_feed_by_newer_ones_is_not_counted_unread(db, world):
    t = world["acme"].tenant_id
    for n in range(45):
        _alert(db, t, number=n, when=NOW - timedelta(minutes=n + 100))
    admin = _client(db, world["users"]["admin"])
    newest = admin.get("/orgs/acme/notifications").json()["items"][0]["id"]
    admin.post(f"/orgs/acme/notifications/{newest}/dismiss")
    for n in range(100, 150):  # 50 alerts newer than everything above
        _alert(db, t, number=n, when=NOW - timedelta(minutes=n - 99))

    feed = admin.get("/orgs/acme/notifications").json()

    assert newest not in _ids(feed)  # cut by the bell's 50-item cap
    assert feed["unread_count"] == 94  # 95 alerts, one dismissed


def test_a_dismissed_item_the_bells_limit_cut_is_not_counted_unread(db, world):
    t = world["acme"].tenant_id
    for n in range(55):
        _alert(db, t, number=n, when=NOW - timedelta(minutes=n + 1))
    admin = _client(db, world["users"]["admin"])
    oldest = admin.get("/orgs/acme/notifications?limit=200").json()["items"][-1]["id"]

    admin.post(f"/orgs/acme/notifications/{oldest}/dismiss")

    # The bell lists the newest 50 and the oldest (dismissed) is one of the 5 it cuts: 54 unread, not 55.
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 54


def test_a_permission_drift_that_changes_again_after_a_dismissal_is_unread_again(db, world):
    db.execute(text(f"SET app.tenant_id = {world['acme'].tenant_id}"))
    inst = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=world["acme"].id
    )
    inst.granted_permissions = {"metadata": "read"}
    inst.permissions_synced_at = inst.permissions_changed_at = NOW - timedelta(days=2)
    db.commit()
    admin = _client(db, world["users"]["admin"])
    item_id = admin.get("/orgs/acme/notifications").json()["items"][0]["id"]
    admin.post(f"/orgs/acme/notifications/{item_id}/dismiss")
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0

    inst.permissions_synced_at = inst.permissions_changed_at = datetime.now(timezone.utc) + timedelta(seconds=5)
    db.commit()

    feed = admin.get("/orgs/acme/notifications").json()
    assert feed["items"][0]["read"] is False and feed["unread_count"] == 1


def test_dismiss_rejects_items_that_do_not_exist_or_the_caller_cannot_see(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW)
    job = _failed_job(db, t)
    admin = _client(db, world["users"]["admin"])
    member = _client(db, world["users"]["member"])

    assert admin.post("/orgs/acme/notifications/critical_alert:999999/dismiss").status_code == 404
    assert admin.post("/orgs/acme/notifications/critical_alert:99999999999/dismiss").status_code == 404
    assert member.post(f"/orgs/acme/notifications/job_failed:{job}/dismiss").status_code == 404  # admin-only kind
    assert admin.post(f"/orgs/acme/notifications/job_failed:{job}/dismiss").status_code == 204


def test_sla_breach_can_be_dismissed_by_members_but_only_for_real_sla_tracked_alerts(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW - timedelta(days=10))  # critical, past the 7-day SLA
    _alert(db, t, number=2, kind="code_scanning", when=NOW - timedelta(days=10))  # code scanning has its own 7-day SLA
    _alert(db, t, number=3, kind="secret_scanning", when=NOW - timedelta(days=10))  # no SLA for secret scanning
    member = _client(db, world["users"]["member"])
    admin = _client(db, world["users"]["admin"])
    sla = [i["id"] for i in member.get("/orgs/acme/notifications").json()["items"] if i["kind"] == "sla_breach"]
    assert len(sla) == 2

    assert member.post(f"/orgs/acme/notifications/{sla[0]}/dismiss").status_code == 204
    assert admin.post(f"/orgs/acme/notifications/{sla[0]}/dismiss").status_code == 204
    assert admin.post("/orgs/acme/notifications/sla_breach:999999/dismiss").status_code == 404
    # No waiver row shares the id, and a secret-scanning alert is not an SLA item.
    other = db.query(SecurityAlert.id).filter(SecurityAlert.kind == "secret_scanning").scalar()
    assert admin.post(f"/orgs/acme/notifications/sla_breach:{other}/dismiss").status_code == 404
    assert member.post("/orgs/acme/notifications/waiver_expired:1/dismiss").status_code == 404


def test_dismissing_a_drift_again_after_it_changed_marks_it_read_again(db, world, monkeypatch):
    # The dismissal time is the app's clock, so drive it explicitly instead of sleeping between the three instants.
    clock = {"now": NOW - timedelta(days=1)}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr("src.repositories.notification_dismissal_repo.datetime", _Clock)
    db.execute(text(f"SET app.tenant_id = {world['acme'].tenant_id}"))
    inst = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=world["acme"].id
    )
    inst.granted_permissions = {"metadata": "read"}
    inst.permissions_synced_at = inst.permissions_changed_at = NOW - timedelta(days=2)
    db.commit()
    admin = _client(db, world["users"]["admin"])
    item_id = admin.get("/orgs/acme/notifications").json()["items"][0]["id"]
    admin.post(f"/orgs/acme/notifications/{item_id}/dismiss")
    inst.permissions_synced_at = inst.permissions_changed_at = NOW - timedelta(hours=12)
    db.commit()
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 1

    clock["now"] = NOW - timedelta(hours=1)
    admin.post(f"/orgs/acme/notifications/{item_id}/dismiss")

    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0


def test_dismiss_rejects_ids_the_feed_cannot_produce_and_outsiders(db, world):
    admin = _client(db, world["users"]["admin"])
    for bad in ("nonsense", "critical_alert:abc", "critical_alert:1;drop", "other_kind:1"):
        assert admin.post(f"/orgs/acme/notifications/{bad}/dismiss").status_code == 422
    # A member of another org cannot write into this org's scope.
    assert _client(db, world["users"]["other_admin"]).post("/orgs/acme/notifications/critical_alert:1/dismiss").status_code in (403, 404)


def test_a_wider_window_and_limit_reach_older_and_more_items(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1, when=NOW - timedelta(days=40))
    for n in range(2, 62):
        _alert(db, t, number=n, when=NOW - timedelta(minutes=n))
    admin = _client(db, world["users"]["admin"])

    default = admin.get("/orgs/acme/notifications").json()
    assert len(default["items"]) == 50  # the bell's default window and cap

    wide = admin.get("/orgs/acme/notifications", params={"days": 60, "limit": 200}).json()
    # The 40-day-old alert is also past its SLA, which is its own (sla_breach) item.
    alerts = [i for i in wide["items"] if i["kind"] == "critical_alert"]
    assert len(alerts) == 61
    # `at` is an instant, rendered in the session zone; compare it as one, not by date prefix.
    assert abs(datetime.fromisoformat(alerts[-1]["at"]) - (NOW - timedelta(days=40))) < timedelta(seconds=1)


def test_window_and_limit_are_bounded(db, world):
    admin = _client(db, world["users"]["admin"])
    for params in ({"days": 0}, {"days": 91}, {"limit": 0}, {"limit": 201}):
        assert admin.get("/orgs/acme/notifications", params=params).status_code == 422


def _at(resp_json):
    """ at."""
    return [i["at"] for i in resp_json["items"]]


def test_before_cursor_pages_older_items_across_sources_without_overlap(db, world):
    """Before cursor pages older items across sources without overlap."""
    t = world["acme"].tenant_id
    for n in range(3):
        _alert(db, t, number=n, when=NOW - timedelta(hours=n + 1))
    jobs = [_failed_job(db, t, age_days=1 + n) for n in range(2)]
    admin = _client(db, world["users"]["admin"])

    first = admin.get("/orgs/acme/notifications", params={"limit": 2}).json()
    assert len(first["items"]) == 2 and first["unread_count"] == 5
    second = admin.get("/orgs/acme/notifications", params={"limit": 2, "before": first["items"][-1]["at"]}).json()
    third = admin.get("/orgs/acme/notifications", params={"limit": 2, "before": second["items"][-1]["at"]}).json()

    paged = _ids(first) + _ids(second) + _ids(third)
    assert len(paged) == len(set(paged)) == 5
    assert [i for i in paged if i.startswith("job_failed:")] == [f"job_failed:{j}" for j in jobs]
    assert paged == _ids(admin.get("/orgs/acme/notifications").json())  # same order as the unpaged feed
    # Later pages leave the unread badge to the first page.
    assert second["unread_count"] == 0 and third["unread_count"] == 0


def test_before_cursor_also_bounds_the_unlimited_sources_and_score_drops(db, world):
    """Before cursor also bounds the unlimited sources and score drops."""
    t = world["acme"].tenant_id
    _scan(db, t, 90, age_days=6)
    _scan(db, t, 70, age_days=5)
    _scan(db, t, 50, age_days=1)
    admin = _client(db, world["users"]["admin"])

    both = admin.get("/orgs/acme/notifications").json()
    assert [i["title"] for i in both["items"]] == [
        "Security score dropped from 70 to 50",
        "Security score dropped from 90 to 70",
    ]
    older = admin.get("/orgs/acme/notifications", params={"before": both["items"][0]["at"]}).json()
    assert [i["title"] for i in older["items"]] == ["Security score dropped from 90 to 70"]


def test_a_dismissal_older_than_the_keep_window_is_pruned_on_the_next_dismissal(db, world):
    """A dismissal older than the keep window is pruned on the next dismissal."""
    from src.core.db import NotificationDismissal

    t = world["acme"].tenant_id
    admin_user = world["users"]["admin"]
    _alert(db, t, number=1, when=NOW - timedelta(minutes=5))
    admin = _client(db, admin_user)
    item_id = admin.get("/orgs/acme/notifications").json()["items"][0]["id"]
    db.add(NotificationDismissal(user_id=admin_user.id, tenant_id=t, item_id="critical_alert:999999",
                                 dismissed_at=NOW - timedelta(days=121)))
    db.commit()

    assert admin.post(f"/orgs/acme/notifications/{item_id}/dismiss").status_code == 204

    kept = {r.item_id for r in db.query(NotificationDismissal).filter_by(user_id=admin_user.id, tenant_id=t)}
    assert kept == {item_id}


def test_before_id_cursor_reaches_items_sharing_one_timestamp(db, world):
    """Before id cursor reaches items sharing one timestamp."""
    t = world["acme"].tenant_id
    for n in range(5):
        _alert(db, t, number=n, when=NOW - timedelta(hours=1))  # one batch, one ingested_at
    admin = _client(db, world["users"]["admin"])
    paged, params = [], {"limit": 2}
    while True:
        page = admin.get("/orgs/acme/notifications", params=params).json()["items"]
        if not page:
            break
        paged += [i["id"] for i in page]
        params = {"limit": 2, "before": page[-1]["at"], "before_id": page[-1]["id"]}
    assert len(paged) == len(set(paged)) == 5
    assert admin.get("/orgs/acme/notifications", params={"before_id": "critical_alert:1"}).status_code == 422


def test_sla_breaches_page_past_the_per_source_limit_and_all_count_as_unread(db, world):
    t = world["acme"].tenant_id
    for n in range(60):
        _alert(db, t, number=n, severity="high", when=NOW - timedelta(days=31, minutes=n))
    member = _client(db, world["users"]["member"])

    first = member.get("/orgs/acme/notifications").json()
    assert len(first["items"]) == 50
    assert first["unread_count"] == 60  # the 10 the per-source limit left out still count

    last = first["items"][-1]
    second = member.get("/orgs/acme/notifications", params={"before": last["at"], "before_id": last["id"]}).json()
    seen = {i["id"] for i in first["items"]} | {i["id"] for i in second["items"]}
    assert len(second["items"]) == 10 and len(seen) == 60


def test_an_sla_alert_dismissed_before_it_breached_still_counts_as_unread(db, world):
    from src.core.db import NotificationDismissal

    t = world["acme"].tenant_id
    member_user = world["users"]["member"]
    # 60 high alerts that breached the 30-day SLA about a day ago; the per-source limit lists only 50.
    for n in range(60):
        _alert(db, t, number=n, severity="high", when=NOW - timedelta(days=31, minutes=n))
    ids = {n: i for i, n in db.query(SecurityAlert.id, SecurityAlert.number).filter(SecurityAlert.tenant_id == t)}
    db.add(NotificationDismissal(user_id=member_user.id, tenant_id=t, item_id=f"sla_breach:{ids[0]}", dismissed_at=NOW))
    db.add(NotificationDismissal(user_id=member_user.id, tenant_id=t, item_id=f"sla_breach:{ids[1]}", dismissed_at=NOW - timedelta(days=5)))
    # A legacy dismissal may have been stored with a zero-padded id; it must neither crash the count nor be ignored.
    db.add(NotificationDismissal(user_id=member_user.id, tenant_id=t, item_id=f"sla_breach:000{ids[2]}", dismissed_at=NOW))
    db.commit()

    feed = _client(db, member_user).get("/orgs/acme/notifications").json()

    # Only dismissals made after the breach count as reading it; the early one stays unread.
    assert feed["unread_count"] == 58


def _token(db, tenant_id, name, *, expires_in=None, revoked=False):
    from src.core.db import ApiToken, set_session_tenant

    # api_tokens is tenant-scoped by RLS: under the restricted CI role a row can only be written in its own tenant.
    set_session_tenant(db, tenant_id)
    row = ApiToken(
        tenant_id=tenant_id, name=name, token_hash=f"hash-{name}", prefix="clv_abcd", created_by="a@e.com",
        expires_at=NOW + expires_in if expires_in is not None else None,
        revoked_at=NOW if revoked else None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    token_id = row.id
    # Leave no tenant context behind: the request under test resolves its own, and a leftover one (another
    # tenant's, under the restricted CI role) would hide the org it is asking about.
    db.info.pop("tenant_id", None)
    db.commit()
    return token_id


def test_api_token_nearing_expiry_is_an_admin_only_item_that_links_to_the_token(db, world):
    t = world["acme"].tenant_id
    # 12 hours past the day boundary, so "4 days" holds however long the suite has been running since NOW.
    soon = _token(db, t, "ci-soon", expires_in=timedelta(days=3, hours=12))
    _token(db, t, "ci-far", expires_in=timedelta(days=40))
    _token(db, t, "ci-never")
    _token(db, t, "ci-lapsed", expires_in=timedelta(days=-1))
    _token(db, t, "ci-revoked", expires_in=timedelta(days=2), revoked=True)

    admin = _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()
    member = _client(db, world["users"]["member"]).get("/orgs/acme/notifications").json()

    assert [i["kind"] for i in member["items"]] == []
    [item] = [i for i in admin["items"] if i["kind"] == "api_token_expiring"]
    assert item["id"] == f"api_token_expiring:{soon}"
    assert item["title"] == 'API token "ci-soon" expires in 4 days'
    assert item["href"] == f"/settings/org/acme/members?token={soon}"
    assert item["read"] is False and admin["unread_count"] == 1
    # The warning is never dated before the token existed (its lifetime here is shorter than the 14-day window),
    # or a read marker set earlier would swallow it.
    assert datetime.fromisoformat(item["at"]) >= NOW


def test_api_token_expiry_is_tenant_scoped_and_can_be_dismissed_and_muted(db, world):
    t = world["acme"].tenant_id
    item_id = f"api_token_expiring:{_token(db, t, 'ci-soon', expires_in=timedelta(days=2))}"
    _token(db, world["globex"].tenant_id, "other-org", expires_in=timedelta(days=2))
    # A client sets the session's acting user when it is built, so each is built right before its requests.
    admin = lambda: _client(db, world["users"]["admin"])  # noqa: E731
    member = lambda: _client(db, world["users"]["member"])  # noqa: E731

    feed = admin().get("/orgs/acme/notifications")
    assert feed.status_code == 200, feed.text
    assert [i["id"] for i in feed.json()["items"]] == [item_id]
    assert member().post(f"/orgs/acme/notifications/{item_id}/dismiss").status_code == 404  # admin-only kind
    assert admin().post("/orgs/acme/notifications/api_token_expiring:999999/dismiss").status_code == 404
    assert admin().post(f"/orgs/acme/notifications/{item_id}/dismiss").status_code == 204
    feed = admin().get("/orgs/acme/notifications").json()
    assert feed["items"][0]["read"] is True and feed["unread_count"] == 0

    muted = admin().put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["api_token_expiring"]})
    assert muted.status_code == 200, muted.text
    assert admin().get("/orgs/acme/notifications").json()["items"] == []


def test_score_drop_after_an_errored_scan_is_compared_with_the_last_clean_scan(db, world):
    # Same baseline rule as the chat alert: S1 both pass -> S2 b errors -> S3 b fails is a real drop, bridged
    # over S2 and reported once, over the checks evaluated on both sides.
    from src.core.db import ScanResult

    t = world["acme"].tenant_id
    two = lambda b: [{"id": "a", "status": "pass", "scored": True}, {"id": "b", "status": b, "scored": True}]
    _scan(db, t, 90, age_days=3, checks=two("pass"))
    _scan(db, t, 80, age_days=2, checks=two("error"))
    _scan(db, t, 70, age_days=1, checks=two("fail"))
    s1, _, s3 = [r.id for r in db.query(ScanResult).order_by(ScanResult.created_at).all()]

    drops = [i for i in _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()["items"] if i["kind"] == "score_drop"]

    assert [(d["id"], d["title"]) for d in drops] == [(f"score_drop:{s3}", "Security score dropped from 100 to 50")]
    assert drops[0]["href"].endswith(f"compare={s1}")


def test_a_drop_hidden_by_the_stored_scores_of_an_errored_scan_is_still_listed(db, world):
    # The errored scan is stored at 50, below the 80 after it, yet over the checks both evaluated it was 100.
    t = world["acme"].tenant_id
    three = lambda b, c: [{"id": i, "status": s, "scored": True} for i, s in (("a", "pass"), ("b", b), ("c", c))]
    _scan(db, t, 50, age_days=2, checks=three("error", "pass"))
    _scan(db, t, 60, age_days=1, checks=three("error", "fail"))

    drops = [i for i in _client(db, world["users"]["admin"]).get("/orgs/acme/notifications").json()["items"] if i["kind"] == "score_drop"]

    assert [d["title"] for d in drops] == ["Security score dropped from 100 to 50"]


# --- failed scheduled automations (#1407) ---------------------------------------------------------------------------


def _enable_automation(db, org, name, repo="acme/api"):
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    setattr(org, f"{name}_schedule", True)
    automation_settings_repo.upsert(db, org.tenant_id, repo, name, enabled=True)
    db.commit()


def _audit(db, tenant_id, action, *, error=None):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    audit_repo.write(db, "system:pr_nudge", action, "acme", {"error": error} if error else {}, tenant_id=tenant_id)
    return db.query(AuditLog).order_by(AuditLog.id.desc()).first().id


def _failed_items(db, user, org="acme"):
    resp = _client(db, user).get(f"/orgs/{org}/notifications")
    assert resp.status_code == 200
    return [i for i in resp.json()["items"] if i["kind"] == "automation_failed"]


def test_a_failing_scheduled_automation_is_a_standing_admin_item_with_its_streak(db, world):
    tenant_id = world["acme"].tenant_id
    _enable_automation(db, world["acme"], "pr_nudge")
    first = _audit(db, tenant_id, "pr_nudge.scheduled_failed", error="RuntimeError")
    _audit(db, tenant_id, "pr_nudge.scheduled_failed", error="NoGitHubTokenAvailable")

    (item,) = _failed_items(db, world["users"]["admin"])

    assert item["id"] == f"automation_failed:{first}"
    assert item["title"] == "PR nudge has failed 2 times: NoGitHubTokenAvailable"
    assert item["href"] == "/automation"
    assert _failed_items(db, world["users"]["member"]) == []  # admin-only


def test_a_later_success_clears_the_item_and_a_new_failure_starts_a_new_streak(db, world):
    _enable_automation(db, world["acme"], "pr_nudge")
    tenant_id = world["acme"].tenant_id
    user = world["users"]["admin"]
    _audit(db, tenant_id, "pr_nudge.scheduled_failed")
    (first,) = _failed_items(db, user)
    assert _client(db, user).post(f"/orgs/acme/notifications/{first['id']}/dismiss").status_code == 204

    _audit(db, tenant_id, "pr_nudge.scheduled_failed", error="RuntimeError")
    (retry,) = _failed_items(db, user)
    assert retry["id"] == first["id"]
    assert retry["at"] == first["at"]
    assert retry["read"] is True
    assert retry["title"] == "PR nudge has failed 2 times: RuntimeError"

    _audit(db, tenant_id, "pr_nudge.scheduled")
    assert _failed_items(db, user) == []
    new = _audit(db, tenant_id, "pr_nudge.scheduled_failed")
    (item,) = _failed_items(db, user)
    assert item["id"] == f"automation_failed:{new}"
    assert item["read"] is False
    assert item["title"] == "PR nudge has failed 1 time"


def test_dismissal_saved_under_an_old_retry_id_only_applies_to_its_own_streak(db, world):
    org = world["acme"]
    user = world["users"]["admin"]
    _enable_automation(db, org, "pr_nudge")
    _enable_automation(db, org, "dependabot_triage")
    first = _audit(db, org.tenant_id, "pr_nudge.scheduled_failed")
    other = _audit(db, org.tenant_id, "dependabot_triage.scheduled_failed")
    retry = _audit(db, org.tenant_id, "pr_nudge.scheduled_failed")
    # Earlier versions handed out the newest attempt's id.
    assert _client(db, user).post(f"/orgs/acme/notifications/automation_failed:{retry}/dismiss").status_code == 204
    _audit(db, org.tenant_id, "pr_nudge.scheduled_failed")
    _audit(db, org.tenant_id, "dependabot_triage.scheduled_failed")
    assert {i["id"]: i["read"] for i in _failed_items(db, user)} == {
        f"automation_failed:{first}": True,
        f"automation_failed:{other}": False,
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_pruning_keeps_an_old_automation_dismissal_only_until_recovery(db, world, legacy):
    from src.core.db import NotificationDismissal

    org, user = world["acme"], world["users"]["admin"]
    _enable_automation(db, org, "pr_nudge")
    attempts = [
        AuditLog(tenant_id=org.tenant_id, actor="system:pr_nudge", action="pr_nudge.scheduled_failed",
                 target="acme", payload="{}", created_at=NOW - timedelta(days=age))
        for age in (123, 122)
    ]
    db.add_all(attempts)
    db.flush()
    mark = f"automation_failed:{attempts[1 if legacy else 0].id}"
    db.add(NotificationDismissal(user_id=user.id, tenant_id=org.tenant_id, item_id=mark, dismissed_at=NOW - timedelta(days=121)))
    db.commit()
    _audit(db, org.tenant_id, "dependabot_triage.scheduled")
    _audit(db, org.tenant_id, "pr_nudge.scheduled_failed")
    _alert(db, org.tenant_id, number=1)
    admin = _client(db, user)
    alert = next(i for i in admin.get("/orgs/acme/notifications").json()["items"] if i["kind"] == "critical_alert")
    url = f"/orgs/acme/notifications/{alert['id']}/dismiss"
    assert admin.post(url).status_code == 204
    (item,) = _failed_items(db, user)
    assert item["read"] is True

    _audit(db, org.tenant_id, "pr_nudge.scheduled")
    assert admin.post(url).status_code == 204
    assert db.get(NotificationDismissal, (user.id, org.tenant_id, mark)) is None


def test_disabled_schedules_and_repos_hide_failures_but_an_enabled_pattern_counts(db, world, monkeypatch):
    org = world["acme"]
    user = world["users"]["admin"]
    _enable_automation(db, org, "pr_nudge")
    _audit(db, org.tenant_id, "pr_nudge.scheduled_failed")
    org.pr_nudge_schedule = False
    db.commit()
    assert _failed_items(db, user) == []

    org.pr_nudge_schedule = True
    automation_settings_repo.upsert(db, org.tenant_id, "acme/api", "pr_nudge", enabled=False)
    db.commit()
    assert _failed_items(db, user) == []

    _enable_automation(db, org, "pr_nudge", "acme/lib-*")
    assert len(_failed_items(db, user)) == 1
    monkeypatch.setattr("src.services.automation_sweep.get_config", lambda key, default: "off")
    assert _failed_items(db, user) == []


def test_another_orgs_failures_and_muting_hide_the_item(db, world):
    _enable_automation(db, world["acme"], "pr_nudge")
    _audit(db, world["globex"].tenant_id, "pr_nudge.scheduled_failed")
    assert _failed_items(db, world["users"]["admin"]) == []

    _enable_automation(db, world["acme"], "dependabot_triage")
    _audit(db, world["acme"].tenant_id, "dependabot_triage.scheduled_failed")
    admin = _client(db, world["users"]["admin"])
    assert len(_failed_items(db, world["users"]["admin"])) == 1
    admin.put("/orgs/acme/notifications/preferences", json={"muted_kinds": ["automation_failed"]})
    assert _failed_items(db, world["users"]["admin"]) == []


def test_the_item_can_be_dismissed_by_an_admin_only(db, world):
    _enable_automation(db, world["acme"], "stale_cache_clear")
    audit_id = _audit(db, world["acme"].tenant_id, "stale_cache_clear.scheduled_failed")

    assert _client(db, world["users"]["member"]).post(f"/orgs/acme/notifications/automation_failed:{audit_id}/dismiss").status_code == 404
    assert _client(db, world["users"]["admin"]).post(f"/orgs/acme/notifications/automation_failed:{audit_id}/dismiss").status_code == 204
    (item,) = _failed_items(db, world["users"]["admin"])
    assert item["read"] is True


# --- paused destinations (#1408) ------------------------------------------------------------------------------------


def _paused_destination(db, tenant_id, name="Slack #sec"):
    from src.repositories import notification_repo

    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))  # the destination's RLS policy needs its own tenant
    dest = notification_repo.create(
        db, tenant_id=tenant_id, kind="slack", name=name, encrypted_url="v2:x", events=["score_drop"], min_score_drop=10, enabled=True
    )
    db.execute(
        text(
            "UPDATE notification_destinations SET enabled = false, last_status = 'paused', consecutive_failures = 10, "
            "last_error = 'HTTP 404', last_attempt_at = now() WHERE id = :i"
        ),
        {"i": dest.id},
    )
    db.commit()
    return dest.id


def _paused_items(db, user):
    return [i for i in _client(db, user).get("/orgs/acme/notifications").json()["items"] if i["kind"] == "destination_paused"]


def test_a_paused_destination_is_an_admin_item_that_links_to_the_settings(db, world):
    dest_id = _paused_destination(db, world["acme"].tenant_id)

    (item,) = _paused_items(db, world["users"]["admin"])

    assert item["id"] == f"destination_paused:{dest_id}"
    assert item["title"] == "Slack #sec (slack) failed 10 times and was paused"
    assert item["detail"] == "HTTP 404" and item["href"].endswith("/settings/org/acme/settings#notifications")
    assert _paused_items(db, world["users"]["member"]) == []  # admin-only


def test_re_enabling_or_another_orgs_pause_clears_the_item(db, world):
    _paused_destination(db, world["globex"].tenant_id)
    assert _paused_items(db, world["users"]["admin"]) == []

    dest_id = _paused_destination(db, world["acme"].tenant_id)
    db.execute(text("UPDATE notification_destinations SET enabled = true, last_status = NULL WHERE id = :i"), {"i": dest_id})
    db.commit()
    assert _paused_items(db, world["users"]["admin"]) == []


def test_only_a_paused_destination_can_be_dismissed(db, world):
    dest_id = _paused_destination(db, world["acme"].tenant_id)
    admin = _client(db, world["users"]["admin"])
    assert admin.post(f"/orgs/acme/notifications/destination_paused:{dest_id}/dismiss").status_code == 204

    db.execute(text("UPDATE notification_destinations SET enabled = true, last_status = 'ok' WHERE id = :i"), {"i": dest_id})
    db.commit()
    assert admin.post(f"/orgs/acme/notifications/destination_paused:{dest_id}/dismiss").status_code == 404


def test_snoozing_a_kind_hides_it_until_cancelled_and_only_for_the_caller(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1)
    _scan(db, t, 90, age_days=2)
    _scan(db, t, 70, age_days=1)
    admin, member = _client(db, world["users"]["admin"]), _client(db, world["users"]["member"])

    resp = admin.put("/orgs/acme/notifications/snoozes", json={"scope": "kind", "target": "critical_alert", "days": 3})
    assert resp.status_code == 200 and resp.json()["target"] == "critical_alert"
    feed = admin.get("/orgs/acme/notifications").json()
    assert {i["kind"] for i in feed["items"]} == {"score_drop"} and feed["unread_count"] == 1
    assert "critical_alert" in _kinds(member.get("/orgs/acme/notifications"))  # per user
    assert [s["target"] for s in admin.get("/orgs/acme/notifications/snoozes").json()] == ["critical_alert"]

    assert admin.delete("/orgs/acme/notifications/snoozes?scope=kind&target=critical_alert").status_code == 204
    assert "critical_alert" in _kinds(admin.get("/orgs/acme/notifications"))
    assert admin.get("/orgs/acme/notifications/snoozes").json() == []


def test_snoozing_a_repo_hides_only_its_alerts_and_counts_agree_past_the_limit(db, world):
    t = world["acme"].tenant_id
    for n in range(45):  # past the per-source limit, so the beyond-limit count is exercised too
        _alert(db, t, number=n, repo="acme/noisy")
    _alert(db, t, number=100, repo="acme/quiet")
    admin = _client(db, world["users"]["admin"])
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 46

    assert admin.put("/orgs/acme/notifications/snoozes", json={"scope": "repo", "target": "acme/noisy", "days": 7}).status_code == 200
    feed = admin.get("/orgs/acme/notifications").json()
    assert feed["unread_count"] == 1
    assert [i["title"] for i in feed["items"]] == ["New critical Dependabot alert in acme/quiet"]


def test_an_ended_snooze_no_longer_applies_and_a_bad_snooze_is_refused(db, world):
    t = world["acme"].tenant_id
    _alert(db, t, number=1)
    admin = _client(db, world["users"]["admin"])
    admin.put("/orgs/acme/notifications/snoozes", json={"scope": "kind", "target": "critical_alert", "days": 1})
    db.execute(text("UPDATE notification_snoozes SET until = now() - interval '1 minute'"))
    db.commit()
    assert "critical_alert" in _kinds(admin.get("/orgs/acme/notifications"))
    assert admin.get("/orgs/acme/notifications/snoozes").json() == []

    for body in (
        {"scope": "kind", "target": "nope", "days": 1},
        {"scope": "repo", "target": "not-a-repo", "days": 1},
        {"scope": "kind", "target": "score_drop", "days": 0},
        {"scope": "kind", "target": "score_drop", "days": 91},
    ):
        assert admin.put("/orgs/acme/notifications/snoozes", json=body).status_code == 422


def test_manual_test_or_resend_on_paused_destination_keeps_dismissed_item_read(db, world):
    from unittest.mock import patch
    from src.routers.notifications import router as destinations_router

    t = world["acme"].tenant_id
    dest_id = _paused_destination(db, t)
    db.execute(
        text("UPDATE notification_destinations SET last_attempt_at = now() - interval '1 hour' WHERE id = :i"),
        {"i": dest_id},
    )
    paused_at = db.execute(text("SELECT last_attempt_at FROM notification_destinations WHERE id = :i"), {"i": dest_id}).scalar_one()
    failed_alert = AuditLog(
        actor="system",
        action="notification.sent",
        target="acme",
        tenant_id=t,
        payload=json.dumps({
            "destination_id": dest_id,
            "kind": "slack",
            "event": "score_drop",
            "ok": False,
            "detail": "HTTP 404",
            "message": {"text": "Score dropped", "data": {"org": "acme"}},
        }),
    )
    db.add(failed_alert)
    db.commit()

    app = FastAPI()
    app.include_router(router)
    app.include_router(destinations_router)
    user = world["users"]["admin"]
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user.id, email=user.email, name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    admin = TestClient(app)

    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 1
    assert admin.post(f"/orgs/acme/notifications/destination_paused:{dest_id}/dismiss").status_code == 204
    assert admin.get("/orgs/acme/notifications").json()["unread_count"] == 0

    with patch("src.routers.notifications.check_account_rate_limit"), patch(
        "src.services.notifications.send", return_value=(False, "HTTP 500")
    ):
        assert admin.post(f"/orgs/acme/notification-destinations/{dest_id}/test").status_code == 200
        assert admin.post(f"/orgs/acme/notification-destinations/{dest_id}/deliveries/{failed_alert.id}/resend").status_code == 200

    db.expire_all()
    after = db.execute(
        text("SELECT last_attempt_at, last_status, last_error, consecutive_failures FROM notification_destinations WHERE id = :i"),
        {"i": dest_id},
    ).one()
    assert (after.last_attempt_at, after.last_status, after.last_error, after.consecutive_failures) == (
        paused_at,
        "paused",
        "HTTP 404",
        10,
    )
    feed = admin.get("/orgs/acme/notifications").json()
    assert feed["unread_count"] == 0
    paused_items = [i for i in feed["items"] if i["kind"] == "destination_paused"]
    assert len(paused_items) == 1 and paused_items[0]["read"] is True



def test_repo_made_public_feed_is_scoped_and_dismissible(db, world):
    for name in ("acme", "globex"):
        audit_repo.write(db, actor="alice", action="repository.made_public", target=f"{name}/api",
                         payload={}, tenant_id=world[name].tenant_id)
    admin = _client(db, world["users"]["admin"])
    url = "/orgs/acme/notifications"
    response = admin.get(url)
    assert _kinds(response) == ["repo_made_public"]
    item = response.json()["items"][0]
    assert "acme/api" in item["title"] and "alice" in item["detail"]
    assert admin.post(f"{url}/{item['id']}/dismiss").is_success
    assert admin.get(url).json()["unread_count"] == 0
    member = _client(db, world["users"]["member"])
    assert _kinds(member.get(url)) == []
    assert not member.post(f"{url}/{item['id']}/dismiss").is_success


def test_repo_made_public_snooze_ignores_case_in_list_and_count(db, world):
    tenant = world["acme"].tenant_id
    for repo in ("Acme/API", "acme/worker"):
        audit_repo.write(db, actor="alice", action="repository.made_public", target=repo, payload={}, tenant_id=tenant)
    admin = _client(db, world["users"]["admin"])
    url = "/orgs/acme/notifications"
    assert admin.put(f"{url}/snoozes", json={"scope": "repo", "target": "ACME/api", "days": 7}).is_success
    feed = admin.get(url).json()
    assert feed["unread_count"] == 1
    assert [item["title"] for item in feed["items"]] == ["acme/worker was made public"]


def test_repo_made_public_snooze_compares_a_renames_times_on_the_event_clock(db, world):
    """The move edge is dated by when GitHub made the move, so a row's own GitHub time decides whether it is
    about the (snoozed) repo before it moved or about a different repo that later reused the name."""
    from src.core.db import set_session_tenant
    from src.repositories import repo_move_repo

    tenant = world["acme"].tenant_id
    now = datetime.now(timezone.utc)
    set_session_tenant(db, tenant)
    repo_move_repo.record(db, tenant, 91, "acme/api", "acme/service", moved_at=now - timedelta(minutes=5))
    for event_at in (now - timedelta(minutes=10), now - timedelta(minutes=1)):
        db.add(AuditLog(
            tenant_id=tenant, actor="alice", action="repository.made_public", target="acme/api",
            payload=json.dumps({"event_at": event_at.isoformat()}), created_at=now - timedelta(minutes=1),
        ))
    db.commit()
    admin = _client(db, world["users"]["admin"])
    url = "/orgs/acme/notifications"

    assert admin.put(f"{url}/snoozes", json={"scope": "repo", "target": "acme/service", "days": 7}).is_success

    feed = admin.get(url).json()
    # Both rows were inserted at the same time; only the one GitHub dated after the move is a different repo.
    assert feed["unread_count"] == 1
    assert [item["title"] for item in feed["items"]] == ["acme/api was made public"]


@pytest.mark.parametrize("case", ["padded", "clock_skew", "activity_link"])
def test_repo_made_public_admin_actions(db, world, case):
    from src.core.db import set_session_tenant

    set_session_tenant(db, world["acme"].tenant_id)
    event = AuditLog(
        tenant_id=world["acme"].tenant_id, actor="alice", action="repository.made_public",
        target="acme/api", payload="{}", created_at=datetime.now(timezone.utc) + timedelta(minutes=2),
    )
    db.add(event)
    db.commit()
    admin = _client(db, world["users"]["admin"])
    url = "/orgs/acme/notifications"
    [item] = admin.get(url).json()["items"]
    if case == "activity_link":
        assert item["href"] == "/settings/org/acme/activity"
    elif case == "padded":
        assert admin.post(f"{url}/repo_made_public:00{event.id}/dismiss").status_code == 422
    else:
        assert not item["read"]
        assert admin.post(f"{url}/{item['id']}/dismiss").status_code == 204
        feed = admin.get(url).json()
        assert feed["items"][0]["read"] and feed["unread_count"] == 0
