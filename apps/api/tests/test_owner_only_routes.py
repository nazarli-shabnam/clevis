"""Workspace-admin-only enforcement for jobs/audit/tokens (instance-wide data with no
per-org column to scope by), plus auth enforcement for the actions-cache routes.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core._crypto import encrypt_job_token
from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.routers.actions_cache import router as cache_router
from src.routers.audit import router as audit_router
from src.routers.jobs import router as jobs_router
from src.routers.tokens import router as tokens_router

_OWNER = UserOut(id=1, email="owner@example.com", name=None, is_workspace_admin=True)
_NON_OWNER = UserOut(id=2, email="member@example.com", name=None, is_workspace_admin=False)


def _client(router, db, user, prefix=""):
    app = FastAPI()
    app.include_router(router, prefix=prefix)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    # Overriding require_auth skips its SET app.user_id side effect that RLS depends on; set it directly.
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


# ── jobs ──────────────────────────────────────────────────────────────────────

def test_jobs_owner_ok(db):
    resp = _client(jobs_router, db, _OWNER, prefix="/jobs").get("/jobs")
    assert resp.status_code == 200
    assert resp.json() == []


def test_jobs_non_owner_forbidden(db):
    resp = _client(jobs_router, db, _NON_OWNER, prefix="/jobs").get("/jobs")
    assert resp.status_code == 403


def test_single_clear_job_readable_by_the_user_who_enqueued_it(db):
    # GET /jobs/{id} is only require_auth (the cache-clear panel polls it), but scoped to
    # the job's own `actor` -- a non-workspace-admin who enqueued the clear can read it.
    db.execute(
        text(
            "INSERT INTO jobs (id, job_type, payload, status, result) VALUES "
            "(9991, 'github.clear_actions_cache', '{\"actor\": \"member@example.com\"}', "
            "'done', '{\"ok\": true, \"deleted\": 2}')"
        )
    )
    resp = _client(jobs_router, db, _NON_OWNER, prefix="/jobs").get("/jobs/9991")
    assert resp.status_code == 200
    assert resp.json()["status"] == "done"


def test_single_job_hidden_from_a_different_user(db):
    db.execute(
        text(
            "INSERT INTO jobs (id, job_type, payload, status) VALUES "
            "(9992, 'github.clear_actions_cache', '{\"actor\": \"someone-else@example.com\"}', 'done')"
        )
    )
    resp = _client(jobs_router, db, _NON_OWNER, prefix="/jobs").get("/jobs/9992")
    assert resp.status_code == 404


@pytest.mark.parametrize("payload", ["not json", "[]", "null"])
def test_single_job_with_an_unreadable_payload_belongs_to_nobody(db, payload):
    # A payload that is not a JSON object names no owner, so nobody may read the job by id.
    db.execute(
        text("INSERT INTO jobs (id, job_type, payload, status) VALUES (9994, 'github.clear_actions_cache', :p, 'done')"),
        {"p": payload},
    )
    resp = _client(jobs_router, db, _NON_OWNER, prefix="/jobs").get("/jobs/9994")
    assert resp.status_code == 404


def test_single_job_of_a_non_self_readable_type_is_404(db):
    db.execute(
        text(
            "INSERT INTO jobs (id, job_type, payload, status) VALUES "
            "(9993, 'github.backfill_repo_events', '{\"actor\": \"member@example.com\"}', 'done')"
        )
    )
    resp = _client(jobs_router, db, _NON_OWNER, prefix="/jobs").get("/jobs/9993")
    assert resp.status_code == 404


def test_single_job_unknown_id_is_404(db):
    resp = _client(jobs_router, db, _NON_OWNER, prefix="/jobs").get("/jobs/424242")
    assert resp.status_code == 404


# ── audit ─────────────────────────────────────────────────────────────────────

def test_audit_owner_ok(db):
    resp = _client(audit_router, db, _OWNER, prefix="/audit").get("/audit")
    assert resp.status_code == 200
    assert resp.json() == []


def test_audit_non_owner_forbidden(db):
    resp = _client(audit_router, db, _NON_OWNER, prefix="/audit").get("/audit")
    assert resp.status_code == 403


def test_audit_actions_lists_each_distinct_action_once_sorted(db):
    from src.repositories import audit_repo, org_repo

    # audit_logs RLS is strict on app.tenant_id, so rows need a tenant to be written (and read back).
    tenant_id = org_repo.get_or_create(db, github_login="acme").tenant_id
    for action in ("token.save", "config.update", "token.save", "cache.clear.queued"):
        audit_repo.write(db, "owner@example.com", action, "acme", {}, tenant_id=tenant_id)
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))

    resp = _client(audit_router, db, _OWNER, prefix="/audit").get("/audit/actions")

    assert resp.status_code == 200
    actions = resp.json()
    # audit_repo.write commits, so rows from other tests/dev data may also be present.
    assert actions == sorted(set(actions))
    assert {"cache.clear.queued", "config.update", "token.save"} <= set(actions)


def test_audit_actions_non_owner_forbidden(db):
    resp = _client(audit_router, db, _NON_OWNER, prefix="/audit").get("/audit/actions")
    assert resp.status_code == 403


# ── tokens ────────────────────────────────────────────────────────────────────

def test_tokens_list_owner_ok(db):
    resp = _client(tokens_router, db, _OWNER, prefix="/tokens").get("/tokens")
    assert resp.status_code == 200
    assert resp.json() == []


def test_tokens_list_non_owner_forbidden(db):
    resp = _client(tokens_router, db, _NON_OWNER, prefix="/tokens").get("/tokens")
    assert resp.status_code == 403


def test_tokens_resolve_non_owner_forbidden(db):
    resp = _client(tokens_router, db, _NON_OWNER, prefix="/tokens").post(
        "/tokens/resolve", json={"org": "acme"}
    )
    assert resp.status_code == 403


def test_tokens_resolve_writes_audit_log(db):
    from src.core.db import AuditLog

    # No org "acme", so the token falls back to _OWNER's personal tenant, which needs a real users row.
    db.add(User(id=_OWNER.id, email=_OWNER.email, name=None, password_hash=None, is_workspace_admin=True))
    db.commit()

    client = _client(tokens_router, db, _OWNER, prefix="/tokens")
    client.put("/tokens/acme", json={"token": "ghp_test", "label": "acme"})

    resp = client.post("/tokens/resolve", json={"org": "acme"})
    assert resp.status_code == 200
    assert resp.json()["token"] == "ghp_test"

    logs = db.query(AuditLog).filter(AuditLog.action == "token.resolve").all()
    assert len(logs) == 1
    assert logs[0].actor == _OWNER.email
    assert logs[0].target == "acme"


def test_tokens_resolve_reports_a_token_the_current_key_cannot_decrypt(db):
    from src.core.db import AuditLog, SavedToken

    db.add(SavedToken(org="acme", label="acme", encrypted_token=encrypt_job_token("ghp_test", "some-other-key-entirely")))
    db.commit()

    resp = _client(tokens_router, db, _OWNER, prefix="/tokens").post("/tokens/resolve", json={"org": "acme"})

    assert resp.status_code == 409
    assert "JOB_SECRET_KEY" in resp.json()["detail"]
    assert db.query(AuditLog).filter(AuditLog.action == "token.resolve").count() == 0  # nothing was revealed


# ── actions cache ─────────────────────────────────────────────────────────────

def test_personal_actions_cache_requires_auth(db):
    app = FastAPI()
    app.include_router(cache_router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).post(
        "/me/repos/acme/widget/actions-caches", json={"token": "ghp_test"}
    )
    assert resp.status_code == 401
