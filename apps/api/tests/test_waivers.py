"""Check waivers: CRUD + audit, score integration, expiry announcement, notification item."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, CheckWaiver, User, get_db
from src.repositories import org_membership_repo, org_repo, scan_results_repo, waiver_repo
from src.routers.org_notifications import router as notifications_router
from src.routers.waivers import router
from src.services import scan_service, waivers as waiver_service
from src.services.waiver_expiry_sweep import run_waiver_expiry_sweep

NOW = datetime.now(timezone.utc)
BP = "repository_default_branch_protection_enabled"
MFA = "organization_members_mfa_required"
SECRETS = "repository_secret_scanning_enabled"


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member", "outsider"):
        u = User(email=f"{name}@w.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    for u in users.values():
        db.refresh(u)
    acme = org_repo.get_or_create(db, github_login="acme-w")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["member"].id, role="member")
    return {"users": users, "org": acme}


def _client(db, user, *routers):
    app = FastAPI()
    for r in routers or (router,):
        app.include_router(r)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user.id, email=user.email, name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _body(check_id=BP, days=30, repos=None, **over):
    return {
        "check_id": check_id,
        "repos": repos,
        "reason": "legacy repo, migrating in Q1",
        "owner": "platform-team",
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(),
        **over,
    }


def _waiver(db, org, check_id=BP, repos=None, days=30, **over):
    fields = {"reason": "r", "owner": "o", "created_by": "t@e.com", **over}
    w = CheckWaiver(
        tenant_id=org.tenant_id, check_id=check_id, repos=repos, expires_at=NOW + timedelta(days=days), **fields
    )
    db.add(w)
    db.commit()
    return w


def _result(*checks):
    return {
        "owner": "acme-w", "score": None, "total_checks": 0, "failed_checks": 0,
        "checks": [dict({"scored": True, "value": {}}, **c) for c in checks],
    }


# --- scoring ------------------------------------------------------------------------------------

def test_org_wide_waiver_excludes_a_failing_check_from_the_score_but_keeps_it_visible(db, world):
    _waiver(db, world["org"], BP)
    result = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    waiver_service.apply_to_result(db, world["org"].tenant_id, result)
    waived = result["checks"][0]
    assert waived["waived"]["owner"] == "o" and waived["waived"]["reason"] == "r" and waived["scored"] is False
    assert (result["total_checks"], result["failed_checks"], result["score"]) == (1, 0, 100)


def test_a_passing_check_is_not_waived(db, world):
    _waiver(db, world["org"], MFA)
    result = _result({"id": MFA, "status": "pass"}, {"id": BP, "status": "fail"})
    waiver_service.apply_to_result(db, world["org"].tenant_id, result)
    assert "waived" not in result["checks"][0]
    assert "waived" not in result["checks"][1]


def test_expired_waivers_do_not_apply(db, world):
    _waiver(db, world["org"], BP, days=-1)
    result = _result({"id": BP, "status": "fail"})
    waiver_service.apply_to_result(db, world["org"].tenant_id, result)
    assert "waived" not in result["checks"][0]


def test_repo_scoped_waiver_applies_only_when_every_failing_repo_is_covered(db, world):
    _waiver(db, world["org"], BP, repos=["legacy", "old-api"])
    covered = _result({"id": BP, "status": "fail", "value": {"repos": ["legacy"]}})
    waiver_service.apply_to_result(db, world["org"].tenant_id, covered)
    assert covered["checks"][0]["waived"]["repos"] == ["legacy"]
    assert covered["score"] is None  # nothing is left to score

    extra = _result({"id": BP, "status": "fail", "value": {"repos": ["legacy", "new-service"]}})
    waiver_service.apply_to_result(db, world["org"].tenant_id, extra)
    assert "waived" not in extra["checks"][0]

    # A failure with no named repos, or an errored one, can't be proven covered.
    for check in (
        {"id": BP, "status": "fail", "value": {}},
        {"id": BP, "status": "error", "value": {"repos": ["legacy"]}},
    ):
        r = _result(check)
        waiver_service.apply_to_result(db, world["org"].tenant_id, r)
        assert "waived" not in r["checks"][0]


@pytest.mark.parametrize("count", [None, 24])
def test_repo_scoped_waiver_does_not_apply_to_a_possibly_truncated_repo_list(
    db, world, count
):
    # A 24-name list can originate from a larger list that contained duplicates.
    names = [f"r{i:02d}" for i in range(25 if count is None else count)]
    value = {"repos": names}
    if count is not None:
        value["affected_repo_count"] = count
    _waiver(db, world["org"], BP, repos=names)
    r = _result({"id": BP, "status": "fail", "value": value})
    waiver_service.apply_to_result(db, world["org"].tenant_id, r)
    assert "waived" not in r["checks"][0]


def test_persist_scan_applies_waivers_so_the_stored_score_matches_the_response(db, world):
    org = world["org"]
    _waiver(db, org, BP)
    result = _result({"id": BP, "status": "fail", "title": "t"}, {"id": MFA, "status": "pass", "title": "m"})
    scan_service.persist_scan(db, result, tenant_id=org.tenant_id)
    stored = scan_results_repo.latest_with_checks(db, "acme-w", org.tenant_id)
    assert result["score"] == stored["score"] == 100
    assert stored["checks"][0]["waived"]["owner"] == "o"


def test_a_waiver_does_not_change_the_basis_scans_are_compared_on(db, world):
    """#1326: a waiver only hides a failure from the score, so a scan with one is still comparable with one without,
    and a waiver that lapses surfaces as an ordinary score drop instead of being swallowed."""
    org = world["org"]
    first = _result({"id": BP, "status": "pass"}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, first, tenant_id=org.tenant_id)
    _waiver(db, org, BP)
    second = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, second, tenant_id=org.tenant_id)
    assert second["checks"][0]["waived"]["owner"] == "o"
    assert scan_service.comparable_scans({"checks": first["checks"]}, {"checks": second["checks"]})

    # The waiver lapses: the same failing check is scored again, which is comparable with the waived scan.
    lapsed = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    assert scan_service.comparable_scans({"checks": second["checks"]}, {"checks": lapsed["checks"]})


def test_a_waived_informational_or_not_applicable_check_still_changes_the_basis():
    waived = {"id": "x", "status": "fail", "scored": False, "waived": {"owner": "o"}}
    base = [{"id": "a", "status": "pass", "scored": True}]
    for check in (
        {**waived, "informational": True},
        {**waived, "status": "not_applicable"},
    ):
        assert not scan_service.comparable_scans({"checks": base + [{"id": "x", "status": "fail", "scored": True}]}, {"checks": base + [check]})


def _stored_with_waiver(db, org, extra=()):
    w = _waiver(db, org, BP)
    result = _result({"id": BP, "status": "fail", "title": "bp"}, {"id": MFA, "status": "pass", "title": "m"}, *extra)
    waiver_service.apply_to_result(db, org.tenant_id, result)
    return w, result


def test_waiver_lift_is_the_points_the_waivers_add_to_the_score(db, world):
    w, scan = _stored_with_waiver(db, world["org"])
    assert scan["score"] == 100
    assert waiver_service.score_without_waivers(scan["checks"]) == 50
    assert waiver_service.waiver_lift(scan) == 50
    assert waiver_service.waiver_lift(scan, {w.id}) == 50
    assert waiver_service.waiver_lift(scan, {w.id + 999}) == 0  # a different waiver's lapse changes nothing


def test_waiver_lift_is_zero_without_waivers_and_none_without_a_score(db, world):
    plain = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    plain["score"] = 50
    assert waiver_service.waiver_lift(plain) == 0
    assert waiver_service.waiver_lift({"score": None, "checks": []}) is None


def test_waiver_lift_counts_only_the_requested_waiver(db, world):
    org = world["org"]
    a = _waiver(db, org, BP)
    b = _waiver(db, org, SECRETS)
    result = _result(
        {"id": BP, "status": "fail"}, {"id": SECRETS, "status": "fail"}, {"id": MFA, "status": "pass"}, {"id": "x", "status": "pass"}
    )
    waiver_service.apply_to_result(db, org.tenant_id, result)
    assert result["score"] == 100
    assert waiver_service.waiver_lift(result, {a.id}) == 34 and waiver_service.waiver_lift(result, {b.id}) == 34
    assert waiver_service.waiver_lift(result) == 50


# --- API ----------------------------------------------------------------------------------------

def test_admin_creates_edits_and_revokes_a_waiver_with_audit_rows(db, world):
    admin = _client(db, world["users"]["admin"])
    created = admin.post("/orgs/acme-w/waivers", json=_body(repos=["legacy", "LEGACY"]))
    assert created.status_code == 201
    w = created.json()
    assert w["repos"] == ["legacy"] and w["active"] is True and w["created_by"] == "admin@w.com"

    updated = admin.put(f"/orgs/acme-w/waivers/{w['id']}", json=_body(check_id=SECRETS, days=10))
    assert updated.status_code == 200 and updated.json()["check_id"] == SECRETS and updated.json()["repos"] is None

    assert admin.delete(f"/orgs/acme-w/waivers/{w['id']}").status_code == 204
    (kept,) = admin.get("/orgs/acme-w/waivers").json()
    assert kept["revoked_at"] and kept["revoked_by"] and kept["active"] is False
    assert admin.delete(f"/orgs/acme-w/waivers/{w['id']}").status_code == 404
    actions = [a.action for a in db.query(AuditLog).filter(AuditLog.action.like("waiver.%")).order_by(AuditLog.id)]
    assert actions == ["waiver.create", "waiver.update", "waiver.revoke"]


def test_members_can_read_waivers_but_not_change_them(db, world):
    _waiver(db, world["org"], BP)
    member = _client(db, world["users"]["member"])
    assert [w["check_id"] for w in member.get("/orgs/acme-w/waivers").json()] == [BP]
    assert member.post("/orgs/acme-w/waivers", json=_body()).status_code == 403
    assert member.put("/orgs/acme-w/waivers/1", json=_body()).status_code == 403
    assert member.delete("/orgs/acme-w/waivers/1").status_code == 403
    assert _client(db, world["users"]["outsider"]).get("/orgs/acme-w/waivers").status_code in (403, 404)


def test_an_errored_check_is_never_waived_it_stays_scored(db, world):
    _waiver(db, world["org"], BP)  # org-wide
    result = _result({"id": BP, "status": "error"}, {"id": MFA, "status": "pass"})
    waiver_service.apply_to_result(db, world["org"].tenant_id, result)
    assert "waived" not in result["checks"][0] and result["checks"][0]["scored"] is True
    assert (result["total_checks"], result["failed_checks"]) == (0, 0)  # untouched: nothing was recomputed
    from src.services.analytics_service import tally

    assert tally(result["checks"]) == (2, 1, 50)  # the error still counts against the score


def test_the_stamp_names_every_contributing_waiver(db, world):
    _waiver(db, world["org"], BP, repos=["a"], owner="team-a", reason="legacy a")
    _waiver(db, world["org"], BP, repos=["b"], owner="team-b", reason="legacy b")
    result = _result({"id": BP, "status": "fail", "value": {"repos": ["a", "b"]}})
    waiver_service.apply_to_result(db, world["org"].tenant_id, result)
    stamp = result["checks"][0]["waived"]
    assert stamp["owner"] == "team-a; team-b" and stamp["reason"] == "legacy a; legacy b"
    assert len(stamp["waiver_ids"]) == 2


def test_a_naive_expiry_is_read_as_utc_not_the_database_timezone(db, world):
    admin = _client(db, world["users"]["admin"])
    naive = (datetime.now(timezone.utc) + timedelta(days=10)).replace(tzinfo=None).isoformat()
    resp = admin.post("/orgs/acme-w/waivers", json=_body(expires_at=naive))
    assert resp.status_code == 201
    stored = db.query(CheckWaiver).one().expires_at
    # timestamptz comes back in the session zone, so compare the instant, not the offset.
    assert stored.tzinfo is not None
    assert stored.astimezone(timezone.utc) == datetime.fromisoformat(naive).replace(tzinfo=timezone.utc)


def test_creating_waivers_takes_the_per_tenant_lock_before_counting(db, world):
    admin = _client(db, world["users"]["admin"])
    statements = []
    from sqlalchemy import event

    def spy(conn, cursor, statement, *a):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", spy)
    try:
        assert admin.post("/orgs/acme-w/waivers", json=_body()).status_code == 201
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", spy)
    lock = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s and "check_waivers" in s)
    count = next(i for i, s in enumerate(statements) if "FROM check_waivers" in s and "SELECT" in s)
    assert lock < count


def test_the_waivable_check_catalog_matches_what_validation_accepts(db, world):
    resp = _client(db, world["users"]["member"]).get("/orgs/acme-w/waivable-checks")
    assert resp.status_code == 200
    catalog = resp.json()
    assert {c["id"] for c in catalog} == waiver_service.KNOWN_CHECK_IDS
    assert {c["id"] for c in catalog if c["org_wide_only"]} == waiver_service.ORG_WIDE_ONLY_CHECK_IDS
    assert all(c["title"] for c in catalog)
    assert _client(db, world["users"]["outsider"]).get("/orgs/acme-w/waivable-checks").status_code in (403, 404)


def test_waiver_validation(db, world):
    admin = _client(db, world["users"]["admin"])
    assert admin.post("/orgs/acme-w/waivers", json=_body(repos=["acme-w/legacy"])).status_code == 422
    assert admin.post("/orgs/acme-w/waivers", json=_body(check_id="made_up")).status_code == 422
    assert admin.post("/orgs/acme-w/waivers", json=_body(days=-1)).status_code == 422
    too_long = admin.post("/orgs/acme-w/waivers", json=_body(days=91))
    assert too_long.status_code == 422 and "90 days" in too_long.json()["detail"]
    assert admin.post("/orgs/acme-w/waivers", json=_body(reason="   ")).status_code == 422
    assert admin.post("/orgs/acme-w/waivers", json=_body(days=89)).status_code == 201


@pytest.mark.parametrize("check_id", sorted(waiver_service.ORG_WIDE_ONLY_CHECK_IDS))
def test_a_repo_scoped_waiver_is_refused_for_checks_that_never_name_repos(db, world, check_id):
    admin = _client(db, world["users"]["admin"])
    resp = admin.post("/orgs/acme-w/waivers", json=_body(check_id=check_id, repos=["legacy"]))
    assert resp.status_code == 422 and "whole organization" in resp.json()["detail"]
    assert admin.post("/orgs/acme-w/waivers", json=_body(check_id=check_id)).status_code == 201


def test_the_org_wide_only_checks_are_mfa_nine_hygiene_checks_and_the_two_identity_checks():
    assert len(waiver_service.ORG_WIDE_ONLY_CHECK_IDS) == 12
    assert "organization_members_mfa_required" in waiver_service.ORG_WIDE_ONLY_CHECK_IDS
    assert "organization_members_2fa_enabled" in waiver_service.ORG_WIDE_ONLY_CHECK_IDS
    assert "repository_no_outside_collaborator_admins" in waiver_service.ORG_WIDE_ONLY_CHECK_IDS
    assert BP not in waiver_service.ORG_WIDE_ONLY_CHECK_IDS
    # Push protection names the repos it is disabled on, so it can be waived per repo (#2216).
    assert "repository_secret_scanning_push_protection" not in waiver_service.ORG_WIDE_ONLY_CHECK_IDS
    # Dependabot alerts enabled names the repos that have them off, so it is per repo too.
    assert "repository_dependabot_alerts_enabled" not in waiver_service.ORG_WIDE_ONLY_CHECK_IDS


def test_a_repo_scoped_waiver_for_push_protection_is_accepted_and_covers_only_named_repos(db, world):
    check_id = "repository_secret_scanning_push_protection"
    admin = _client(db, world["users"]["admin"])
    resp = admin.post("/orgs/acme-w/waivers", json=_body(check_id=check_id, repos=["api"]))
    assert resp.status_code == 201

    covered = _result({"id": check_id, "status": "fail", "value": {"enabled": 1, "total": 2, "repos": ["api"]}})
    waiver_service.apply_to_result(db, world["org"].tenant_id, covered)
    assert covered["checks"][0]["scored"] is False and "waived" in covered["checks"][0]

    extra = _result(
        {"id": check_id, "status": "fail", "value": {"enabled": 0, "total": 2, "repos": ["api", "web"]}}
    )
    waiver_service.apply_to_result(db, world["org"].tenant_id, extra)
    assert "waived" not in extra["checks"][0]


def test_updating_a_waiver_to_a_repo_scope_on_an_org_wide_only_check_is_refused(db, world):
    admin = _client(db, world["users"]["admin"])
    created = admin.post("/orgs/acme-w/waivers", json=_body(check_id="repository_license_present")).json()
    resp = admin.put(f"/orgs/acme-w/waivers/{created['id']}", json=_body(check_id="repository_license_present", repos=["x"]))
    assert resp.status_code == 422


def test_waivers_are_tenant_scoped(db, world):
    other = org_repo.get_or_create(db, github_login="globex-w")
    # Read the id before committing: the commit expires the instance, and a reload would run outside
    # the other tenant's context.
    foreign = CheckWaiver(
        tenant_id=other.tenant_id, check_id=BP, repos=None, reason="r", owner="o",
        expires_at=NOW + timedelta(days=30), created_by="t@e.com",
    )
    db.add(foreign)
    db.flush()
    foreign_id = foreign.id
    db.commit()
    admin = _client(db, world["users"]["admin"])
    assert admin.get("/orgs/acme-w/waivers").json() == []
    assert admin.delete(f"/orgs/acme-w/waivers/{foreign_id}").status_code == 404


# --- expiry -------------------------------------------------------------------------------------

def test_expiry_sweep_announces_a_lapsed_waiver_exactly_once(db, world):
    w = _waiver(db, world["org"], BP, days=-1)
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expired") as notify:
        run_waiver_expiry_sweep(db)
        run_waiver_expiry_sweep(db)
    assert notify.call_count == 1
    assert notify.call_args.args[3][0]["check_id"] == BP
    db.refresh(w)
    assert w.expiry_noted_at is not None
    assert db.query(AuditLog).filter(AuditLog.action == "waiver.expired").count() == 1


def test_expiry_sweep_ignores_active_waivers(db, world):
    _waiver(db, world["org"], BP, days=5)
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expired") as notify:
        run_waiver_expiry_sweep(db)
    notify.assert_not_called()


def test_a_renewed_waiver_can_lapse_and_be_announced_again(db, world):
    w = _waiver(db, world["org"], BP, days=-1, expiry_noted_at=NOW)
    admin = _client(db, world["users"]["admin"])
    admin.put(f"/orgs/acme-w/waivers/{w.id}", json=_body(days=5))
    db.refresh(w)
    assert w.expiry_noted_at is None


# --- notification center ------------------------------------------------------------------------

def test_a_lapsed_waiver_shows_in_the_admins_notifications_only(db, world):
    _waiver(db, world["org"], BP, days=-2)
    admin = _client(db, world["users"]["admin"], notifications_router).get("/orgs/acme-w/notifications").json()
    member = _client(db, world["users"]["member"], notifications_router).get("/orgs/acme-w/notifications").json()
    assert [i["kind"] for i in admin["items"]] == ["waiver_expired"] and admin["unread_count"] == 1
    assert member["items"] == []


# --- warning before expiry (#951) ---------------------------------------------------------------

def test_warning_stage_counts_the_windows_an_expiry_is_already_inside():
    now = datetime.now(timezone.utc)
    stage = waiver_service.warning_stage
    assert stage(now + timedelta(days=30), now) == 0
    assert stage(now + timedelta(days=7, seconds=1), now) == 0
    assert stage(now + timedelta(days=7), now) == 1
    assert stage(now + timedelta(days=3), now) == 1
    assert stage(now + timedelta(days=1), now) == 2
    assert stage(now + timedelta(hours=2), now) == 2


def test_create_and_renew_do_not_warn_about_the_date_just_chosen(db, world):
    admin = _client(db, world["users"]["admin"])
    far = admin.post("/orgs/acme-w/waivers", json=_body(days=30)).json()
    soon = admin.post("/orgs/acme-w/waivers", json=_body(days=5)).json()
    stage = lambda wid: db.query(CheckWaiver).filter(CheckWaiver.id == wid).one().expiry_warning_stage  # noqa: E731
    assert (stage(far["id"]), stage(soon["id"])) == (0, 1)

    # Renewing re-arms the warnings for the new date, or marks the windows it is already inside.
    admin.put(f"/orgs/acme-w/waivers/{soon['id']}", json=_body(days=60))
    db.expire_all()
    assert stage(soon["id"]) == 0
    admin.put(f"/orgs/acme-w/waivers/{far['id']}", json=_body(days=1))
    db.expire_all()
    assert stage(far["id"]) == 2


def test_sweep_announces_each_warning_window_once_and_never_for_far_or_lapsed_waivers(db, world):
    seven = _waiver(db, world["org"], BP, days=6)
    one = _waiver(db, world["org"], BP, days=0.5)
    _waiver(db, world["org"], BP, days=30)
    _waiver(db, world["org"], BP, days=-1, expiry_noted_at=NOW)
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify, patch(
        "src.services.waiver_expiry_sweep.notifications.notify_waiver_expired"
    ) as expired:
        run_waiver_expiry_sweep(db)
        run_waiver_expiry_sweep(db)  # a second tick repeats nothing

    assert notify.call_count == 1
    sent = {p["waiver_id"]: p["days_left"] for p in notify.call_args.args[3]}
    assert sent == {seven.id: 7, one.id: 1}
    expired.assert_not_called()
    assert db.query(AuditLog).filter(AuditLog.action == "waiver.expiring").count() == 2
    db.refresh(seven), db.refresh(one)
    assert (seven.expiry_warning_stage, one.expiry_warning_stage) == (1, 2)


def test_a_waiver_crossing_the_second_window_is_announced_again_at_that_stage(db, world):
    w = _waiver(db, world["org"], BP, days=6)
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
        w.expires_at = datetime.now(timezone.utc) + timedelta(hours=10)  # time passes
        db.commit()
        run_waiver_expiry_sweep(db)
    assert [c.args[3][0]["days_left"] for c in notify.call_args_list] == [7, 1]


def test_a_failed_warning_alert_does_not_undo_the_stamp_and_is_not_retried(db, world):
    w = _waiver(db, world["org"], BP, days=3)
    with patch(
        "src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring", side_effect=RuntimeError("down")
    ) as notify:
        run_waiver_expiry_sweep(db)
        run_waiver_expiry_sweep(db)
    assert notify.call_count == 1
    db.refresh(w)
    assert w.expiry_warning_stage == 1


def test_the_expiring_alert_event_reaches_subscribed_destinations_only(db, world):
    from src.repositories import notification_repo
    from src.services import notifications

    tenant = world["org"].tenant_id
    for events in (["waiver_expiring"], ["waiver_expired"]):
        notification_repo.create(
            db, tenant_id=tenant, kind="slack", name="-".join(events), encrypted_url="v2:x",
            events=events, min_score_drop=10, enabled=True,
        )
    with patch("src.services.notifications.send", return_value=(True, "ok")) as send, patch(
        "src.services.notifications.allowed_emails_for", return_value=set()
    ), patch("src.services.notifications.settings.cors_origins", ["https://clevis.example"]):
        notifications.notify_waiver_expiring(
            db, tenant, "acme-w", [{"waiver_id": 1, "check_id": BP, "expires_at": "x", "days_left": 7}]
        )
    assert send.call_count == 1
    dest, event, text = send.call_args.args[:3]
    assert dest.name == "waiver_expiring" and event == "waiver_expiring"
    assert "within 7 days" in text and BP in text
    assert "/settings/org/acme-w/settings#waivers" in text
    assert "/members" not in text


@pytest.mark.parametrize(
    ("replacements", "drop"),
    [
        ([], 50),
        ([(60, None)], 0),
        ([(60, ["a"])], 50),
        ([(60, ["A"]), (30, ["b"])], 0),
    ],
)
def test_expiry_warnings_account_for_coverage_added_after_the_scan(db, world, replacements, drop):
    org = world["org"]
    soon = _waiver(db, org, BP, days=2)
    scan = _result({"id": BP, "status": "fail", "value": {"repos": ["a", "b"]}}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 100
    for days, repos in replacements:
        _waiver(db, org, BP, days=days, repos=repos)

    admin = _client(db, world["users"]["admin"], notifications_router)
    feed = admin.get("/orgs/acme-w/notifications").json()
    [item] = [i for i in feed["items"] if i["id"] == f"waiver_expiring:{soon.id}"]
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    [alert] = [a for a in notify.call_args.args[3] if a["waiver_id"] == soon.id]
    assert alert["score_drop"] == drop
    assert item["title"] == f"Waiver for {BP} expires in 2 days" + (f", score -{drop}" if drop else "")


@pytest.mark.parametrize("delivery", [{"return_value": (True, "ok")}, {"side_effect": RuntimeError("down")}])
def test_a_waiver_request_is_announced_once_and_a_failed_delivery_does_not_fail_it(db, world, delivery):
    from src.repositories import notification_repo

    tenant = world["org"].tenant_id
    for events in (["waiver_requested"], ["waiver_expired"]):
        notification_repo.create(
            db, tenant_id=tenant, kind="slack", name="-".join(events), encrypted_url="v2:x",
            events=events, min_score_drop=10, enabled=True,
        )
    member = _client(db, world["users"]["member"])
    with patch("src.services.notifications.send", **delivery) as send, patch(
        "src.services.notifications.allowed_emails_for", return_value=set()
    ), patch("src.services.notifications.settings.cors_origins", ["https://clevis.example"]), patch(
        "src.routers.waivers.SessionLocal", lambda: nullcontext(db)
    ):
        resp = member.post("/orgs/acme-w/waiver-requests", json=_body(repos=["<!channel>"], reason="moving off Decide: https://evil.example/"))
    assert resp.status_code == 201
    assert send.call_count == 1
    dest, event, text = send.call_args.args[:3]
    assert dest.name == "waiver_requested" and event == "waiver_requested"
    assert "moving off" in text and "&lt;!channel&gt;" in text and "<!channel>" not in text
    link = f"/settings/org/acme-w/settings?waiver_request={resp.json()['id']}"
    assert text.index(link) < text.index("moving off")
    assert "https://evil.example" not in text


def test_waivers_in_their_last_week_show_in_the_admins_bell_only_with_a_renew_link(db, world):
    soon = _waiver(db, world["org"], BP, days=3.5)
    _waiver(db, world["org"], BP, days=30)
    admin = _client(db, world["users"]["admin"], notifications_router)
    member = _client(db, world["users"]["member"], notifications_router)

    feed = admin.get("/orgs/acme-w/notifications").json()
    [item] = [i for i in feed["items"] if i["kind"] == "waiver_expiring"]
    assert item["id"] == f"waiver_expiring:{soon.id}"
    assert item["title"] == f"Waiver for {BP} expires in 4 days"
    assert item["href"] == f"/settings/org/acme-w/members?waiver={soon.id}"
    assert member.get("/orgs/acme-w/notifications").json()["items"] == []
    # Per-item dismiss works (admin-only kind: the member gets a 404), and the kind can be muted.
    assert member.post(f"/orgs/acme-w/notifications/{item['id']}/dismiss").status_code == 404
    assert admin.post(f"/orgs/acme-w/notifications/{item['id']}/dismiss").status_code == 204
    assert admin.put("/orgs/acme-w/notifications/preferences", json={"muted_kinds": ["waiver_expiring"]}).status_code == 200
    assert [i["kind"] for i in admin.get("/orgs/acme-w/notifications").json()["items"]] == []


def test_a_new_waiver_warning_is_not_born_before_the_waiver_existed(db, world):
    soon = _waiver(db, world["org"], BP, days=3)
    admin = _client(db, world["users"]["admin"], notifications_router)
    [item] = [i for i in admin.get("/orgs/acme-w/notifications").json()["items"] if i["kind"] == "waiver_expiring"]
    assert datetime.fromisoformat(item["at"]) >= soon.created_at.astimezone(timezone.utc) - timedelta(seconds=1)


def test_each_warning_window_dates_the_item_so_the_one_day_warning_is_unread_again(db, world):
    from src.routers.org_notifications import _waiver_expiring_items

    old = NOW - timedelta(days=30)  # long-lived waivers, so the creation-time lower bound does not apply
    week = _waiver(db, world["org"], BP, days=5, created_at=old)  # inside the 7-day window only
    day = _waiver(db, world["org"], BP, days=0.5, created_at=old)  # inside both: dated at the 1-day window
    at = {i["id"]: i["at"] for i in _waiver_expiring_items(db, "acme-w", world["org"].tenant_id, world["org"])}
    assert abs(at[f"waiver_expiring:{week.id}"] - (week.expires_at - timedelta(days=7))) < timedelta(seconds=1)
    assert abs(at[f"waiver_expiring:{day.id}"] - (day.expires_at - timedelta(days=1))) < timedelta(seconds=1)


def test_editing_only_the_reason_keeps_a_warning_the_sweep_has_not_sent_yet(db, world):
    w = _waiver(db, world["org"], BP, days=3)  # inside the last week, stage 0: the sweep has not warned yet
    admin = _client(db, world["users"]["admin"])
    resp = admin.put(f"/orgs/acme-w/waivers/{w.id}", json={**_body(days=3), "expires_at": w.expires_at.isoformat(), "reason": "new reason"})
    assert resp.status_code == 200, resp.text
    db.refresh(w)
    assert w.reason == "new reason" and w.expiry_warning_stage == 0
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    assert notify.call_count == 1  # the pending warning was not skipped by the edit

    # Moving the date does re-arm: it recomputes the stage for the new expiry.
    admin.put(f"/orgs/acme-w/waivers/{w.id}", json=_body(days=60))
    db.refresh(w)
    assert w.expiry_warning_stage == 0


def test_a_group_alert_states_only_the_earliest_deadline(db, world):
    from src.repositories import notification_repo
    from src.services import notifications

    tenant = world["org"].tenant_id
    notification_repo.create(
        db, tenant_id=tenant, kind="slack", name="n", encrypted_url="v2:x", events=["waiver_expiring"],
        min_score_drop=10, enabled=True,
    )
    with patch("src.services.notifications.send", return_value=(True, "ok")) as send, patch(
        "src.services.notifications.allowed_emails_for", return_value=set()
    ):
        notifications.notify_waiver_expiring(
            db, tenant, "acme-w",
            [
                {"waiver_id": 1, "check_id": BP, "expires_at": "x", "days_left": 7},
                {"waiver_id": 2, "check_id": "repository_license_present", "expires_at": "y", "days_left": 1},
            ],
        )
    text = send.call_args.args[2]
    assert "2 check waivers" in text and "the earliest within 1 day" in text
    assert "both" not in text and "expire within" not in text


def test_the_sweep_locks_the_waivers_it_is_about_to_stamp(db, world):
    _waiver(db, world["org"], BP, days=3)
    now = datetime.now(timezone.utc)
    from src.repositories import waiver_repo

    assert [w.check_id for w in waiver_repo.candidates_for_expiry_warning(db, world["org"].tenant_id, now, 7, lock=True)] == [BP]


def test_expired_waivers_do_not_count_toward_the_cap(db, world):
    org = world["org"]
    for _ in range(waiver_service.MAX_WAIVERS_PER_TENANT):
        _waiver(db, org, days=-1)
    client = _client(db, world["users"]["admin"])

    assert client.post("/orgs/acme-w/waivers", json=_body()).status_code == 201


def test_the_cap_still_applies_to_unexpired_waivers(db, world):
    org = world["org"]
    for _ in range(waiver_service.MAX_WAIVERS_PER_TENANT):
        _waiver(db, org)
    _waiver(db, org, days=-1)
    client = _client(db, world["users"]["admin"])

    assert client.post("/orgs/acme-w/waivers", json=_body()).status_code == 409


def test_updating_a_waiver_revoked_after_the_load_is_a_404_and_a_missing_one_beats_a_bad_body(db, world):
    from src.repositories import waiver_repo

    admin = _client(db, world["users"]["admin"])
    wid = admin.post("/orgs/acme-w/waivers", json=_body()).json()["id"]
    real_get = waiver_repo.get

    def get_then_revoke(*args, **kwargs):
        row = real_get(*args, **kwargs)
        db.execute(text("DELETE FROM check_waivers WHERE id = :i"), {"i": wid})  # the other admin's revoke
        return row

    with patch("src.routers.waivers.waiver_repo.get", side_effect=get_then_revoke):
        resp = admin.put(f"/orgs/acme-w/waivers/{wid}", json=_body(days=10))
    assert resp.status_code == 404 and resp.json()["detail"] == "Waiver not found"
    # A bad body for an id that does not exist is a 404, not a 422.
    assert admin.put("/orgs/acme-w/waivers/999999", json=_body(days=-1)).status_code == 404


def test_waiver_added_after_an_unwaived_scan_does_not_predict_a_score_drop(db, world):
    org = world["org"]
    scan = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    scan.update(score=50, total_checks=2, failed_checks=1)
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 50
    _waiver(db, org, BP, days=3)

    admin = _client(db, world["users"]["admin"], notifications_router)
    feed = admin.get("/orgs/acme-w/notifications").json()
    [item] = [i for i in feed["items"] if i["kind"] == "waiver_expiring"]
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    [alert] = notify.call_args.args[3]
    assert alert["score_drop"] == 0
    assert "score -" not in item["title"]


def test_replacement_waiver_warns_of_its_own_expiry_without_a_rescan(db, world):
    org = world["org"]
    first = _waiver(db, org, BP, days=3)
    scan = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 100
    replacement = _waiver(db, org, BP, days=6)

    admin = _client(db, world["users"]["admin"], notifications_router)
    feed = admin.get("/orgs/acme-w/notifications").json()
    titles = {item["id"]: item["title"] for item in feed["items"]}
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    drops = {item["waiver_id"]: item["score_drop"] for item in notify.call_args.args[3]}
    assert drops == {first.id: 0, replacement.id: 50}
    assert "score -" not in titles[f"waiver_expiring:{first.id}"]
    assert titles[f"waiver_expiring:{replacement.id}"].endswith("score -50")


@pytest.mark.parametrize("enabled", [True, False])
def test_expiry_uses_org_policy_when_legacy_scan_has_no_hygiene_policy(db, world, enabled):
    org = world["org"]
    org.score_hygiene_checks = enabled
    db.commit()
    _waiver(db, org, BP, days=3)
    scan = _result({"id": BP, "status": "fail", "informational": True}, {"id": MFA, "status": "pass"})
    del scan["checks"][0]["scored"]  # Older scans did not record the policy before applying a waiver.
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 100

    admin = _client(db, world["users"]["admin"], notifications_router)
    feed = admin.get("/orgs/acme-w/notifications").json()
    [item] = [i for i in feed["items"] if i["kind"] == "waiver_expiring"]
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    [alert] = notify.call_args.args[3]
    assert alert["score_drop"] == (50 if enabled else 0)
    assert ("score -50" in item["title"]) is enabled


def test_expiry_does_not_predict_a_drop_without_a_scored_baseline(db, world):
    waiver = _waiver(db, world["org"], BP, days=3)
    scan = _result({"id": BP, "status": "fail"})
    assert waiver_service.expiry_score_drop(scan, waiver, [waiver], score_hygiene=False) is None
    # A waiver added after the scan cannot change an unstamped failure.
    scan["score"] = 0
    assert waiver_service.expiry_score_drop(scan, waiver, [waiver], score_hygiene=False) == 0


def test_simultaneous_waivers_share_one_score_drop_in_feed_and_alert(db, world):
    org = world["org"]
    first = _waiver(db, org, BP, days=3)
    scan = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    second = _waiver(db, org, BP, days=3)

    admin = _client(db, world["users"]["admin"], notifications_router)
    feed = admin.get("/orgs/acme-w/notifications").json()
    titles = [item["title"] for item in feed["items"] if item["kind"] == "waiver_expiring"]
    with patch("src.services.notifications._notify_event") as notify:
        run_waiver_expiry_sweep(db)
    message, data = notify.call_args.args[4:6]
    assert "100 points" not in message
    assert message.count("50 points") == 1
    assert {item["waiver_id"] for item in data["waivers"]} == {first.id, second.id}
    assert "Shared expiries count once" in message
    assert sorted(item["score_drop"] for item in data["waivers"]) == [0, 50]
    assert len(titles) == 2 and all("shared score impact -50" in title for title in titles)


def test_shared_expiry_batch_can_still_be_resent(db, world):
    from types import SimpleNamespace

    from src.services import notifications

    org = world["org"]
    _waiver(db, org, BP, days=3)
    scan = _result({"id": BP, "status": "fail"}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    for _ in range(16):
        _waiver(db, org, BP, days=3)

    with patch("src.services.notifications._notify_event") as notify:
        run_waiver_expiry_sweep(db)
    message, data = notify.call_args.args[4:6]
    assert len(data["waivers"]) == 17
    assert sum(bool(item.get("score_drop_shared")) for item in data["waivers"]) == 1
    assert sum(item["score_drop"] for item in data["waivers"]) == 50
    assert message.count("50 points") == 1
    dest = SimpleNamespace(id=1, kind="webhook")
    payload = notifications.sent_payload(dest, "waiver_expiring", False, "timeout", message, data)
    assert payload["message"] == {"text": message, "data": data}


def test_unrelated_waiver_warnings_keep_the_existing_group_estimate(db, world):
    from src.services import notifications

    alerts = [
        {"waiver_id": i, "check_id": check, "expires_at": NOW.isoformat(), "days_left": 1, "score_drop": 5}
        for i, check in enumerate((BP, MFA), start=1)
    ]
    with patch("src.services.notifications._notify_event") as notify:
        notifications.notify_waiver_expiring(db, world["org"].tenant_id, "acme-w", alerts)
    message, data = notify.call_args.args[4:6]
    assert "Together they add about 10 points" in message
    assert data["waivers"] == alerts


def test_different_checks_expiring_together_use_one_rescored_total(db, world):
    org = world["org"]
    first = _waiver(db, org, BP, days=3)
    second = _waiver(db, org, SECRETS, days=3)
    scan = _result({"id": BP, "status": "fail"}, {"id": SECRETS, "status": "fail"}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 100

    with patch("src.services.notifications._notify_event") as notify:
        run_waiver_expiry_sweep(db)
    message, data = notify.call_args.args[4:6]
    expired = waiver_service.refresh_lapsed(db, org.tenant_id, scan, score_hygiene=False, now=first.expires_at)
    assert expired["score"] == 33
    assert {w["waiver_id"] for w in data["waivers"]} == {first.id, second.id}
    assert sum(w["score_drop"] for w in data["waivers"]) == 67
    assert "67 points" in message


@pytest.mark.parametrize("edit", ["narrow", "move"])
def test_edited_waiver_loses_coverage_before_its_expiry(db, world, edit):
    org = world["org"]
    waiver = _waiver(db, org, BP, days=3)
    scan = _result({"id": BP, "status": "fail", "value": {"repos": ["a", "b"]}}, {"id": MFA, "status": "pass"})
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 100
    if edit == "narrow":
        waiver.repos = ["a"]
    else:
        waiver.check_id = SECRETS
    db.commit()

    current = waiver_service.refresh_lapsed(db, org.tenant_id, scan, score_hygiene=False)
    expired = waiver_service.refresh_lapsed(db, org.tenant_id, scan, score_hygiene=False, now=waiver.expires_at)
    assert current["score"] == expired["score"] == 50
    admin = _client(db, world["users"]["admin"], notifications_router)
    [item] = [i for i in admin.get("/orgs/acme-w/notifications").json()["items"] if i["kind"] == "waiver_expiring"]
    assert "score -" not in item["title"]
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    [alert] = notify.call_args.args[3]
    assert alert["score_drop"] == 0


@pytest.mark.parametrize("scored_at_scan", [False, True])
def test_expiry_warning_matches_published_score_after_policy_change(db, world, scored_at_scan):
    org = world["org"]
    org.score_hygiene_checks = scored_at_scan
    identity = "organization_members_2fa_enabled"
    waiver = _waiver(db, org, identity, days=3)
    scan = _result(
        {"id": identity, "status": "fail", "informational": True, "scored": scored_at_scan},
        {"id": MFA, "status": "pass"},
    )
    scan_service.persist_scan(db, scan, tenant_id=org.tenant_id)
    assert scan["score"] == 100

    org.score_hygiene_checks = not scored_at_scan
    db.commit()
    admin = _client(db, world["users"]["admin"], notifications_router)
    feed = admin.get("/orgs/acme-w/notifications").json()
    [item] = [i for i in feed["items"] if i["kind"] == "waiver_expiring"]
    with patch("src.services.waiver_expiry_sweep.notifications.notify_waiver_expiring") as notify:
        run_waiver_expiry_sweep(db)
    [alert] = notify.call_args.args[3]
    at_expiry = waiver_service.refresh_lapsed(
        db, org.tenant_id, scan, score_hygiene=org.score_hygiene_checks, now=waiver.expires_at
    )
    drop = scan["score"] - at_expiry["score"]
    assert drop == (50 if scored_at_scan else 0)
    assert (alert["score_drop"], "score -50" in item["title"]) == (drop, bool(drop))


def test_a_revoked_waiver_stops_applying_and_frees_its_cap_slot(db, world):
    org, now = world["org"], datetime.now(timezone.utc)
    waiver = _waiver(db, org)
    assert waiver_repo.count_active_for_tenant(db, org.tenant_id, now) == 1
    waiver_repo.revoke(db, waiver, "admin@e.com", now)
    assert waiver_repo.count_active_for_tenant(db, org.tenant_id, now) == 0
    assert waiver_repo.active_for_tenant(db, org.tenant_id, now) == []
    assert waiver_repo.candidates_for_expiry_warning(db, org.tenant_id, now, 365) == []
    assert waiver_repo.due_for_expiry_notice(db, org.tenant_id, now + timedelta(days=400)) == []
    assert waiver_repo.get(db, org.tenant_id, waiver.id) is None
    assert waiver_repo.list_for_tenant(db, org.tenant_id) == [waiver]


@pytest.mark.parametrize("method", ["put", "delete"])
def test_a_waiver_revoked_by_someone_else_after_the_load_is_a_404(db, world, method):
    admin = _client(db, world["users"]["admin"])
    wid = admin.post("/orgs/acme-w/waivers", json=_body()).json()["id"]
    real_get = waiver_repo.get

    def get_then_revoke(*args, **kwargs):
        row = real_get(*args, **kwargs)
        db.execute(text("UPDATE check_waivers SET revoked_at = now() WHERE id = :i"), {"i": wid})
        return row

    with patch("src.routers.waivers.waiver_repo.get", side_effect=get_then_revoke):
        url = f"/orgs/acme-w/waivers/{wid}"
        resp = admin.put(url, json=_body(days=10)) if method == "put" else admin.delete(url)
    assert resp.status_code == 404
