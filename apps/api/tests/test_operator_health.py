"""GET /internal/metrics (#1740): Prometheus text for the things that silently stall."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.core.auth import create_access_token
from src.core.config import settings
from src.core.db import Job, NotificationDestination, User, WebhookDelivery, get_db
from src.repositories import org_repo, scan_results_repo
from src.routers import operator_health

SECRET = "w" * 40


@pytest.fixture()
def http(db):
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: db
    app.include_router(operator_health.router)
    return TestClient(app)


@pytest.fixture()
def token(monkeypatch):
    monkeypatch.setattr(settings, "metrics_api_token", SecretStr(SECRET))
    return {"Authorization": f"Bearer {SECRET}"}


def _fake_redis(*, groups=None, heartbeat=None, length=7, fail=False):
    client = MagicMock()
    if fail:
        client.xlen.side_effect = redis.ConnectionError("down")
    client.xlen.return_value = length
    client.xinfo_groups.return_value = groups if groups is not None else []
    client.get.return_value = heartbeat
    return client


def _metrics(http, headers, client):
    with patch.object(operator_health, "get_redis_client", return_value=client):
        return http.get("/internal/metrics", headers=headers)


def _value(body: str, line_start: str) -> float:
    (line,) = [ln for ln in body.splitlines() if ln.startswith(line_start)]
    return float(line.rsplit(" ", 1)[1])


def test_requires_credentials(http, token):
    assert http.get("/internal/metrics").status_code == 401
    assert http.get("/internal/metrics", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_unset_metrics_token_never_authorises_an_empty_bearer(http, monkeypatch):
    monkeypatch.setattr(settings, "metrics_api_token", None)
    assert http.get("/internal/metrics", headers={"Authorization": "Bearer "}).status_code == 401


def test_the_worker_token_does_not_open_the_metrics_endpoint(http, monkeypatch):
    monkeypatch.setattr(settings, "metrics_api_token", SecretStr(SECRET))
    monkeypatch.setattr(settings, "worker_api_token", SecretStr("x" * 40))
    assert http.get("/internal/metrics", headers={"Authorization": f"Bearer {'x' * 40}"}).status_code == 401
    assert http.get("/internal/metrics", headers={"Authorization": f"Bearer {SECRET}"}).status_code == 200


def test_workspace_admin_session_is_accepted_and_a_plain_user_is_not(http, db):
    admin = User(email="op-admin@test.local", name=None, password_hash=None, is_workspace_admin=True)
    member = User(email="op-member@test.local", name=None, password_hash=None, is_workspace_admin=False)
    db.add_all([admin, member])
    db.commit()

    def bearer(u):
        return {"Authorization": "Bearer " + create_access_token(u.id, u.email, u.is_workspace_admin, None, u.token_version)}

    assert _metrics(http, bearer(admin), _fake_redis()).status_code == 200
    assert _metrics(http, bearer(member), _fake_redis()).status_code == 403


def test_reports_job_and_delivery_numbers(http, db, token):
    now = datetime.now(timezone.utc)
    db.query(Job).delete()
    db.query(WebhookDelivery).delete()
    queued = Job(job_type="github.backfill_repo_events", payload="{}", status="queued")
    db.add_all([queued, Job(job_type="x", payload="{}", status="failed")])
    db.flush()
    queued.created_at = now - timedelta(seconds=600)
    db.add_all(
        [
            WebhookDelivery(delivery_id="d1", event_type="push", payload=b"{}", status="queue_failed", received_at=now - timedelta(seconds=120)),
            WebhookDelivery(delivery_id="d2", event_type="push", payload=b"{}", status="processed", received_at=now),
            # Old, but deliberately left queued (no tenant): must not count as a stuck backlog.
            WebhookDelivery(delivery_id="d3", event_type="push", payload=b"{}", status="queued", received_at=now - timedelta(days=3)),
        ]
    )
    db.commit()

    body = _metrics(http, token, _fake_redis()).text
    assert _value(body, 'clevis_jobs{status="queued"}') == 1
    assert _value(body, 'clevis_jobs{status="failed"}') == 1
    assert _value(body, 'clevis_jobs{status="processing"}') == 0
    assert 590 <= _value(body, "clevis_jobs_oldest_queued_age_seconds") <= 700
    assert _value(body, 'clevis_webhook_deliveries{status="queue_failed"}') == 1
    assert _value(body, 'clevis_webhook_deliveries{status="processed"}') == 1
    assert 110 <= _value(body, "clevis_webhook_deliveries_oldest_backlog_age_seconds") <= 200


def test_an_empty_queue_reports_zero_ages(http, db, token):
    db.query(Job).delete()
    db.query(WebhookDelivery).delete()
    db.commit()
    body = _metrics(http, token, _fake_redis()).text
    assert _value(body, "clevis_jobs_oldest_queued_age_seconds") == 0
    assert _value(body, "clevis_webhook_deliveries_oldest_backlog_age_seconds") == 0


def test_stream_group_and_heartbeat_are_reported(http, token):
    import time

    client = _fake_redis(
        groups=[{"name": "other", "pending": 99}, {"name": "event_processors", "pending": 4, "lag": 12}],
        heartbeat=str(time.time() - 30),
    )
    resp = _metrics(http, token, client)
    body = resp.text
    assert resp.headers["content-type"].startswith("text/plain")
    assert _value(body, "clevis_redis_up") == 1
    assert _value(body, "clevis_event_stream_length") == 7
    assert _value(body, "clevis_event_stream_pending") == 4
    assert _value(body, "clevis_event_stream_lag") == 12
    assert 29 <= _value(body, "clevis_event_consumer_heartbeat_age_seconds") <= 40


def test_a_missing_heartbeat_or_group_is_absent_or_zero_not_an_error(http, token):
    body = _metrics(http, token, _fake_redis(groups=[], heartbeat=None)).text
    assert _value(body, "clevis_event_stream_group_present") == 0
    assert not [ln for ln in body.splitlines() if ln.startswith("clevis_event_consumer_heartbeat_age_seconds")]
    assert not [ln for ln in body.splitlines() if ln.startswith("clevis_event_stream_pending")]


def test_redis_down_still_answers_with_the_database_numbers(http, token):
    resp = _metrics(http, token, _fake_redis(fail=True))
    assert resp.status_code == 200
    assert _value(resp.text, "clevis_redis_up") == 0
    assert "clevis_jobs{" in resp.text


def test_per_org_scan_age_and_failing_destinations(http, token, db):
    scanned = org_repo.get_or_create(db, github_login="scanned-org")
    org_repo.get_or_create(db, github_login="never-org")
    scan_results_repo.insert(db, owner="scanned-org", score=90, total_checks=3, failed_checks=0, checks=[], tenant_id=scanned.tenant_id)
    for name, status in (("a", "failed"), ("b", "ok"), ("c", "failed")):
        db.add(NotificationDestination(
            tenant_id=scanned.tenant_id, kind="generic", name=name, events=[], encrypted_url="x", last_status=status,
        ))
    db.commit()

    body = _metrics(http, token, _fake_redis()).text
    assert _value(body, 'clevis_last_scan_age_seconds{org="scanned-org"}') < 60
    assert 'clevis_last_scan_age_seconds{org="never-org"}' not in body  # never scanned: absent, so an alert can use absent()
    assert _value(body, 'clevis_destination_failures{org="scanned-org"}') == 2
    assert _value(body, 'clevis_destination_failures{org="never-org"}') == 0


def test_a_paused_destination_still_counts_as_failing(http, token, db):
    # pause_if_failing switches a repeatedly failing destination off and marks it 'paused'. Counting only
    # 'failed' made the alert resolve exactly when the destination stopped delivering (#2523).
    org = org_repo.get_or_create(db, github_login="paused-org")
    db.add(NotificationDestination(
        tenant_id=org.tenant_id, kind="generic", name="paused", events=[], encrypted_url="x",
        enabled=False, last_status="paused",
    ))
    db.add(NotificationDestination(
        tenant_id=org.tenant_id, kind="generic", name="back", events=[], encrypted_url="x", last_status="ok",
    ))
    db.commit()

    body = _metrics(http, token, _fake_redis()).text
    assert _value(body, 'clevis_destination_failures{org="paused-org"}') == 1


def test_loop_query_failure_preserves_other_metrics(http, token, db):
    from sqlalchemy import text

    org_repo.get_or_create(db, github_login="still-visible")

    def failed_read(session):
        # A real statement error leaves PostgreSQL unable to run the next query until rollback.
        session.execute(text("SELECT 1 / 0"))

    with patch.object(operator_health, "loop_health", side_effect=failed_read):
        response = _metrics(http, token, _fake_redis(fail=True))

    assert response.status_code == 200
    assert "clevis_background_loop_" not in response.text
    assert "# TYPE clevis_jobs gauge" in response.text
    assert _value(response.text, 'clevis_destination_failures{org="still-visible"}') == 0
    assert _value(response.text, "clevis_redis_up ") == 0


def test_the_build_info_metric_names_the_running_build(http, token, monkeypatch):
    monkeypatch.setattr(operator_health, "BUILD_VERSION", 'v1"x')
    monkeypatch.setattr(operator_health, "BUILD_COMMIT", "abc123")
    body = _metrics(http, token, _fake_redis()).text
    assert 'clevis_build_info{version="v1\\"x",commit="abc123"} 1' in body
