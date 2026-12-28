"""GET /orgs/{org}/ingestion-health: is GitHub data reaching Clevis? (#813)"""
import json
from datetime import datetime, timedelta, timezone
from itertools import count
from threading import Event
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import ActivitySyncCursor, AuditLog, OrgMembershipSyncCursor, RepoEventDailyCount, User, WebhookDelivery, get_db, set_session_user
from src.core.rate_limit import _buckets
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.ingestion_health import router
from src.services import retention_sweep

_ids = count(1)


def _user(db, email: str) -> UserOut:
    row = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(row)
    db.commit()
    db.refresh(row)
    return UserOut(id=row.id, email=row.email, name=row.name, is_workspace_admin=False)


def _client(db, user: UserOut) -> TestClient:
    def _authenticate() -> UserOut:
        set_session_user(db, user.id)
        return user

    app = FastAPI()
    app.dependency_overrides[require_auth] = _authenticate
    app.dependency_overrides[get_db] = lambda: db
    app.include_router(router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _buckets.clear()
    yield
    _buckets.clear()


@pytest.fixture()
def org(db):
    return org_repo.get_or_create(db, github_login="acme")


@pytest.fixture()
def admin(db, org):
    user = _user(db, "admin@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    return user


def _delivery(db, tenant_id, status: str, age: timedelta, event_type: str = "push"):
    received_at = datetime.now(timezone.utc) - age
    db.add(
        WebhookDelivery(
            tenant_id=tenant_id, delivery_id=f"d{next(_ids)}", event_type=event_type, payload=b"{}", status=status,
            received_at=received_at,
        )
    )
    db.commit()
    return received_at


def test_a_tenant_that_never_received_a_delivery_says_so(db, org, admin):
    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()

    assert body["has_deliveries"] is False and body["has_webhook_deliveries"] is False
    assert body["last_received_at"] is None and body["last_processed_at"] is None
    assert body["received"] == 0 and body["last_backfill_at"] is None and body["last_membership_reconcile_at"] is None


def test_last_received_by_event_type(db, org, admin):
    client = _client(db, admin)
    url = "/orgs/acme/ingestion-health"
    assert client.get(url).json()["last_received_by_event_type"] == {}

    _delivery(db, org.tenant_id, "queued", timedelta(hours=1))
    body = client.get(url).json()
    assert body["last_received_by_event_type"] == {"push": body["last_received_at"]}
    newest = body["last_received_at"]

    _delivery(db, org.tenant_id, "processed", timedelta(hours=2))
    future_event_at = _delivery(db, org.tenant_id, "dropped", timedelta(days=3), "future_event")
    other = org_repo.get_or_create(db, github_login="other")
    _delivery(db, other.tenant_id, "queued", timedelta(), "other_only")
    _delivery(db, None, "queued", timedelta(), "unresolved")

    body = client.get(url).json()
    by_type = body["last_received_by_event_type"]
    assert set(by_type) == {"push", "future_event"}
    assert by_type["push"] == newest
    assert datetime.fromisoformat(by_type["future_event"]) == future_event_at
    assert datetime.fromisoformat(by_type["future_event"]) < datetime.fromisoformat(newest)


def test_event_types_with_identical_receipt_times_are_all_returned(db, org, admin):
    received_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    for event_type in ("push", "member"):
        db.add(WebhookDelivery(
            tenant_id=org.tenant_id, delivery_id=f"d{next(_ids)}", event_type=event_type,
            payload=b"{}", status="processed", received_at=received_at,
        ))
    db.commit()

    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()
    assert body["last_received_by_event_type"] == {
        "push": body["last_received_at"],
        "member": body["last_received_at"],
    }
    assert datetime.fromisoformat(body["last_received_at"]) == received_at


def test_event_history_requires_authentication():
    app = FastAPI()
    app.include_router(router)
    assert TestClient(app).get("/orgs/acme/ingestion-health").status_code == 401


def test_event_types_follow_delivery_retention(db, org, admin):
    _delivery(db, org.tenant_id, "processed", timedelta(days=31), "member")
    _delivery(db, org.tenant_id, "processed", timedelta(days=29))
    client = _client(db, admin)
    url = "/orgs/acme/ingestion-health"
    assert set(client.get(url).json()["last_received_by_event_type"]) == {"member", "push"}

    # A prior app shutdown can leave the real loop's stop event set.
    with (
        patch.object(retention_sweep, "stop_requested", Event()),
        patch.object(retention_sweep, "retention_days", return_value=30),
    ):
        retention_sweep.run_retention_sweep(db)

    body = client.get(url).json()
    assert body["last_received_by_event_type"] == {"push": body["last_received_at"]}


def test_summarises_the_last_24_hours_by_outcome(db, org, admin):
    t = org.tenant_id
    _delivery(db, t, "processed", timedelta(hours=2))
    _delivery(db, t, "processed", timedelta(hours=1), "member")
    _delivery(db, t, "queue_failed", timedelta(minutes=30))
    _delivery(db, t, "dropped", timedelta(hours=3))
    _delivery(db, t, "queue_abandoned", timedelta(hours=4))
    _delivery(db, t, "queued", timedelta(minutes=5), "member")
    _delivery(db, t, "dropped", timedelta(days=3))  # outside the window, but still proves ingestion has worked

    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()

    assert body["has_deliveries"] is True
    assert (body["received"], body["queue_failed"], body["dropped"], body["queue_abandoned"], body["pending"]) == (6, 1, 1, 1, 1)
    assert body["window_hours"] == 24
    assert body["last_received_by_event_type"]["member"] == body["last_received_at"]
    assert body["last_received_at"] > body["last_processed_at"]  # the newest delivery is the pending one
    age = datetime.now(timezone.utc) - datetime.fromisoformat(body["last_processed_at"])
    assert timedelta(minutes=55) < age < timedelta(minutes=65)


def test_a_quiet_org_whose_deliveries_were_purged_is_not_reported_as_never_received(db, org, admin):
    # Retention deleted the old deliveries, but the permanent daily rollup still records the org's last activity.
    last_active = (datetime.now(timezone.utc) - timedelta(days=45)).date()
    db.add(RepoEventDailyCount(tenant_id=org.tenant_id, repo="acme/api", event_type="push", day=last_active, count=3))
    db.add(RepoEventDailyCount(tenant_id=org.tenant_id, repo="acme/web", event_type="push", day=last_active - timedelta(days=9), count=1))
    db.commit()

    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()

    assert body["has_deliveries"] is True
    assert body["has_webhook_deliveries"] is False  # rollup-only: not evidence the webhook works
    assert datetime.fromisoformat(body["last_received_at"]).date() == last_active
    assert body["received"] == 0 and body["last_processed_at"] is None


def test_another_tenants_rollup_does_not_count(db, org, admin):
    other = org_repo.get_or_create(db, github_login="other-org")
    db.add(RepoEventDailyCount(tenant_id=other.tenant_id, repo="other-org/x", event_type="push", day=datetime.now(timezone.utc).date(), count=1))
    db.commit()

    assert _client(db, admin).get("/orgs/acme/ingestion-health").json()["has_deliveries"] is False


def test_reports_the_sync_cursors(db, org, admin):
    backfill = datetime.now(timezone.utc) - timedelta(hours=5)
    reconcile = datetime.now(timezone.utc) - timedelta(hours=1)
    db.add(ActivitySyncCursor(tenant_id=org.tenant_id, account_login="acme", account_type="Organization", last_synced_at=backfill))
    db.add(OrgMembershipSyncCursor(tenant_id=org.tenant_id, org_login="acme", last_synced_at=reconcile))
    db.commit()

    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()

    assert datetime.fromisoformat(body["last_backfill_at"]) == backfill
    assert datetime.fromisoformat(body["last_membership_reconcile_at"]) == reconcile


def test_other_tenants_deliveries_do_not_count(db, org, admin):
    other = org_repo.get_or_create(db, github_login="other-org")
    _delivery(db, other.tenant_id, "processed", timedelta(minutes=1))
    _delivery(db, None, "queued", timedelta(minutes=1))  # tenant not resolved

    assert _client(db, admin).get("/orgs/acme/ingestion-health").json()["has_deliveries"] is False


def test_admin_only(db, org, admin):
    member = _user(db, "member@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    assert _client(db, member).get("/orgs/acme/ingestion-health").status_code == 403


def test_backlog_and_losses_are_not_limited_to_the_24_hour_window(db, org, admin):
    t = org.tenant_id
    _delivery(db, t, "queued", timedelta(days=3))
    _delivery(db, t, "queue_failed", timedelta(days=2))
    _delivery(db, t, "queue_abandoned", timedelta(days=10))
    _delivery(db, t, "dropped", timedelta(days=40))  # past the 30-day loss lookback

    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()

    assert body["received"] == 0 and body["pending"] == 0  # nothing inside the 24h window
    assert body["backlog"] == 2
    age = datetime.now(timezone.utc) - datetime.fromisoformat(body["oldest_backlog_at"])
    assert timedelta(days=2, hours=23) < age < timedelta(days=3, hours=1)
    assert body["lost_recent"] == 1 and body["loss_lookback_days"] == 30


def test_reports_why_the_last_backfill_was_incomplete(db, org, admin):
    # #1092: a capped or partly skipped run used to look like a full sync.
    db.add(ActivitySyncCursor(
        tenant_id=org.tenant_id, account_login="acme", account_type="Organization",
        last_synced_at=datetime.now(timezone.utc), incomplete_reason="private repositories beyond the 50 most recently pushed were not read",
    ))
    db.commit()

    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()

    assert body["backfill_incomplete_reason"].startswith("private repositories beyond the 50")


def test_a_complete_backfill_has_no_incomplete_reason(db, org, admin):
    db.add(ActivitySyncCursor(tenant_id=org.tenant_id, account_login="acme", account_type="Organization", last_synced_at=datetime.now(timezone.utc)))
    db.commit()

    assert _client(db, admin).get("/orgs/acme/ingestion-health").json()["backfill_incomplete_reason"] is None


# --- why a delivery was dropped, and reprocessing it (#1415) ---------------------------------------------------------


@pytest.fixture()
def connected(db, org):
    """The org has its GitHub App installed (reprocessing needs somewhere to process into)."""
    return installation_repo.upsert(db, "acme", "Organization", "app", installation_id=4242, org_id=org.id)


def _dropped(db, tenant_id, reason="missing_fields", error="No repository.full_name", age=timedelta(hours=2)):
    row = WebhookDelivery(
        tenant_id=tenant_id, delivery_id=f"d{next(_ids)}", event_type="push", payload=b"{}", status="dropped",
        drop_reason=reason, drop_error=error, received_at=datetime.now(timezone.utc) - age,
    )
    db.add(row)
    db.commit()
    return row.id


def test_lists_the_orgs_dropped_deliveries_with_the_reason_newest_first(db, org, admin):
    old = _dropped(db, org.tenant_id, "malformed_payload", "The stored body is not valid JSON", age=timedelta(days=2))
    new = _dropped(db, org.tenant_id)
    _dropped(db, org.tenant_id, age=timedelta(days=40))  # past the 30-day lookback
    _delivery(db, org.tenant_id, "processed", timedelta(hours=1))  # not dropped
    other = org_repo.get_or_create(db, github_login="globex")
    _dropped(db, other.tenant_id)  # another org's

    body = _client(db, admin).get("/orgs/acme/webhook-deliveries/dropped").json()

    assert [d["id"] for d in body] == [new, old]
    assert (body[0]["event_type"], body[0]["drop_reason"], body[0]["drop_error"]) == ("push", "missing_fields", "No repository.full_name")
    assert body[1]["drop_reason"] == "malformed_payload" and body[0]["reprocessable"] and body[1]["reprocessable"]


def test_a_delivery_dropped_before_the_reason_was_recorded_lists_with_no_reason(db, org, admin):
    _dropped(db, org.tenant_id, reason=None, error=None)
    (row,) = _client(db, admin).get("/orgs/acme/webhook-deliveries/dropped").json()
    assert (row["drop_reason"], row["drop_error"], row["reprocessable"]) == (None, None, False)


def test_deliveries_dropped_by_an_uninstall_are_not_counted_as_lost(db, org, admin):
    _dropped(db, org.tenant_id, installation_repo.INSTALLATION_REMOVED_DROP_REASON, "The GitHub App was uninstalled")
    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()
    assert (body["received"], body["dropped"], body["lost_recent"]) == (1, 0, 0)

    # A consumer reason, or none recorded, is still a loss.
    _dropped(db, org.tenant_id, "malformed_payload")
    _dropped(db, org.tenant_id, reason=None, error=None)
    body = _client(db, admin).get("/orgs/acme/ingestion-health").json()
    assert (body["received"], body["dropped"], body["lost_recent"]) == (3, 2, 2)


def test_only_an_org_admin_can_list_or_reprocess(db, org, admin):
    member = _user(db, "member@example.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    row_id = _dropped(db, org.tenant_id)
    c = _client(db, member)
    assert c.get("/orgs/acme/webhook-deliveries/dropped").status_code == 403
    assert c.post(f"/orgs/acme/webhook-deliveries/{row_id}/reprocess").status_code == 403


def test_reprocess_requeues_the_row_clears_the_reason_and_is_audited(db, org, admin, connected):
    row_id = _dropped(db, org.tenant_id)
    redis = MagicMock()
    with patch("src.routers.ingestion_health.get_redis_client", return_value=redis):
        resp = _client(db, admin).post(f"/orgs/acme/webhook-deliveries/{row_id}/reprocess")

    assert resp.status_code == 200 and resp.json()["drop_reason"] == "missing_fields"  # what it was dropped for
    redis.xadd.assert_called_once()
    stream, fields = redis.xadd.call_args.args[:2]
    assert stream == "webhook_events"
    assert fields == {"delivery_row_id": row_id, "event_type": "push", "tenant_id": org.tenant_id}
    db.expire_all()
    row = db.get(WebhookDelivery, row_id)
    assert (row.status, row.drop_reason, row.drop_error) == ("queued", None, None)
    audit = db.query(AuditLog).filter(AuditLog.action == "webhook_delivery.reprocess").one()
    assert json.loads(audit.payload)["drop_reason"] == "missing_fields" and audit.target == "acme"
    assert _client(db, admin).get("/orgs/acme/webhook-deliveries/dropped").json() == []


def test_reprocess_leaves_the_row_dropped_when_the_queue_is_down(db, org, admin, connected):
    row_id = _dropped(db, org.tenant_id)
    redis = MagicMock()
    redis.xadd.side_effect = ConnectionError("redis down")
    with patch("src.routers.ingestion_health.get_redis_client", return_value=redis):
        resp = _client(db, admin).post(f"/orgs/acme/webhook-deliveries/{row_id}/reprocess")

    assert resp.status_code == 503
    db.expire_all()
    row = db.get(WebhookDelivery, row_id)
    assert (row.status, row.drop_reason) == ("dropped", "missing_fields")
    assert db.query(AuditLog).filter(AuditLog.action == "webhook_delivery.reprocess").count() == 0


@pytest.mark.parametrize("row_id", [0, 2_147_483_648, 99_999_999_999_999_999_999])
def test_reprocess_rejects_an_id_outside_the_column_range(db, org, admin, row_id):
    assert _client(db, admin).post(f"/orgs/acme/webhook-deliveries/{row_id}/reprocess").status_code == 422


def test_reprocess_only_accepts_this_orgs_dropped_rows(db, org, admin):
    other = org_repo.get_or_create(db, github_login="globex")
    foreign = _dropped(db, other.tenant_id)
    _delivery(db, org.tenant_id, "processed", timedelta(hours=1))
    processed = db.query(WebhookDelivery).filter(WebhookDelivery.status == "processed").one().id
    redis = MagicMock()
    with patch("src.routers.ingestion_health.get_redis_client", return_value=redis):
        c = _client(db, admin)
        assert c.post(f"/orgs/acme/webhook-deliveries/{foreign}/reprocess").status_code == 404
        assert c.post(f"/orgs/acme/webhook-deliveries/{processed}/reprocess").status_code == 404
        assert c.post("/orgs/acme/webhook-deliveries/999999/reprocess").status_code == 404
    redis.xadd.assert_not_called()


def test_rows_the_uninstall_purge_dropped_are_neither_listed_nor_reprocessable(db, org, admin, connected):
    purged = _dropped(db, org.tenant_id, "installation_removed", "The GitHub App was uninstalled, so the delivery was not processed")
    redis = MagicMock()
    with patch("src.routers.ingestion_health.get_redis_client", return_value=redis):
        c = _client(db, admin)
        assert c.get("/orgs/acme/webhook-deliveries/dropped").json() == []
        assert c.post(f"/orgs/acme/webhook-deliveries/{purged}/reprocess").status_code == 409
    redis.xadd.assert_not_called()
    db.expire_all()
    assert db.get(WebhookDelivery, purged).status == "dropped"


def test_a_row_dropped_before_the_reason_was_recorded_cannot_be_reprocessed(db, org, admin, connected):
    legacy = _dropped(db, org.tenant_id, reason=None, error=None)
    redis = MagicMock()
    with patch("src.routers.ingestion_health.get_redis_client", return_value=redis):
        resp = _client(db, admin).post(f"/orgs/acme/webhook-deliveries/{legacy}/reprocess")
    assert resp.status_code == 409
    redis.xadd.assert_not_called()


def test_nothing_is_reprocessed_while_the_org_has_no_installation(db, org, admin):
    row_id = _dropped(db, org.tenant_id)  # no `connected` fixture: the App was uninstalled
    redis = MagicMock()
    with patch("src.routers.ingestion_health.get_redis_client", return_value=redis):
        resp = _client(db, admin).post(f"/orgs/acme/webhook-deliveries/{row_id}/reprocess")
    assert resp.status_code == 409 and "not installed" in resp.json()["detail"]
    redis.xadd.assert_not_called()
    db.expire_all()
    assert db.get(WebhookDelivery, row_id).status == "dropped"
