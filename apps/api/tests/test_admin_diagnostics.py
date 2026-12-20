"""Workspace-admin diagnostics (#1410): each check's status from the facts it reads, and who may call it."""

import time
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import httpx
import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.db import get_db
from src.core.rate_limit import _account_buckets, _buckets
from src.routers.admin_diagnostics import router as diagnostics_router
from src.routers.auth import router as auth_router
from src.routers.webhooks import SUBSCRIBED_EVENT_TYPES
from src.services import app_permissions, diagnostics

PASSWORD = "supersecret1234"


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _buckets.clear()
    _account_buckets.clear()
    yield
    _buckets.clear()
    _account_buckets.clear()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.include_router(diagnostics_router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _by_id(checks):
    return {c.id: asdict(c) for c in checks}


# --- who may read it -----------------------------------------------------------------------------------------------


def test_only_a_workspace_admin_can_read_diagnostics(client):
    assert client.get("/admin/diagnostics").status_code == 401
    token = client.post("/auth/setup", json={"email": "root@example.com", "password": PASSWORD}).json()["access_token"]
    member = client.post("/auth/register", json={"email": "m@example.com", "password": PASSWORD}).json()["access_token"]

    assert client.get("/admin/diagnostics", headers={"Authorization": f"Bearer {member}"}).status_code == 403
    resp = client.get("/admin/diagnostics", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200
    ids = [c["id"] for c in resp.json()]
    assert {"rls", "migrations", "worker", "secrets", "github_app"} <= set(ids)
    assert all(c["status"] in {"ok", "warn", "fail", "unknown"} and c["summary"] for c in resp.json())


def test_one_check_failing_does_not_hide_the_others(db):
    with patch("src.services.diagnostics._secrets", side_effect=RuntimeError("boom")):
        ids = [c["id"] for c in diagnostics.run(db)]
    assert "secrets" not in ids and "rls" in ids and "migrations" in ids


# --- RLS -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("result,status", [(("clevis_api", False), "ok"), (("postgres", True), "warn"), (None, "unknown")])
def test_rls_status_follows_the_database_role(result, status):
    with patch("src.services.diagnostics.rls_posture.rls_bypassed", return_value=result):
        check = diagnostics._rls()
    assert check.status == status
    if status == "warn":
        assert "API_DB_PASSWORD" in check.hint


# --- migrations ----------------------------------------------------------------------------------------------------


def _db_at(*revisions):
    # A stand-in session: the real API role is not allowed to create or rewrite alembic_version, and CI tests run as it.
    db = MagicMock()
    db.execute.return_value.all.return_value = [(r,) for r in revisions]
    return db


def test_the_database_at_the_code_head_is_ok_and_a_stale_one_fails():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from pathlib import Path

    config = Config()
    config.set_main_option("script_location", str(Path(diagnostics.__file__).resolve().parents[2] / "alembic"))
    (head,) = ScriptDirectory.from_config(config).get_heads()

    assert diagnostics._migrations(_db_at(head)).status == "ok"

    check = diagnostics._migrations(_db_at("0001_old"))
    assert check.status == "fail" and "0001_old" in check.summary and "alembic upgrade head" in check.hint


def test_a_refused_migration_read_is_unknown_and_leaves_the_session_usable(db):
    with patch("src.services.diagnostics.text", return_value=text("SELECT version_num FROM no_such_table_1410")):
        check = diagnostics._migrations(db)
    assert check.status == "unknown"
    assert db.execute(text("SELECT 1")).scalar() == 1  # the failed read did not abort the transaction


# --- worker and stream ---------------------------------------------------------------------------------------------


def _redis(*, length=0, groups=None, heartbeat=None):
    client = MagicMock()
    client.xlen.return_value = length
    client.xinfo_groups.return_value = groups if groups is not None else [{"name": "event_processors", "pending": 0, "lag": 0}]
    client.get.return_value = heartbeat
    return client


def test_a_missing_consumer_heartbeat_is_a_failure_and_a_fresh_one_is_ok(db):
    with patch("src.services.diagnostics.get_redis_client", return_value=_redis(heartbeat=None)):
        down = _by_id(diagnostics._stream(db))
    with patch("src.services.diagnostics.get_redis_client", return_value=_redis(heartbeat=str(time.time() - 5))):
        up = _by_id(diagnostics._stream(db))

    assert down["consumer"]["status"] == "fail" and up["consumer"]["status"] == "ok"


@pytest.mark.parametrize("lag,status", [(0, "ok"), (150, "warn"), (9000, "fail")])
def test_stream_lag_sets_the_stream_status(db, lag, status):
    client = _redis(groups=[{"name": "event_processors", "pending": 0, "lag": lag}], heartbeat=str(time.time()))
    with patch("src.services.diagnostics.get_redis_client", return_value=client):
        assert _by_id(diagnostics._stream(db))["stream"]["status"] == status


def test_an_unreachable_redis_fails_the_stream_and_leaves_the_consumer_unknown(db):
    client = MagicMock()
    client.xlen.side_effect = redis.ConnectionError("down")
    with patch("src.services.diagnostics.get_redis_client", return_value=client):
        checks = _by_id(diagnostics._stream(db))
    assert checks["stream"]["status"] == "fail" and checks["consumer"]["status"] == "unknown"


def test_a_job_queued_for_hours_means_the_worker_is_down(db):
    db.execute(
        text("INSERT INTO jobs (job_type, payload, status, created_at, updated_at) VALUES ('x', '{}', 'queued', now() - interval '2 hours', now())")
    )
    db.flush()
    assert diagnostics._jobs(db).status == "fail"


def test_an_idle_queue_is_ok(db):
    assert diagnostics._jobs(db).status == "ok"


# --- secrets -------------------------------------------------------------------------------------------------------


def test_a_short_secret_warns_and_no_secret_value_is_returned():
    with patch("src.services.diagnostics.settings") as s:
        s.job_secret_key.get_secret_value.return_value = "short"
        s.auth_secret.get_secret_value.return_value = "a" * 64
        check = diagnostics._secrets()
    assert check.status == "warn"
    assert "short" not in " ".join(check.details or []) and "JOB_SECRET_KEY" in " ".join(check.details or [])


# --- GitHub App ----------------------------------------------------------------------------------------------------


def _app_payload(events, permissions):
    return {"events": events, "permissions": permissions}


def test_an_unconfigured_app_warns_without_calling_github():
    with patch("src.services.diagnostics.github_app.credentials_configured", return_value=False), patch(
        "src.services.diagnostics.github_app.get_app"
    ) as get_app:
        check = diagnostics._github_app()
    assert check.status == "warn" and get_app.call_count == 0


def test_an_app_with_every_event_and_permission_is_ok():
    payload = _app_payload(sorted(SUBSCRIBED_EVENT_TYPES), app_permissions.manifest_permissions(False))
    with patch("src.services.diagnostics.github_app.credentials_configured", return_value=True), patch(
        "src.services.diagnostics.github_app.get_app", return_value=payload
    ):
        assert diagnostics._github_app().status == "ok"


def test_missing_events_and_permissions_are_listed():
    events = sorted(SUBSCRIBED_EVENT_TYPES - {"dependabot_alert"})
    perms = {k: v for k, v in app_permissions.manifest_permissions(False).items() if k != "metadata"}
    with patch("src.services.diagnostics.github_app.credentials_configured", return_value=True), patch(
        "src.services.diagnostics.github_app.get_app", return_value=_app_payload(events, perms)
    ):
        check = diagnostics._github_app()
    assert check.status == "warn"
    assert "Missing event: dependabot_alert" in check.details
    assert any(d.startswith("Missing permission: metadata") for d in check.details)


def test_a_github_failure_is_unknown_not_an_error():
    with patch("src.services.diagnostics.github_app.credentials_configured", return_value=True), patch(
        "src.services.diagnostics.github_app.get_app", side_effect=httpx.ConnectError("no route")
    ):
        assert diagnostics._github_app().status == "unknown"
