"""GET /internal/status (#1346): the operator's instance status, workspace admin only."""

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import Job, WebhookDelivery, get_db
from src.routers import instance_status


def _client(db, *, admin=True):
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=1, email="a@example.com", name=None, is_workspace_admin=admin
    )
    app.include_router(instance_status.router)
    return TestClient(app)


@pytest.fixture()
def calm():
    redis_client = MagicMock()
    redis_client.get.return_value = str(time.time())
    with patch.object(instance_status, "get_redis_client", return_value=redis_client), patch.object(
        instance_status.httpx, "get", return_value=MagicMock(status_code=200, raise_for_status=lambda: None)
    ):
        yield redis_client


def _rows(resp):
    return {r["id"]: r for r in resp.json()["rows"]}


def test_only_a_workspace_admin_sees_it(db, calm):
    assert _client(db, admin=False).get("/internal/status").status_code == 403


def test_a_quiet_instance_is_all_green_apart_from_optional_smtp(db, calm):
    db.query(Job).delete()
    db.query(WebhookDelivery).delete()
    rows = _rows(_client(db).get("/internal/status"))
    assert [rows[k]["status"] for k in ("database", "queue", "worker", "api_jobs", "failed_jobs", "webhooks", "redis", "github_api")] == ["ok"] * 8
    assert rows["smtp"]["status"] in ("ok", "info")


def test_a_running_api_job_is_its_own_row_and_leaves_the_worker_green(db, calm):
    # API jobs (async scans, bulk fixes, triage) are inserted as "running"; the Worker row only speaks
    # for worker-processed jobs, so a stuck API job must not turn it yellow (#2524).
    db.query(Job).delete()
    db.query(WebhookDelivery).delete()
    now = datetime.now(timezone.utc)
    job = Job(job_type="analytics.scan", payload="{}", status="running")
    db.add(job)
    db.flush()
    job.heartbeat_at = now - timedelta(minutes=5)
    db.commit()

    rows = _rows(_client(db).get("/internal/status"))
    assert rows["api_jobs"]["status"] == "warn" and "1 running" in rows["api_jobs"]["detail"]
    assert rows["worker"]["status"] == "ok" and "0 running" in rows["worker"]["detail"]


def test_a_stuck_queue_failed_jobs_and_a_webhook_backlog_are_flagged(db, calm):
    db.query(Job).delete()
    db.query(WebhookDelivery).delete()
    now = datetime.now(timezone.utc)
    queued = Job(job_type="github.backfill_repo_events", payload="{}", status="queued")
    failed = Job(job_type="github.clear_actions_caches", payload="{}", status="failed", result="GitHub said 502")
    db.add_all([queued, failed, WebhookDelivery(delivery_id="d1", event_type="push", payload=b"{}", status="queue_failed", received_at=now - timedelta(hours=2))])
    db.flush()
    queued.created_at = now - timedelta(hours=1)
    db.flush()

    resp = _client(db).get("/internal/status")
    rows = _rows(resp)
    assert rows["queue"]["status"] == "error" and "1 queued" in rows["queue"]["detail"]
    assert rows["failed_jobs"]["status"] == "warn"
    assert rows["webhooks"]["status"] == "error"
    assert resp.json()["recent_failures"] == ["github.clear_actions_caches: GitHub said 502"]


def test_redis_and_github_failures_are_rows_not_a_500(db):
    broken = MagicMock()
    broken.get.side_effect = redis.ConnectionError("down")
    with patch.object(instance_status, "get_redis_client", return_value=broken), patch.object(
        instance_status.httpx, "get", side_effect=httpx.ConnectError("no route")
    ):
        resp = _client(db).get("/internal/status")
    assert resp.status_code == 200
    rows = _rows(resp)
    assert rows["redis"]["status"] == "error"
    assert rows["github_api"]["status"] == "error" and "ConnectError" in rows["github_api"]["detail"]


@pytest.mark.parametrize(("code", "expected"), [(200, "ok"), (401, "ok"), (404, "ok"), (500, "error"), (502, "error")])
def test_only_a_5xx_from_github_counts_as_unreachable(code, expected):
    """#2368: private mode answers 401 and a server with rate limiting off answers 404, and both are reachable."""
    reply = httpx.Response(code, request=httpx.Request("GET", "https://api.github.com/rate_limit"))
    with patch.object(instance_status.httpx, "get", return_value=reply):
        row = next(r for r in instance_status._github_rows() if r.id == "github_api")

    assert row.status == expected


def test_a_missing_consumer_heartbeat_is_a_warning(db, calm):
    calm.get.return_value = None
    assert _rows(_client(db).get("/internal/status"))["redis"]["status"] == "warn"


def test_the_running_build_is_reported_and_an_unset_one_says_unknown(db, calm):
    assert _rows(_client(db).get("/internal/status"))["build"]["detail"] == "Version unknown, commit unknown"
    with patch.object(instance_status, "BUILD_VERSION", "v1.2.0"), patch.object(
        instance_status, "BUILD_COMMIT", "0123456789abcdef"
    ):
        row = _rows(_client(db).get("/internal/status"))["build"]
    assert row["detail"] == "Version v1.2.0, commit 0123456789ab"
