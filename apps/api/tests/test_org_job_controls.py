"""Retry state on jobs, cancelling a queued job, retrying a failed backfill, and the paused-sync status (#1406)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, Job, User, get_db
from src.repositories import job_repo, org_membership_repo, org_repo
from src.routers.org_activity import router
from src.schemas.job import JobOut
from src.services import job_backoff
from src.services.sweep_lock import has_blocking_job
from src.services.token_resolution import NoGitHubTokenAvailable

EVENTS = "github.backfill_repo_events"
ALERTS = "github.backfill_security_alerts"
RECONCILE = "github.reconcile_org_membership"


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member", "other_admin"):
        u = User(email=f"{name}@e.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    acme = org_repo.get_or_create(db, github_login="acme")
    globex = org_repo.get_or_create(db, github_login="globex")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["member"].id, role="member")
    org_membership_repo.get_or_create(db, org_id=globex.id, user_id=users["other_admin"].id, role="admin")
    return {"users": users, "acme": acme, "globex": globex}


def _client(db, user: User):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _job(db, tenant_id, job_type=EVENTS, status="queued", result=None, retry_count=0, age=None, payload=None):
    jid = job_repo.enqueue(
        db, job_type, payload or {"tenant_id": tenant_id, "account_login": "acme", "account_type": "Organization", "token": "SECRET"},
        tenant_id=tenant_id,
    )
    values = {"status": status, "result": result, "retry_count": retry_count}
    if age is not None:
        values["updated_at"] = datetime.now(timezone.utc) - age
    db.query(Job).filter(Job.id == jid).update(values)
    db.commit()
    return jid


# --- retry state -------------------------------------------------------------


def test_a_requeued_job_reports_its_attempt_and_when_it_is_tried_again(db, world):
    jid = _job(db, world["acme"].tenant_id, retry_count=2, result="502 from GitHub")
    job = db.get(Job, jid)

    out = JobOut.model_validate(job)

    assert (out.retry_count, out.max_retries) == (2, job_backoff.MAX_RETRIES)
    assert out.next_attempt_at == job.updated_at + timedelta(seconds=120)
    assert out.can_cancel and not out.can_retry


def test_only_a_requeued_job_has_a_next_attempt(db, world):
    first = JobOut.model_validate(db.get(Job, _job(db, world["acme"].tenant_id)))
    failed = JobOut.model_validate(db.get(Job, _job(db, world["acme"].tenant_id, status="failed", retry_count=3)))

    assert first.next_attempt_at is None and failed.next_attempt_at is None
    assert failed.can_retry and not failed.can_cancel


def test_the_backoff_matches_the_workers_claim_rule():
    assert [job_backoff.backoff_seconds(n) for n in (1, 2, 3, 4, 5)] == [60, 120, 240, 480, 480]


# --- cancel ------------------------------------------------------------------


def test_an_org_admin_cancels_a_queued_job_and_its_token_is_scrubbed(db, world):
    jid = _job(db, world["acme"].tenant_id)

    resp = _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{jid}/cancel")

    assert resp.status_code == 200
    assert resp.json()["status"] == "failed" and resp.json()["result"].startswith("cancelled by admin@e.com")
    assert "token" not in json.loads(db.get(Job, jid).payload)
    assert db.query(AuditLog).filter(AuditLog.action == "job.cancelled").count() == 1


def test_a_job_that_already_started_cannot_be_cancelled(db, world):
    jid = _job(db, world["acme"].tenant_id, status="processing")

    resp = _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{jid}/cancel")

    assert resp.status_code == 409
    assert db.get(Job, jid).status == "processing"


def test_cancel_is_for_org_admins_and_their_own_jobs_only(db, world):
    mine = _job(db, world["acme"].tenant_id)
    theirs = _job(db, world["globex"].tenant_id)

    assert _client(db, world["users"]["member"]).post(f"/orgs/acme/jobs/{mine}/cancel").status_code == 403
    assert _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{theirs}/cancel").status_code == 404
    assert db.get(Job, theirs).status == "queued"


def test_a_cancelled_backfill_does_not_hold_the_sweep_off(db, world):
    tenant_id = world["acme"].tenant_id
    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    jid = _job(db, tenant_id)
    _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{jid}/cancel")
    assert has_blocking_job(db, EVENTS, tenant_id, cutoff) is False

    _job(db, tenant_id, status="failed", result="boom")
    assert has_blocking_job(db, EVENTS, tenant_id, cutoff) is True


# --- retry now ---------------------------------------------------------------


@pytest.fixture()
def token(monkeypatch):
    monkeypatch.setattr("src.services.job_retry.resolve_org_token", lambda *a, **k: "ghs_fresh")


def test_retry_enqueues_a_fresh_job_for_a_failed_backfill(db, world, token):
    tenant_id = world["acme"].tenant_id
    failed = _job(db, tenant_id, status="failed", result="502")

    resp = _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{failed}/retry")

    assert resp.status_code == 201
    body = resp.json()
    assert body["id"] != failed and body["status"] == "queued" and body["job_type"] == EVENTS
    payload = json.loads(db.get(Job, body["id"]).payload)
    assert payload["account_login"] == "acme" and payload["tenant_id"] == tenant_id and payload["token"] != "SECRET"
    assert db.get(Job, failed).status == "failed"  # the record of the failure stays
    assert db.query(AuditLog).filter(AuditLog.action == "job.retried").count() == 1


def test_retry_reruns_a_failed_membership_reconcile(db, world, token):
    failed = _job(db, world["acme"].tenant_id, RECONCILE, status="failed", result="503", payload={"org_login": "acme", "tenant_id": 1})

    resp = _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{failed}/retry")

    assert resp.status_code == 201
    assert json.loads(db.get(Job, resp.json()["id"]).payload)["org_login"] == "acme"


@pytest.mark.parametrize("make", [
    lambda db, w: _job(db, w["acme"].tenant_id, status="queued"),
    lambda db, w: _job(db, w["acme"].tenant_id, "github.clear_actions_cache", status="failed", result="x"),
])
def test_retry_refuses_a_job_that_is_not_a_failed_backfill_or_reconcile(db, world, token, make):
    jid = make(db, world)

    assert _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{jid}/retry").status_code == 409


def test_retry_refuses_while_the_same_kind_of_job_is_active(db, world, token):
    tenant_id = world["acme"].tenant_id
    failed = _job(db, tenant_id, status="failed", result="502")
    _job(db, tenant_id, status="processing")

    assert _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{failed}/retry").status_code == 409


def test_retry_explains_when_no_installation_token_is_available(db, world, monkeypatch):
    def refuse(*a, **k):
        raise NoGitHubTokenAvailable("no installation")

    monkeypatch.setattr("src.services.job_retry.resolve_org_token", refuse)
    failed = _job(db, world["acme"].tenant_id, status="failed", result="502")

    resp = _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{failed}/retry")

    assert resp.status_code == 409 and "no installation" in resp.json()["detail"]


def test_retry_is_for_org_admins_and_their_own_jobs_only(db, world, token):
    mine = _job(db, world["acme"].tenant_id, status="failed", result="x")
    theirs = _job(db, world["globex"].tenant_id, status="failed", result="x")

    assert _client(db, world["users"]["member"]).post(f"/orgs/acme/jobs/{mine}/retry").status_code == 403
    assert _client(db, world["users"]["admin"]).post(f"/orgs/acme/jobs/{theirs}/retry").status_code == 404


# --- paused sync status --------------------------------------------------------


def test_sync_status_lists_a_failed_sync_with_when_the_sweep_tries_again(db, world):
    tenant_id = world["acme"].tenant_id
    jid = _job(db, tenant_id, EVENTS, status="failed", result="502 from GitHub", age=timedelta(hours=1))

    resp = _client(db, world["users"]["admin"]).get("/orgs/acme/sync-status")

    assert resp.status_code == 200
    (row,) = resp.json()
    assert row["job_id"] == jid and row["job_type"] == EVENTS and row["error"] == "502 from GitHub" and row["can_retry"]
    failed_at = datetime.fromisoformat(row["failed_at"])
    # default gap-heal window is 6 hours
    assert datetime.fromisoformat(row["next_automatic_retry_at"]) == failed_at + timedelta(hours=6)


def test_sync_status_is_empty_when_nothing_is_paused(db, world):
    tenant_id = world["acme"].tenant_id
    _job(db, tenant_id, EVENTS, status="failed", result="old", age=timedelta(hours=7))  # past the 6 h window
    _job(db, tenant_id, RECONCILE, status="failed", result="installation token expired: waited too long", age=timedelta(hours=1))
    _job(db, tenant_id, ALERTS, status="failed", result="x", age=timedelta(hours=2))
    _job(db, tenant_id, ALERTS, status="done")  # a newer success clears the failure

    assert _client(db, world["users"]["admin"]).get("/orgs/acme/sync-status").json() == []


def test_a_newer_cancelled_job_does_not_hide_the_failure_that_still_pauses_the_sweep(db, world):
    tenant_id = world["acme"].tenant_id
    blocker = _job(db, tenant_id, EVENTS, status="failed", result="502", age=timedelta(hours=1))
    _job(db, tenant_id, EVENTS, status="failed", result="installation token expired: waited too long")

    (row,) = _client(db, world["users"]["admin"]).get("/orgs/acme/sync-status").json()

    assert row["job_id"] == blocker


def test_sync_status_is_for_org_admins(db, world):
    assert _client(db, world["users"]["member"]).get("/orgs/acme/sync-status").status_code == 403
