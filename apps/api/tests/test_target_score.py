"""Org target score (#1278): the setting, and the standing `below_target` notification while the latest score is under it."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, ScanResult, User, get_db
from src.repositories import org_membership_repo, org_repo, scan_results_repo
from src.routers.analytics import router as analytics_router
from src.routers.org_notifications import _below_target_run, router as notifications_router

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member", "outsider"):
        u = User(email=f"{name}@ts.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    for u in users.values():
        db.refresh(u)
    acme = org_repo.get_or_create(db, github_login="acme-ts")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["member"].id, role="member")
    return {"users": users, "org": acme}


def _client(db, user):
    app = FastAPI()
    app.include_router(analytics_router)
    app.include_router(notifications_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _scan(db, org, score, age_hours=1):
    scan_results_repo.insert(
        db, owner=org.github_login, score=score, total_checks=6, failed_checks=0 if score is None else 1,
        checks=[{"id": "a", "status": "pass", "scored": True}], tenant_id=org.tenant_id,
    )
    row = db.query(ScanResult).order_by(ScanResult.id.desc()).first()
    row.created_at = NOW - timedelta(hours=age_hours)
    db.commit()
    return row.id


def _below(client):
    return [i for i in client.get("/orgs/acme-ts/notifications").json()["items"] if i["kind"] == "below_target"]


def test_admin_sets_and_clears_the_target_and_it_is_audited(db, world):
    admin = _client(db, world["users"]["admin"])
    assert admin.get("/orgs/acme-ts/target-score").json() == {"target": None}

    assert admin.put("/orgs/acme-ts/target-score", json={"target": 85}).json() == {"target": 85}
    db.refresh(world["org"])
    assert world["org"].target_score == 85
    audit = db.query(AuditLog).filter(AuditLog.action == "target_score.updated").one()
    assert json.loads(audit.payload) == {"target": 85, "previous": None}

    admin.put("/orgs/acme-ts/target-score", json={"target": 85})  # unchanged: no new row
    assert db.query(AuditLog).filter(AuditLog.action == "target_score.updated").count() == 1
    assert admin.put("/orgs/acme-ts/target-score", json={"target": None}).json() == {"target": None}
    db.refresh(world["org"])
    assert world["org"].target_score is None


@pytest.mark.parametrize("body", [{"target": 0}, {"target": 101}, {"target": -5}, {"target": "high"}, {"target": True}, {}, {"targt": 90}])
def test_a_bad_or_missing_target_is_rejected_and_never_clears_the_setting(db, world, body):
    world["org"].target_score = 80
    db.commit()
    assert _client(db, world["users"]["admin"]).put("/orgs/acme-ts/target-score", json=body).status_code == 422
    db.refresh(world["org"])
    assert world["org"].target_score == 80


def test_a_member_reads_but_cannot_change_it_and_an_outsider_cannot_read(db, world):
    world["org"].target_score = 90
    db.commit()
    member = _client(db, world["users"]["member"])
    assert member.get("/orgs/acme-ts/target-score").json() == {"target": 90}
    assert member.put("/orgs/acme-ts/target-score", json={"target": 10}).status_code == 403
    assert _client(db, world["users"]["outsider"]).get("/orgs/acme-ts/target-score").status_code == 404


def test_the_feed_shows_a_standing_item_for_every_member_while_the_latest_score_is_under_the_target(db, world):
    org = world["org"]
    org.target_score = 85
    db.commit()
    _scan(db, org, 90, age_hours=5)
    newest = _scan(db, org, 72, age_hours=1)

    for who in ("admin", "member"):
        items = _below(_client(db, world["users"][who]))
        assert [i["id"] for i in items] == [f"below_target:{newest}"]
        assert items[0]["title"] == "Security score 72 is below the target of 85" and items[0]["detail"] == "13 points to go."
        assert items[0]["href"] == "/security"


def test_no_item_without_a_target_a_scored_scan_or_once_the_target_is_met(db, world):
    org = world["org"]
    admin = _client(db, world["users"]["admin"])
    _scan(db, org, 72)
    assert _below(admin) == []  # no target

    org.target_score = 85
    db.commit()
    assert [i["kind"] for i in _below(admin)] == ["below_target"]
    _scan(db, org, 85, age_hours=0)  # exactly at the target is met
    assert _below(admin) == []
    org.target_score = 100
    db.commit()
    assert len(_below(admin)) == 1  # the target moved above the latest score again
    org.target_score = 85
    db.commit()
    _scan(db, org, None, age_hours=0)  # an unscored scan (nothing assessed) never counts as below
    assert _below(admin) == []


def test_a_muted_kind_is_left_out(db, world):
    org = world["org"]
    org.target_score = 85
    db.commit()
    _scan(db, org, 50)
    member = _client(db, world["users"]["member"])
    assert member.put("/orgs/acme-ts/notifications/preferences", json={"muted_kinds": ["below_target"]}).status_code == 200
    assert _below(member) == []


def test_below_target_run_does_not_mix_scan_snapshots(db, world):
    org = world["org"]
    first = _scan(db, org, 60, age_hours=3)
    latest = _scan(db, org, 65, age_hours=1)
    tenant_id = org.tenant_id
    conn = db.connection()

    # Simulate two scans becoming visible together just after the first read:
    # a backdated recovery and a new low. Only the next lookup should see them.
    added = []

    def add_scans(connection, cursor, statement, parameters, context, executemany):
        if added or "scan_results" not in statement:
            return
        added.append(True)
        connection.execute(ScanResult.__table__.insert(), [
            dict(owner="acme-ts", tenant_id=tenant_id, score=score, total_checks=1, failed_checks=1,
                 checks_json="[]", created_at=NOW - timedelta(hours=hours))
            for score, hours in [(90, 2), (55, 0)]
        ])

    event.listen(conn, "after_cursor_execute", add_scans)
    try:
        end, start, _ = _below_target_run(db, "acme-ts", tenant_id, 85)
    finally:
        event.remove(conn, "after_cursor_execute", add_scans)
    assert (end.id, start.id) == (latest, first)
    end, start, _ = _below_target_run(db, "acme-ts", tenant_id, 85)
    assert (end.score, start.id) == (55, latest)


@pytest.mark.parametrize("recovered", [False, True])
def test_long_below_target_run_keeps_its_first_scan_and_dismissal(db, world, recovered):
    org = world["org"]
    org.target_score = 85
    db.commit()
    if recovered:
        _scan(db, org, 60, age_hours=4)
        _scan(db, org, 85, age_hours=3)
    # Tied timestamps must follow scan id, and unscored scans do not start a run.
    _scan(db, org, None, age_hours=3)
    first = _scan(db, org, 65, age_hours=3)
    member = _client(db, world["users"]["member"])
    (original,) = _below(member)
    assert original["id"] == f"below_target:{first}"

    db.execute(ScanResult.__table__.insert(), [
        dict(owner=org.github_login, tenant_id=org.tenant_id, score=70, total_checks=1, failed_checks=1,
             checks_json="[]", created_at=NOW - timedelta(hours=2))
        for _ in range(1000)
    ])
    db.commit()

    path = f"/orgs/acme-ts/notifications/below_target:{first}/dismiss"
    assert member.post(path).status_code == 204
    _scan(db, org, 75)
    (item,) = _below(member)
    assert (item["id"], item["at"]) == (original["id"], original["at"])
    assert item["read"] is True
    assert "75 is below" in item["title"]


def test_one_standing_item_while_the_score_stays_under_and_a_fresh_one_after_a_recovery(db, world):
    org = world["org"]
    org.target_score = 85
    db.commit()
    first = _scan(db, org, 60, age_hours=30)
    _scan(db, org, 62, age_hours=20)
    member = _client(db, world["users"]["member"])

    # Several scans under the target are one item, dated and keyed by the first of them.
    items = _below(member)
    assert [i["id"] for i in items] == [f"below_target:{first}"] and "62 is below" in items[0]["title"]
    assert member.post(f"/orgs/acme-ts/notifications/below_target:{first}/dismiss").status_code == 204
    _scan(db, org, 63, age_hours=10)  # another scan, still under: the dismissal holds
    items = _below(member)
    assert [i["id"] for i in items] == [f"below_target:{first}"] and items[0]["read"] is True
    assert "63 is below" in items[0]["title"]

    # Reaching the target ends it, and a later dip is a new, unread item.
    _scan(db, org, 90, age_hours=5)
    assert _below(member) == []
    assert member.post(f"/orgs/acme-ts/notifications/below_target:{first}/dismiss").status_code == 404
    dip = _scan(db, org, 70, age_hours=0)
    items = _below(member)
    assert [i["id"] for i in items] == [f"below_target:{dip}"] and items[0]["read"] is False

    # Only the start of the current stretch, and only while under the target, is a real item.
    org.target_score = 50
    db.commit()
    assert member.post(f"/orgs/acme-ts/notifications/below_target:{dip}/dismiss").status_code == 404


def _historical_target(db, org, target, age_hours=4):
    # The fixture shares a transaction timestamp across requests and the audit log is append-only.
    db.add(AuditLog(
        tenant_id=org.tenant_id, actor="admin@ts.com", action="target_score.updated", target=org.github_login,
        payload=json.dumps({"target": target, "previous": org.target_score}), created_at=NOW - timedelta(hours=age_hours),
    ))
    org.target_score = target
    db.commit()


@pytest.mark.parametrize("previous", [None, 40, 70])
def test_target_change_after_mark_read_alerts_once_for_an_existing_low_score(db, world, previous):
    org = world["org"]
    first = _scan(db, org, 50, age_hours=240)
    _scan(db, org, 50, age_hours=24)
    if previous is not None:
        _historical_target(db, org, previous)

    member = _client(db, world["users"]["member"])
    # Only the raise (or first set) should be newer than this read.
    marker = (NOW - timedelta(hours=2)).isoformat()
    assert member.post("/orgs/acme-ts/notifications/read", json={"up_to": marker}).status_code == 204
    if previous == 70:
        assert _below(member)[0]["read"] is True
    admin = _client(db, world["users"]["admin"])
    assert admin.put("/orgs/acme-ts/target-score", json={"target": 90}).status_code == 200

    member = _client(db, world["users"]["member"])
    feed = member.get("/orgs/acme-ts/notifications").json()
    (item,) = [i for i in feed["items"] if i["kind"] == "below_target"]
    assert item["id"] == f"below_target:{first}"
    assert item["read"] is False
    assert feed["unread_count"] == 1

    assert member.post("/orgs/acme-ts/notifications/read").status_code == 204
    _scan(db, org, 55, age_hours=0)
    (again,) = _below(member)
    assert again["id"] == item["id"] and again["at"] == item["at"]
    assert again["read"] is True


@pytest.mark.parametrize("first_score", [50, 80])
def test_lowering_target_keeps_an_existing_low_score_dismissed(db, world, first_score):
    from src.core.db import NotificationDismissal

    org = world["org"]
    org.target_score = 90
    db.commit()
    first = _scan(db, org, first_score, age_hours=24)
    _scan(db, org, 50, age_hours=12)
    member = _client(db, world["users"]["member"])
    (before,) = _below(member)
    assert member.post(f"/orgs/acme-ts/notifications/below_target:{first}/dismiss").status_code == 204
    # Place the dismissal between the scan and the fixture's shared transaction timestamp.
    db.query(NotificationDismissal).one().dismissed_at = NOW - timedelta(hours=2)
    db.commit()

    admin = _client(db, world["users"]["admin"])
    assert admin.put("/orgs/acme-ts/target-score", json={"target": 80}).status_code == 200
    member = _client(db, world["users"]["member"])
    (after,) = _below(member)
    assert after["read"] is True
    assert (after["id"], after["at"]) == (before["id"], before["at"])
    assert member.post(f"/orgs/acme-ts/notifications/below_target:{first}/dismiss").status_code == 204


def test_reaching_a_lowered_target_ends_the_dismissed_stretch(db, world):
    org = world["org"]
    org.target_score = 90
    db.commit()
    first = _scan(db, org, 75, age_hours=24)
    member = _client(db, world["users"]["member"])
    assert member.post(f"/orgs/acme-ts/notifications/below_target:{first}/dismiss").status_code == 204
    _historical_target(db, org, 75)
    assert _below(member) == []
    dip = _scan(db, org, 50, age_hours=1)
    (item,) = _below(member)
    assert item["id"] == f"below_target:{dip}"
    assert item["read"] is False


def test_successive_reductions_preserve_the_original_warning_until_recovery(db, world):
    org = world["org"]
    first = _scan(db, org, 85, age_hours=24)
    _historical_target(db, org, 90, age_hours=20)
    _scan(db, org, 75, age_hours=16)
    _historical_target(db, org, 80, age_hours=12)
    _scan(db, org, 65, age_hours=8)
    _historical_target(db, org, 70, age_hours=4)
    member = _client(db, world["users"]["member"])
    (item,) = _below(member)
    assert item["id"] == f"below_target:{first}"
    assert datetime.fromisoformat(item["at"]) == NOW - timedelta(hours=20)

    _scan(db, org, 72, age_hours=2)
    dip = _scan(db, org, 60, age_hours=1)
    assert _below(member)[0]["id"] == f"below_target:{dip}"
