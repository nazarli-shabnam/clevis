"""Rejected-by-signature webhook counters (#1602): counted by the receiver, shown to a workspace admin."""

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.core.config import settings
from src.core.db import WebhookDelivery, get_db
from src.core.rate_limit import _buckets
from src.routers.auth import router as auth_router
from src.routers.webhook_health import router as health_router
from src.routers.webhooks import router as webhooks_router
from src.services import webhook_rejections

SECRET = "test-webhook-secret"
PASSWORD = "supersecret1234"


class FakeRedis:
    """Just the calls the counters make."""

    def __init__(self):
        self.values: dict[str, int] = {}
        self.ttls: dict[str, int] = {}

    def pipeline(self):
        return self

    def incr(self, key):
        self.values[key] = self.values.get(key, 0) + 1

    def expire(self, key, seconds):
        self.ttls[key] = seconds

    def execute(self):
        return []

    def mget(self, keys):
        return [str(self.values[k]) if k in self.values else None for k in keys]


@pytest.fixture()
def fake_redis():
    client = FakeRedis()
    with patch("src.services.webhook_rejections.get_redis_client", return_value=client):
        yield client


def test_a_rejection_is_counted_in_the_current_hour_and_expires_on_its_own(fake_redis):
    now = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)

    webhook_rejections.record_rejection(now)
    webhook_rejections.record_rejection(now)

    assert fake_redis.values == {"webhook:rejected:2026122110": 2}
    assert fake_redis.ttls["webhook:rejected:2026122110"] > 24 * 3600


def test_the_last_24_hours_are_listed_oldest_first_and_older_hours_are_left_out(fake_redis):
    now = datetime(2026, 12, 21, 10, 30, tzinfo=timezone.utc)
    webhook_rejections.record_rejection(now)
    webhook_rejections.record_rejection(now - timedelta(hours=23))  # oldest hour in the window
    webhook_rejections.record_rejection(now - timedelta(hours=24))  # one hour too old

    hours = webhook_rejections.last_24_hours(now)

    assert len(hours) == 24
    assert hours[0] == (datetime(2026, 12, 20, 11, tzinfo=timezone.utc), 1)
    assert hours[-1] == (datetime(2026, 12, 21, 10, tzinfo=timezone.utc), 1)
    assert sum(c for _, c in hours) == 2


def test_redis_being_down_never_raises_and_reads_as_unknown():
    with patch("src.services.webhook_rejections.get_redis_client", side_effect=ConnectionError("down")):
        webhook_rejections.record_rejection()
        assert webhook_rejections.last_24_hours() is None


@pytest.fixture()
def client(db, monkeypatch):
    monkeypatch.setattr(settings, "github_app_webhook_secret", SecretStr(SECRET))
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.include_router(webhooks_router)
    app.include_router(health_router)
    app.dependency_overrides[get_db] = lambda: db
    _buckets.clear()
    yield TestClient(app)
    _buckets.clear()


def _post(client, *, signature):
    headers = {"X-GitHub-Event": "ping", "Content-Type": "application/json"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/webhooks/github", content=b'{"zen": "x"}', headers=headers)


def test_the_receiver_counts_missing_and_wrong_signatures_but_not_accepted_deliveries(client, fake_redis):
    good = "sha256=" + hmac.new(SECRET.encode(), b'{"zen": "x"}', hashlib.sha256).hexdigest()

    assert _post(client, signature=None).status_code == 401
    assert _post(client, signature="sha256=deadbeef").status_code == 401
    assert _post(client, signature=good).status_code == 200

    assert sum(fake_redis.values.values()) == 2


def test_a_dead_redis_does_not_change_the_401(client):
    with patch("src.services.webhook_rejections.get_redis_client", side_effect=ConnectionError("down")):
        assert _post(client, signature="sha256=deadbeef").status_code == 401


def _admin_token(client):
    resp = client.post("/auth/setup", json={"email": "root@example.com", "password": PASSWORD})
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_the_view_needs_a_workspace_admin(client, fake_redis):
    assert client.get("/admin/webhook-rejections").status_code == 401
    _admin_token(client)
    reg = client.post("/auth/register", json={"email": "member@example.com", "password": PASSWORD})
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    assert client.get("/admin/webhook-rejections", headers=headers).status_code == 403


def test_the_view_reports_the_count_and_the_last_accepted_delivery(client, fake_redis, db):
    headers = _admin_token(client)
    received = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.add(WebhookDelivery(delivery_id="d1", event_type="ping", payload=b"{}", status="processed", received_at=received))
    db.flush()
    for _ in range(3):
        webhook_rejections.record_rejection()

    body = client.get("/admin/webhook-rejections", headers=headers).json()

    assert body["window_hours"] == 24 and body["rejected"] == 3
    assert len(body["by_hour"]) == 24 and body["by_hour"][-1]["count"] == 3
    assert body["last_accepted_at"] is not None


def test_the_view_says_unknown_when_redis_cannot_be_read(client, db):
    headers = _admin_token(client)
    with patch("src.services.webhook_rejections.get_redis_client", side_effect=ConnectionError("down")):
        body = client.get("/admin/webhook-rejections", headers=headers).json()

    assert body["rejected"] is None and body["by_hour"] is None
