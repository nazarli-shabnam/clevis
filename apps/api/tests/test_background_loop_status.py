"""GET /admin/background-loops (#1600): last tick and last error of each API background loop, workspace admin only."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.db import BackgroundLoopStatus, get_db
from src.routers import admin_diagnostics, operator_health
from src.routers.auth import router as auth_router
from src.routers.background_loops import router

PASSWORD = "supersecret1234"


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.include_router(router)
    app.include_router(operator_health.router)
    app.include_router(admin_diagnostics.router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _h(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def admin(client):
    resp = client.post("/auth/setup", json={"email": "root@example.com", "password": PASSWORD})
    assert resp.status_code == 201
    return resp.json()["access_token"]


def _loop(db, label, *, age_seconds, interval=900, ok=True, error=None):
    tick = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    db.add(
        BackgroundLoopStatus(
            label=label, last_tick_at=tick, last_ok_at=tick if ok else None, last_error=error, interval_seconds=interval
        )
    )
    db.flush()


def test_requires_sign_in(client):
    assert client.get("/admin/background-loops").status_code == 401


def test_a_non_admin_is_refused(client, admin):
    reg = client.post("/auth/register", json={"email": "member@example.com", "password": PASSWORD})
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    assert client.get("/admin/background-loops", headers=_h(token)).status_code == 403


def test_lists_loops_with_a_stale_flag(client, admin, db):
    _loop(db, "gap-heal", age_seconds=60)
    _loop(db, "retention", age_seconds=4 * 900 + 120)  # beyond 3 intervals plus a minute
    _loop(db, "security-alert", age_seconds=30, ok=False, error="RuntimeError: boom")

    resp = client.get("/admin/background-loops", headers=_h(admin))

    assert resp.status_code == 200
    by_label = {r["label"]: r for r in resp.json()}
    assert [r["label"] for r in resp.json()] == sorted(by_label)
    assert by_label["gap-heal"]["stale"] is False
    assert by_label["retention"]["stale"] is True
    assert by_label["security-alert"]["stale"] is False
    assert by_label["security-alert"]["last_error"] == "RuntimeError: boom"
    assert by_label["security-alert"]["last_ok_at"] is None


def test_loop_gauges_distinguish_staleness_from_failure(client, admin, db):
    _loop(db, "healthy", age_seconds=10)
    _loop(db, "late", age_seconds=300, interval=60)
    _loop(db, "failed", age_seconds=300, interval=900, error="private detail")
    _loop(db, 'both"\\\n', age_seconds=300, interval=60, ok=False, error="private detail")
    with patch.object(operator_health, "_redis_lines", return_value=["clevis_redis_up 0"]):
        response = client.get("/internal/metrics", headers=_h(admin))
    assert response.status_code == 200
    assert "private detail" not in response.text
    lines = response.text.splitlines()
    for metric in ("stale", "failing"):
        assert lines.count(f"# TYPE clevis_background_loop_{metric} gauge") == 1
    for label, stale, failing in [("healthy", 0, 0), ("late", 1, 0), ("failed", 0, 1), (r'both\"\\\n', 1, 1)]:
        assert f'clevis_background_loop_stale{{loop="{label}"}} {stale}' in lines
        assert f'clevis_background_loop_failing{{loop="{label}"}} {failing}' in lines


@pytest.mark.parametrize(
    ("age", "error", "status"),
    [(None, None, "unknown"), (10, None, "ok"), (300, None, "warn"), (10, "private detail", "warn")],
)
def test_loop_diagnostics(client, admin, db, age, error, status):
    if age is not None:
        _loop(db, "retention", age_seconds=age, interval=60, error=error)
    response = client.get("/admin/diagnostics", headers=_h(admin))
    assert response.status_code == 200
    [check] = [item for item in response.json() if item["id"] == "background_loops"]
    assert check["status"] == status
    if status == "warn":
        assert "retention" in str(check["details"]) and check["hint"]
        assert "private detail" not in str(check)
