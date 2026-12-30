"""Tests for the GitHub App webhook receiver."""

from contextlib import nullcontext
from unittest.mock import patch
import hashlib
import hmac
import json
from datetime import datetime, timezone
import random
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from src.routers.org_notifications import router as notifications_router
from src.repositories import audit_repo, notification_repo, org_membership_repo
from src.core.db import User
from src.core.auth import UserOut, require_auth
from src.core.config import settings
from src.core.db import (
    AuditLog,
    GitHubInstallation,
    Org,
    SessionLocal,
    Tenant,
    WebhookDelivery,
    get_db,
    set_session_tenant,
)
from src.core.rbac import set_tenant_session_context
from src.core.redis_client import get_redis_client
from src.repositories import installation_repo, org_repo
from src.routers import webhooks as webhooks_module
from src.routers.webhooks import _WEBHOOK_STREAM_KEY, router as webhooks_router

_SECRET = "test-webhook-secret"


@pytest.fixture()
def webhook_client(db, monkeypatch):
    monkeypatch.setattr(settings, "github_app_webhook_secret", SecretStr(_SECRET))
    app = FastAPI()
    app.include_router(webhooks_router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


@pytest.fixture(autouse=True)
def _forget_applied_deliveries():
    # Rename/move deliveries are remembered in Redis by body hash (replay protection); several tests here
    # post identical bodies, so each test starts with none remembered.
    def _clear():
        client = get_redis_client()
        for pattern in ("webhook:applied:*", "webhook:applying:*"):
            for key in client.scan_iter(match=pattern):
                client.delete(key)

    _clear()
    yield
    _clear()


@pytest.fixture()
def redis_client():
    # FLUSHDB, not a per-test key prefix: the ingestion path's stream key is a fixed
    # module constant, not parameterized per test, so isolating one test's entries
    # from another's needs the whole (test) DB cleared -- fine since this is a
    # dedicated Redis instance for the test suite, never a shared/production one.
    client = get_redis_client()
    client.flushdb()
    yield client
    client.flushdb()


def _sign(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _post(
    client,
    event: str,
    payload: dict,
    *,
    secret: str = _SECRET,
    signature: str | None = None,
    headers_extra: dict | None = None,
):
    body = json.dumps(payload).encode()
    sig = signature if signature is not None else _sign(body, secret)
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": sig,
    }
    if headers_extra:
        headers.update(headers_extra)
    return client.post("/webhooks/github", content=body, headers=headers)


def test_rejects_missing_signature(webhook_client):
    resp = webhook_client.post(
        "/webhooks/github",
        content=b'{"action": "deleted"}',
        headers={"X-GitHub-Event": "installation"},
    )
    assert resp.status_code == 401


def test_rejects_invalid_signature(webhook_client):
    resp = _post(webhook_client, "installation", {"action": "deleted"}, signature="sha256=deadbeef")
    assert resp.status_code == 401


def test_rejects_signature_signed_with_wrong_secret(webhook_client):
    resp = _post(webhook_client, "installation", {"action": "deleted"}, secret="wrong-secret")
    assert resp.status_code == 401


def test_valid_deliveries_are_not_rate_limited_but_failed_signatures_are(webhook_client):
    from src.core import rate_limit as rl

    rl._buckets.clear()
    try:
        for _ in range(130):
            assert _post(webhook_client, "ping", {"zen": "x"}).status_code == 200
        codes = {_post(webhook_client, "ping", {}, signature="sha256=bad").status_code for _ in range(130)}
        assert codes == {401, 429}
        assert _post(webhook_client, "ping", {"zen": "x"}).status_code == 200
    finally:
        rl._buckets.clear()


def test_returns_503_when_webhook_secret_not_configured(db, monkeypatch):
    monkeypatch.setattr(settings, "github_app_webhook_secret", None)
    app = FastAPI()
    app.include_router(webhooks_router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    resp = _post(client, "installation", {"action": "deleted"})
    assert resp.status_code == 503


def test_installation_deleted_removes_matching_rows_and_writes_audit_log(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(webhook_client, "installation", {"action": "deleted", "installation": {"id": 42}})

    assert resp.status_code == 200
    assert installation_repo.list_for_org(db, org_id=org.id) == []
    logs = db.query(AuditLog).filter(AuditLog.action == "installation.deleted").all()
    assert len(logs) == 1
    assert logs[0].actor == "github-webhook"
    assert logs[0].target == "42"


def test_installation_deleted_drops_the_tenants_waiting_deliveries(db, webhook_client):
    org = org_repo.ensure_tenant_linked(db, org_repo.get_or_create(db, github_login="acme"))
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    tenant_id = org.tenant_id
    other = org_repo.ensure_tenant_linked(db, org_repo.get_or_create(db, github_login="other"))
    for status, tenant in (("queued", tenant_id), ("queue_failed", tenant_id), ("processed", tenant_id), ("queued", other.tenant_id)):
        db.add(WebhookDelivery(tenant_id=tenant, delivery_id=f"d-{status}-{tenant}", event_type="push", payload=b"{}", status=status))
    db.commit()

    assert _post(webhook_client, "installation", {"action": "deleted", "installation": {"id": 42}}).status_code == 200

    statuses = {(d.tenant_id, d.status) for d in db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id.like("d-%")).all()}
    assert statuses == {(tenant_id, "dropped"), (tenant_id, "processed"), (other.tenant_id, "queued")}
    # The reason is recorded so the ingestion-health card does not list these as losses and nobody can reprocess them.
    reasons = {d.drop_reason for d in db.query(WebhookDelivery).filter(WebhookDelivery.status == "dropped").all()}
    assert reasons == {"installation_removed"}


def test_installation_deleted_only_removes_matching_installation_id(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(webhook_client, "installation", {"action": "deleted", "installation": {"id": 999}})

    assert resp.status_code == 200
    assert len(installation_repo.list_for_org(db, org_id=org.id)) == 1


def test_installation_created_action_is_a_no_op(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(webhook_client, "installation", {"action": "created", "installation": {"id": 42}})

    assert resp.status_code == 200
    assert len(installation_repo.list_for_org(db, org_id=org.id)) == 1


def test_unrecognized_event_type_returns_200_without_side_effects(webhook_client):
    resp = _post(webhook_client, "ping", {"zen": "hello"})
    assert resp.status_code == 200


def test_installation_new_permissions_accepted_persists_permissions_and_audits(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=77, org_id=org.id
    )

    perms = {"issues": "write", "contents": "read", "metadata": "read"}
    resp = _post(
        webhook_client,
        "installation",
        {"action": "new_permissions_accepted", "installation": {"id": 77, "permissions": perms}},
    )

    assert resp.status_code == 200
    row = installation_repo.list_for_org(db, org_id=org.id)[0]
    assert row.granted_permissions == perms
    assert row.permissions_synced_at is not None

    logs = db.query(AuditLog).filter(AuditLog.action == "installation.permissions_accepted").all()
    assert len(logs) == 1
    assert logs[0].actor == "github-webhook"
    assert logs[0].target == "77"


def test_installation_new_permissions_accepted_redelivery_does_not_duplicate_audit_row(db, webhook_client):
    # GitHub redelivers webhooks on retry (and a redelivery can be triggered manually
    # from the GitHub UI) -- the same new_permissions_accepted delivery landing twice
    # must not write a second, duplicate audit entry for what is really one approval.
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=77, org_id=org.id
    )
    perms = {"issues": "write", "contents": "read", "metadata": "read"}
    payload = {"action": "new_permissions_accepted", "installation": {"id": 77, "permissions": perms}}

    first = _post(webhook_client, "installation", payload)
    second = _post(webhook_client, "installation", payload)

    assert first.status_code == 200
    assert second.status_code == 200
    logs = db.query(AuditLog).filter(AuditLog.action == "installation.permissions_accepted").all()
    assert len(logs) == 1
    # permissions_synced_at still reflects the redelivery even though nothing changed.
    row = installation_repo.list_for_org(db, org_id=org.id)[0]
    assert row.granted_permissions == perms


def test_update_permissions_serializes_concurrent_redeliveries():
    """The compare-then-update in installation_repo.update_permissions wasn't atomic --
    two genuinely concurrent new_permissions_accepted deliveries could both read the same
    pre-update permissions and both write an audit row. Needs two real separate
    connections (not the savepoint-per-test `db` fixture), since the race only exists
    across genuinely concurrent transactions.

    Session A takes the same FOR UPDATE lock update_permissions takes internally and
    holds it open; session B's real update_permissions call must block until A commits,
    then see no change since A already wrote the same permissions.
    """
    # A generated id, not a fixed constant -- installation_id is unique, and a fixed
    # value could collide with a leftover row from a previous failed run of this same
    # test (it commits for real, outside the rollback-scoped `db` fixture) or with a
    # concurrent run of the suite.
    installation_id = random.randint(10_000_000, 2_000_000_000)
    login = f"acme-lock-test-{installation_id}"

    setup = SessionLocal()
    try:
        org = org_repo.get_or_create(setup, github_login=login)
        # A genuinely separate SessionLocal() commits for real (unlike the savepoint-per-test
        # `db` fixture). Real inserts need the same explicit tenant context the router
        # itself sets before writing a row.
        set_tenant_session_context(setup, org.tenant_id, 0)
        # A direct insert, not installation_repo.create()/upsert() -- that helper's own
        # commit()+refresh() can itself hit nested-commit/RLS-timing flakiness under
        # genuine thread concurrency, which is no part of what this test exercises.
        setup.add(
            GitHubInstallation(
                account_login=login, account_type="Organization", auth_mode="app",
                installation_id=installation_id, token_ref=f"tok_{login}", org_id=org.id, tenant_id=org.tenant_id,
            )
        )
        setup.commit()
        org_id, tenant_id = org.id, org.tenant_id
    finally:
        setup.close()

    perms = {"issues": "write", "contents": "read", "metadata": "read"}

    session_a = SessionLocal()
    lock_held = threading.Event()
    release_lock = threading.Event()
    b_query_started = threading.Event()
    b_result: dict[str, tuple[int, bool]] = {}

    def hold_lock_in_session_a():
        # Resolve/set tenant context exactly as update_permissions itself does -- under
        # RLS (the CI job's constrained clevis_api role), a raw SELECT without this first
        # would see zero rows and take no lock at all, making the test pass for the wrong
        # reason (or flake) instead of genuinely exercising the row lock.
        tenant_id = session_a.execute(
            text("SELECT resolve_installation_tenant_id(:iid)"), {"iid": installation_id}
        ).scalar()
        set_session_tenant(session_a, tenant_id)
        session_a.execute(
            text("SELECT * FROM github_installations WHERE installation_id = :iid FOR UPDATE"),
            {"iid": installation_id},
        )
        lock_held.set()
        assert release_lock.wait(timeout=5), "test never released session A's lock"
        session_a.query(GitHubInstallation).filter(
            GitHubInstallation.installation_id == installation_id
        ).update({GitHubInstallation.granted_permissions: perms})
        session_a.commit()

    def run_update_permissions_in_session_b():
        session_b = SessionLocal()
        try:
            # Signal right before making the call that issues update_permissions' own
            # FOR UPDATE query -- the main thread waits on this so it knows session B has
            # actually reached the locked-query path before checking it's still blocked,
            # rather than merely being delayed by thread-scheduling jitter.
            b_query_started.set()
            b_result["value"] = installation_repo.update_permissions(
                session_b, installation_id=installation_id, permissions=perms
            )
        finally:
            session_b.close()

    try:
        lock_thread = threading.Thread(target=hold_lock_in_session_a)
        lock_thread.start()
        assert lock_held.wait(timeout=5), "session A never acquired its lock"

        b_thread = threading.Thread(target=run_update_permissions_in_session_b)
        b_thread.start()
        assert b_query_started.wait(timeout=5), "session B never reached its FOR UPDATE query"
        b_thread.join(timeout=0.3)
        assert not b_result, "update_permissions must block while another delivery holds the row lock"

        release_lock.set()
        lock_thread.join(timeout=5)
        b_thread.join(timeout=5)

        assert b_result.get("value") == (1, False)
    finally:
        session_a.close()
        # This test uses real committing connections (not the savepoint-per-test `db`
        # fixture), so the rows it creates persist unless cleaned up explicitly here.
        cleanup = SessionLocal()
        try:
            # Under RLS (the CI job's constrained clevis_api role), deletes without tenant
            # context set first would silently match zero rows -- not raise -- leaving the
            # installation row (and its FK to tenants) behind for the later tenant delete
            # to trip over.
            set_tenant_session_context(cleanup, tenant_id, 0)
            cleanup.query(GitHubInstallation).filter(
                GitHubInstallation.installation_id == installation_id
            ).delete()
            tenant = cleanup.query(Tenant).filter(Tenant.kind == "org", Tenant.org_id == org_id).first()
            if tenant is not None:
                # orgs.tenant_id and tenants.org_id reference each other (composite
                # reciprocal FK) -- null the org side first so either row can then be
                # deleted freely.
                org_row = cleanup.query(Org).filter(Org.id == org_id).first()
                if org_row is not None:
                    org_row.tenant_id = None
                    cleanup.commit()
                cleanup.query(Tenant).filter(Tenant.id == tenant.id).delete()
            cleanup.query(Org).filter(Org.id == org_id).delete()
            cleanup.commit()
        finally:
            cleanup.close()


def test_installation_new_permissions_accepted_writes_new_audit_row_when_permissions_actually_change(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=77, org_id=org.id
    )

    _post(
        webhook_client,
        "installation",
        {"action": "new_permissions_accepted", "installation": {"id": 77, "permissions": {"issues": "write"}}},
    )
    _post(
        webhook_client,
        "installation",
        {
            "action": "new_permissions_accepted",
            "installation": {"id": 77, "permissions": {"issues": "write", "pull_requests": "write"}},
        },
    )

    logs = db.query(AuditLog).filter(AuditLog.action == "installation.permissions_accepted").all()
    assert len(logs) == 2


def test_installation_new_permissions_accepted_unknown_install_is_a_noop(db, webhook_client):
    resp = _post(
        webhook_client,
        "installation",
        {"action": "new_permissions_accepted", "installation": {"id": 12345, "permissions": {"issues": "write"}}},
    )
    assert resp.status_code == 200
    assert db.query(AuditLog).filter(AuditLog.action == "installation.permissions_accepted").count() == 0


@pytest.mark.parametrize(
    "installation",
    [
        {"id": "1", "permissions": {"issues": "write"}},
        {"id": True, "permissions": {"issues": "write"}},
        {"id": 1},
    ],
)
def test_installation_new_permissions_accepted_malformed_payload_changes_nothing(db, webhook_client, installation):
    # Installation 1 makes the boolean case meaningful, since True would otherwise
    # look like that id if the type check were removed.
    org = org_repo.get_or_create(db, github_login="acme")
    row = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org.id
    )
    known_permissions = {"issues": "read", "metadata": "read"}
    row.granted_permissions = known_permissions
    db.commit()

    resp = _post(
        webhook_client,
        "installation",
        {"action": "new_permissions_accepted", "installation": installation},
    )

    assert resp.status_code == 200
    db.expire_all()
    stored = installation_repo.list_for_org(db, org_id=org.id)[0]
    assert stored.granted_permissions == known_permissions
    assert stored.permissions_synced_at is None
    assert db.query(AuditLog).filter(AuditLog.action == "installation.permissions_accepted").count() == 0


def test_installation_suspend_and_unsuspend_return_200_without_side_effects(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=88, org_id=org.id
    )
    for action in ("suspend", "unsuspend"):
        resp = _post(webhook_client, "installation", {"action": action, "installation": {"id": 88}})
        assert resp.status_code == 200
    assert len(installation_repo.list_for_org(db, org_id=org.id)) == 1


@pytest.mark.parametrize("payload", [[], None, "x", 1])
@pytest.mark.parametrize("event", ["installation", "push"])
def test_signed_non_object_json_body_returns_400(webhook_client, payload, event):
    # Valid JSON that isn't an object used to reach payload.get() and 500, which GitHub retries.
    assert _post(webhook_client, event, payload).status_code == 400


def test_malformed_json_body_returns_400(webhook_client):
    body = b"not json"
    resp = webhook_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "installation",
            "X-Hub-Signature-256": _sign(body),
        },
    )
    assert resp.status_code == 400


def test_non_ascii_signature_header_is_a_clean_401_not_a_crash(webhook_client):
    # hmac.compare_digest raises TypeError on a `str` with non-ASCII characters.
    # HTTP header values are latin-1, so a raw byte like \xe9 is a valid header on
    # the wire but decodes to a non-ASCII Python str — pass raw bytes (not a str,
    # which httpx would refuse to even encode as a header) to actually exercise
    # that path. Must fail closed with 401, not bubble up as an unhandled 500.
    body = json.dumps({"action": "deleted"}).encode()
    resp = webhook_client.post(
        "/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "installation",
            "X-Hub-Signature-256": b"sha256=\xe9\xe9\xe9\xe9",
        },
    )
    assert resp.status_code == 401


def test_oversized_body_rejected_with_413(webhook_client):
    from src.routers.webhooks import _MAX_BODY_BYTES

    oversized = b"a" * (_MAX_BODY_BYTES + 1)
    resp = webhook_client.post(
        "/webhooks/github",
        content=oversized,
        headers={
            "Content-Type": "application/octet-stream",
            "X-GitHub-Event": "installation",
            "X-Hub-Signature-256": _sign(oversized),
        },
    )
    assert resp.status_code == 413


def test_installation_deleted_ignores_non_integer_installation_id(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(webhook_client, "installation", {"action": "deleted", "installation": {"id": "not-an-int"}})

    assert resp.status_code == 200
    # Nothing should be deleted, and no exception should propagate from a type mismatch
    # hitting the database — an installation_id of the wrong type must be a safe no-op.
    assert len(installation_repo.list_for_org(db, org_id=org.id)) == 1


def test_push_event_writes_webhook_delivery_row_and_queues_it(db, webhook_client, redis_client):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(
        webhook_client,
        "push",
        {"installation": {"id": 42}, "ref": "refs/heads/main"},
        headers_extra={"X-GitHub-Delivery": "delivery-abc-123"},
    )

    assert resp.status_code == 200
    rows = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == "delivery-abc-123").all()
    assert len(rows) == 1
    row = rows[0]
    assert row.event_type == "push"
    assert row.installation_id == 42
    assert row.status == "queued"
    assert row.tenant_id is not None
    assert json.loads(row.payload) == {"installation": {"id": 42}, "ref": "refs/heads/main"}

    entries = redis_client.xrange(_WEBHOOK_STREAM_KEY)
    assert len(entries) == 1
    _, fields = entries[0]
    assert fields["event_type"] == "push"
    assert fields["delivery_row_id"] == str(row.id)
    assert fields["tenant_id"] == str(row.tenant_id)


def test_ingested_event_without_installation_still_queues_with_null_tenant(db, webhook_client, redis_client):
    resp = _post(webhook_client, "issues", {"action": "opened"}, headers_extra={"X-GitHub-Delivery": "delivery-no-inst"})

    assert resp.status_code == 200
    row = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == "delivery-no-inst").first()
    assert row is not None
    assert row.installation_id is None
    assert row.tenant_id is None
    assert row.status == "queued"

    entries = redis_client.xrange(_WEBHOOK_STREAM_KEY)
    assert len(entries) == 1
    assert entries[0][1]["tenant_id"] == ""


@pytest.mark.parametrize("event", ["dependabot_alert", "code_scanning_alert", "secret_scanning_alert"])
def test_security_alert_event_writes_webhook_delivery_row_and_queues_it(event, db, webhook_client, redis_client):
    # These are normalized by event_consumer.py into security_alerts -- this only proves
    # the receiver durably lands them via the same generic path push/issues already use.
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(
        webhook_client,
        event,
        {"installation": {"id": 42}, "action": "created"},
        headers_extra={"X-GitHub-Delivery": f"delivery-{event}"},
    )

    assert resp.status_code == 200
    row = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == f"delivery-{event}").first()
    assert row is not None
    assert row.event_type == event
    assert row.installation_id == 42
    assert row.tenant_id is not None
    assert row.status == "queued"

    entries = redis_client.xrange(_WEBHOOK_STREAM_KEY)
    assert len(entries) == 1
    assert entries[0][1]["event_type"] == event


@pytest.mark.parametrize("event", ["member", "organization"])
def test_collaborators_event_writes_webhook_delivery_row_and_queues_it(event, db, webhook_client, redis_client):
    # member/organization are normalized by event_consumer.py.
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(
        webhook_client,
        event,
        {"installation": {"id": 42}, "action": "added"},
        headers_extra={"X-GitHub-Delivery": f"delivery-{event}"},
    )

    assert resp.status_code == 200
    row = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == f"delivery-{event}").first()
    assert row is not None
    assert row.event_type == event
    assert row.installation_id == 42
    assert row.tenant_id is not None
    assert row.status == "queued"

    entries = redis_client.xrange(_WEBHOOK_STREAM_KEY)
    assert len(entries) == 1
    assert entries[0][1]["event_type"] == event


@pytest.mark.parametrize("event", ["membership", "team"])
def test_membership_and_team_events_are_not_ingested(event, db, webhook_client, redis_client):
    # team-based repo access has no normalizer yet, and ingesting these with nothing to
    # ever consume them meant unbounded accumulation. Must behave exactly like an
    # unrecognized event type -- no row, no stream entry.
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )

    resp = _post(
        webhook_client,
        event,
        {"installation": {"id": 42}, "action": "added"},
        headers_extra={"X-GitHub-Delivery": f"delivery-{event}"},
    )

    assert resp.status_code == 200
    assert db.query(WebhookDelivery).count() == 0
    assert redis_client.xrange(_WEBHOOK_STREAM_KEY) == []


def test_unrecognized_event_type_does_not_write_a_webhook_delivery_row(db, webhook_client, redis_client):
    resp = _post(webhook_client, "ping", {"zen": "hello"})

    assert resp.status_code == 200
    assert db.query(WebhookDelivery).count() == 0
    assert redis_client.xrange(_WEBHOOK_STREAM_KEY) == []


def test_redis_unreachable_still_returns_200_and_marks_row_queue_failed(db, webhook_client, monkeypatch):
    class _BrokenClient:
        def xadd(self, *args, **kwargs):
            raise ConnectionError("redis unreachable")

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _BrokenClient())

    resp = _post(
        webhook_client, "release", {"action": "published"}, headers_extra={"X-GitHub-Delivery": "delivery-redis-down"}
    )

    assert resp.status_code == 200
    row = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == "delivery-redis-down").first()
    assert row is not None
    assert row.status == "queue_failed"


def test_a_late_xadd_failure_does_not_overwrite_a_row_the_worker_already_processed(db, webhook_client, monkeypatch):
    """XADD can raise after Redis accepted the entry (a client timeout); by then the worker may have processed it."""

    class _TimingOutClient:
        def xadd(self, *args, **kwargs):
            db.execute(text("UPDATE webhook_deliveries SET status = 'processed' WHERE delivery_id = 'delivery-late-fail'"))
            raise TimeoutError("xadd timed out after the entry was accepted")

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _TimingOutClient())

    resp = _post(webhook_client, "release", {"action": "published"}, headers_extra={"X-GitHub-Delivery": "delivery-late-fail"})

    assert resp.status_code == 200
    row = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == "delivery-late-fail").one()
    assert row.status == "processed"


def test_route_is_registered_on_the_real_app(db, monkeypatch):
    # Every other test in this file mounts `webhooks_router` on an isolated FastAPI()
    # instance, so they would all still pass even if `src.main` never actually included
    # the router — a dropped `app.include_router(webhooks.router, ...)` in main.py would
    # only surface as a 404 in production. Import the real app the way
    # `uvicorn src.main:app` does and hit the route through it, so a missing/broken
    # registration fails here instead.
    from src.main import app as real_app

    monkeypatch.setattr(settings, "github_app_webhook_secret", SecretStr(_SECRET))
    real_app.dependency_overrides[get_db] = lambda: db
    try:
        resp = _post(TestClient(real_app), "ping", {"zen": "hello"})
    finally:
        real_app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_organization_renamed_applies_the_rename_and_moves_the_saved_token(db, webhook_client, redis_client):
    from src.core.db import SavedToken

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    db.add(SavedToken(org="old-name", encrypted_token="x", tenant_id=org.tenant_id))
    db.commit()

    resp = _post(
        webhook_client,
        "organization",
        {"action": "renamed", "organization": {"id": 321, "login": "new-name"}, "changes": {"login": {"from": "old-name"}}},
    )

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"
    assert db.query(SavedToken).one().org == "new-name"


def test_organization_renamed_for_an_unknown_org_creates_nothing(db, webhook_client, redis_client):
    resp = _post(
        webhook_client,
        "organization",
        {"action": "renamed", "organization": {"id": 999, "login": "ghost"}, "changes": {"login": {"from": "x"}}},
    )

    assert resp.status_code == 200
    assert db.query(Org).filter(Org.github_login == "ghost").count() == 0


def _repo_event(action, *, owner="acme", name, old_name=None, old_owner=None, installation_id=77, repo_id=None, updated_at=None):
    changes = {}
    if old_name:
        changes["repository"] = {"name": {"from": old_name}}
    if old_owner:
        changes["owner"] = {"from": {"organization": {"login": old_owner}}}
    return {
        "action": action,
        "installation": {"id": installation_id},
        "repository": {
            "name": name,
            "owner": {"login": owner},
            **({"id": repo_id} if repo_id else {}),
            **({"updated_at": updated_at} if updated_at else {}),
        },
        "changes": changes,
    }


def _tenant_with_repo_rows(db):
    from datetime import datetime, timedelta, timezone

    from src.core.db import AutomationRepoSetting, CheckWaiver

    org = org_repo.get_or_create(db, github_login="acme", github_org_id=5)
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=77, org_id=org.id
    )
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    waiver = CheckWaiver(
        tenant_id=org.tenant_id, check_id="branch_protection_enabled", repos=["API", "other"], reason="r",
        owner="o", created_by="e", expires_at=datetime.now(timezone.utc) + timedelta(days=5),
    )
    db.add(waiver)
    db.add(AutomationRepoSetting(tenant_id=org.tenant_id, repo="acme/api", feature="pr_nudge", enabled=True))
    db.commit()
    return org, waiver


def test_repository_renamed_rewrites_waivers_and_automation_opt_ins(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    org, waiver = _tenant_with_repo_rows(db)

    resp = _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api"))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["other", "service"]
    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["acme/service"]


def test_a_rename_whose_github_time_is_unparseable_still_applies(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    org, _ = _tenant_with_repo_rows(db)

    # An unparseable updated_at gives the move no event time; it is applied by name, without a time-ordered walk.
    resp = _post(
        webhook_client, "repository",
        _repo_event("renamed", name="service", old_name="api", repo_id=13, updated_at="not-a-date"),
    )

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["acme/service"]


def _alert_filters(db, tenant_id):
    """A destination filtered on the repo and two users' snoozes of it; one has already snoozed the new name."""
    from datetime import datetime, timedelta, timezone

    from src.core.db import NotificationDestination, NotificationSnooze, User

    users = [User(email=f"snooze{i}@e.com", password_hash="x") for i in (1, 2)]
    db.add_all(users)
    db.commit()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    soon = datetime.now(timezone.utc) + timedelta(days=1)
    later = soon + timedelta(days=30)
    dest = NotificationDestination(
        tenant_id=tenant_id, name="d", kind="slack", encrypted_url="x", events=["new_critical_alert"],
        repo_glob="API, !Acme/api,api-*",
    )
    db.add(dest)
    for user, target, until in ((users[0], "Acme/API", soon), (users[1], "acme/api", later),
                                (users[1], "acme/service", soon)):
        db.add(NotificationSnooze(user_id=user.id, tenant_id=tenant_id, scope="repo", target=target, until=until))
    db.commit()
    return dest, users, later


@pytest.mark.parametrize("role", [None, "clevis_api"])
def test_repository_renamed_moves_destination_filters_and_snoozes(db, webhook_client, role):
    from src.core.db import NotificationSnooze

    if role and not db.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
        pytest.skip("the clevis_api role is not provisioned in this database")
    org, _ = _tenant_with_repo_rows(db)
    tenant_id = org.tenant_id
    dest, users, later = _alert_filters(db, tenant_id)

    if role:
        db.execute(text(f"SET ROLE {role}"))
    try:
        resp = _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api"))
    finally:
        db.execute(text("RESET ROLE"))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    assert dest.repo_glob == "service,!acme/service,api-*"
    rows = {r.user_id: (r.target, r.until) for r in db.query(NotificationSnooze)}
    assert db.query(NotificationSnooze).count() == 2
    assert [rows[u.id][0] for u in users] == ["acme/service", "acme/service"]
    assert rows[users[1].id][1] == later  # the later of the two ends


def test_a_snooze_follows_a_case_only_rename_and_matches_alerts_in_any_case(db, webhook_client):
    from src.core.db import NotificationSnooze
    from src.core.db import SecurityAlert
    from src.routers.org_notifications import _repo_not_snoozed

    org, _ = _tenant_with_repo_rows(db)
    tenant_id = org.tenant_id
    _dest, users, _later = _alert_filters(db, tenant_id)

    resp = _post(webhook_client, "repository", _repo_event("renamed", name="API", old_name="api"))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    assert db.query(NotificationSnooze).filter(NotificationSnooze.target == "acme/API").count() == 2
    now = datetime.now(timezone.utc)
    db.add(SecurityAlert(
        tenant_id=tenant_id, repo="acme/api", kind="dependabot", number=1, state="open", created_at=now, updated_at=now
    ))
    db.flush()
    assert db.query(SecurityAlert).filter(*_repo_not_snoozed(["acme/API"])).count() == 0


def test_org_renamed_moves_snoozes_and_full_name_filters(db):
    from src.core.db import NotificationSnooze

    org, _ = _tenant_with_repo_rows(db)
    tenant_id = org.tenant_id
    dest, _users, _later = _alert_filters(db, tenant_id)

    org_repo.get_or_create(db, github_login="newco", github_org_id=5)

    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    assert dest.repo_glob == "API,!newco/api,api-*"
    assert sorted(r.target.lower() for r in db.query(NotificationSnooze)) == ["newco/api", "newco/api", "newco/service"]


def test_repository_transferred_moves_the_automation_key_only(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    org, waiver = _tenant_with_repo_rows(db)

    resp = _post(webhook_client, "repository", _repo_event("transferred", owner="newco", name="api", old_owner="acme"))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["API", "other"]
    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["newco/api"]


def test_repository_renames_delivered_out_of_order_end_at_the_final_name(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    org, waiver = _tenant_with_repo_rows(db)

    _post(webhook_client, "repository", _repo_event("renamed", name="final", old_name="service", repo_id=9))
    resp = _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api", repo_id=9))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["final", "other"]
    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["acme/final"]


def test_repository_renamed_back_to_an_earlier_name_ends_on_it(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    org, waiver = _tenant_with_repo_rows(db)

    _post(webhook_client, "repository", _repo_event(
        "renamed", name="service", old_name="api", repo_id=9, updated_at="2026-12-01T10:00:00Z"
    ))
    _post(webhook_client, "repository", _repo_event(
        "renamed", name="core", old_name="service", repo_id=9, updated_at="2026-12-02T10:00:00Z"
    ))
    # The third move loops back to `api`; the edges left at `api -> service -> core` must not win over it.
    resp = _post(webhook_client, "repository", _repo_event(
        "renamed", name="api", old_name="core", repo_id=9, updated_at="2026-12-03T10:00:00Z"
    ))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["api", "other"]
    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["acme/api"]


def test_repository_transfer_with_a_rename_uses_the_last_recorded_name(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    org, waiver = _tenant_with_repo_rows(db)

    _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api", repo_id=9))
    resp = _post(
        webhook_client, "repository", _repo_event("transferred", owner="newco", name="renamed", old_owner="acme", repo_id=9)
    )

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["other", "renamed"]
    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["newco/renamed"]


def test_repo_move_edges_follow_github_times_not_delivery_order(db):
    from datetime import datetime, timezone

    from src.repositories import repo_move_repo

    org = org_repo.get_or_create(db, github_login="time-org")
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    at = lambda day: datetime(2026, 12, day, 10, tzinfo=timezone.utc)
    assert repo_move_repo.record(db, org.tenant_id, 3, "o/a", "o/b", moved_at=at(1)) == "o/b"
    assert repo_move_repo.record(db, org.tenant_id, 3, "o/b", "o/c", moved_at=at(2)) == "o/c"
    # A redelivery of the older move writes its own (older) time back and still lands on the newer name.
    assert repo_move_repo.record(db, org.tenant_id, 3, "o/a", "o/b", moved_at=at(1)) == "o/c"
    # The chain back to `o/a` is the newest move, so it wins over the edges it loops through.
    assert repo_move_repo.record(db, org.tenant_id, 3, "o/c", "o/a", moved_at=at(3)) == "o/a"
    assert repo_move_repo.last_known_name(db, org.tenant_id, 3) == "o/a"


def test_an_older_move_delivered_late_cannot_replace_a_newer_target(db):
    from datetime import datetime, timezone

    from src.repositories import repo_move_repo

    org = org_repo.get_or_create(db, github_login="late-org")
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    at = lambda day: datetime(2026, 12, day, 10, tzinfo=timezone.utc)
    # GitHub's order: api -> service (t1), service -> api (t2), api -> core (t3); deliveries arrive t3, t2, t1.
    assert repo_move_repo.record(db, org.tenant_id, 4, "o/api", "o/core", moved_at=at(3)) == "o/core"
    assert repo_move_repo.record(db, org.tenant_id, 4, "o/service", "o/api", moved_at=at(2)) == "o/core"
    # The t1 redelivery must not pull the api edge back to "service": the repository really is at "core".
    assert repo_move_repo.record(db, org.tenant_id, 4, "o/api", "o/service", moved_at=at(1)) == "o/core"
    assert repo_move_repo.last_known_name(db, org.tenant_id, 4) == "o/core"


def test_a_move_without_a_github_time_never_replaces_a_dated_edge(db):
    from datetime import datetime, timezone

    from src.repositories import repo_move_repo

    org = org_repo.get_or_create(db, github_login="undated-org")
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert repo_move_repo.record(
        db, org.tenant_id, 5, "o/api", "o/core", moved_at=datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
    ) == "o/core"

    # An unparseable event time says nothing about the order, so it leaves the dated edge alone.
    assert repo_move_repo.record(db, org.tenant_id, 5, "o/api", "o/service") == "o/core"
    assert repo_move_repo.current_name(db, org.tenant_id, "o/api", datetime(2026, 12, 1, tzinfo=timezone.utc)) == "o/core"


def test_repo_move_chain_longer_than_twenty_hops_and_rename_back_loop_resolve(db):
    from src.repositories import repo_move_repo

    org = org_repo.get_or_create(db, github_login="chain-org")
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    for i in range(25, 0, -1):  # delivered newest first
        final = repo_move_repo.record(db, org.tenant_id, 1, f"o/n{i}", f"o/n{i + 1}")
    assert final == "o/n26"

    repo_move_repo.record(db, org.tenant_id, 2, "o/a", "o/b")
    repo_move_repo.record(db, org.tenant_id, 2, "o/b", "o/a")  # renamed back: no terminal target
    assert repo_move_repo.last_known_name(db, org.tenant_id, 2) == "o/a"


def test_repository_renamed_for_an_unknown_installation_changes_nothing(db, webhook_client):
    org, waiver = _tenant_with_repo_rows(db)

    resp = _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api", installation_id=1))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["API", "other"]


def test_organization_renamed_without_a_usable_id_or_login_is_ignored(db, webhook_client, redis_client):
    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)

    resp = _post(webhook_client, "organization", {"action": "renamed", "organization": {"login": "new-name"}})

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "old-name"


def test_organization_renamed_onto_another_connected_orgs_login_is_not_applied(db, webhook_client, redis_client):
    org_repo.get_or_create(db, github_login="taken", github_org_id=111)
    renamed = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)

    resp = _post(
        webhook_client,
        "organization",
        {"action": "renamed", "organization": {"id": 321, "login": "taken"}, "changes": {"login": {"from": "old-name"}}},
    )

    assert resp.status_code == 200
    db.refresh(renamed)
    assert renamed.github_login == "old-name"


def test_organization_renamed_onto_a_connected_org_without_a_github_id_is_not_applied(db, webhook_client, redis_client):
    taken = org_repo.get_or_create(db, github_login="taken")  # connected by login only: no GitHub id yet
    renamed = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)

    resp = _post(
        webhook_client,
        "organization",
        {"action": "renamed", "organization": {"id": 321, "login": "taken"}, "changes": {"login": {"from": "old-name"}}},
    )

    assert resp.status_code == 200
    db.refresh(renamed)
    db.refresh(taken)
    assert renamed.github_login == "old-name" and taken.github_org_id is None


def test_repository_event_without_a_usable_installation_changes_nothing(db, webhook_client):
    org, waiver = _tenant_with_repo_rows(db)
    payload = _repo_event("renamed", name="service", old_name="api")
    del payload["installation"]

    resp = _post(webhook_client, "repository", payload)

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["API", "other"]


def test_repository_event_that_does_not_change_the_name_or_owner_changes_nothing(db, webhook_client):
    org, waiver = _tenant_with_repo_rows(db)

    resp = _post(webhook_client, "repository", _repo_event("renamed", name="api"))

    assert resp.status_code == 200
    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    assert sorted(waiver.repos) == ["API", "other"]


def test_a_permission_grant_drops_that_installations_cached_tokens_only(db, webhook_client, redis_client):
    from datetime import datetime, timezone

    from src.services import github_app

    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=77, org_id=org.id
    )
    expires = datetime.now(timezone.utc).timestamp() + 3000
    for cache in (github_app._cache, github_app._cache_read_only):
        cache[77] = github_app._CachedToken(token="old", expires_at=expires)
        cache[78] = github_app._CachedToken(token="other", expires_at=expires)
    perms = {"issues": "write", "contents": "read", "metadata": "read"}
    try:
        resp = _post(
            webhook_client,
            "installation",
            {"action": "new_permissions_accepted", "installation": {"id": 77, "permissions": perms}},
        )
        assert resp.status_code == 200
        assert 77 not in github_app._cache and 77 not in github_app._cache_read_only
        assert 78 in github_app._cache and 78 in github_app._cache_read_only
        # A redelivery changes nothing (permissions are unchanged), so it leaves other tokens cached.
        github_app._cache[77] = github_app._CachedToken(token="fresh", expires_at=expires)
        _post(webhook_client, "installation", {"action": "new_permissions_accepted", "installation": {"id": 77, "permissions": perms}})
        assert github_app._cache[77].token == "fresh"
    finally:
        github_app.clear_cache()


def test_a_replayed_organization_renamed_delivery_does_not_rename_the_org_back(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="first", github_org_id=321)
    to_second = {"action": "renamed", "organization": {"id": 321, "login": "second"}, "changes": {"login": {"from": "first"}}}
    to_third = {"action": "renamed", "organization": {"id": 321, "login": "third"}, "changes": {"login": {"from": "second"}}}
    _post(webhook_client, "organization", to_second, headers_extra={"X-GitHub-Delivery": "d-1"})
    _post(webhook_client, "organization", to_third, headers_extra={"X-GitHub-Delivery": "d-2"})

    # The same signed body again, under a fresh delivery id (the header is not signed).
    resp = _post(webhook_client, "organization", to_second, headers_extra={"X-GitHub-Delivery": "d-replay"})

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "third"


def test_a_replayed_repository_renamed_delivery_is_applied_once(db, webhook_client):
    from src.core.db import AutomationRepoSetting

    _tenant_with_repo_rows(db)
    to_service = _repo_event("renamed", name="service", old_name="api")
    to_api = _repo_event("renamed", name="api", old_name="service")
    _post(webhook_client, "repository", to_service)
    _post(webhook_client, "repository", to_api)
    _post(webhook_client, "repository", to_service)

    assert [r.repo for r in db.query(AutomationRepoSetting)] == ["acme/api"]


def test_rename_handler_still_runs_when_redis_is_unreachable(db, webhook_client, monkeypatch):
    class _BrokenClient:
        def exists(self, *a, **k):
            raise ConnectionError("redis unreachable")

        def set(self, *a, **k):
            raise ConnectionError("redis unreachable")

        def xadd(self, *a, **k):
            raise ConnectionError("redis unreachable")

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _BrokenClient())
    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)

    resp = _post(
        webhook_client,
        "organization",
        {"action": "renamed", "organization": {"id": 321, "login": "new-name"}, "changes": {"login": {"from": "old-name"}}},
    )

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"


def test_a_failed_rename_is_not_remembered_so_a_retry_applies_it(db, webhook_client, monkeypatch):
    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    body = {"action": "renamed", "organization": {"id": 321, "login": "new-name"}, "changes": {"login": {"from": "old-name"}}}
    real = webhooks_module._handle_organization_renamed
    monkeypatch.setattr(webhooks_module, "_handle_organization_renamed", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        _post(webhook_client, "organization", body)

    monkeypatch.setattr(webhooks_module, "_handle_organization_renamed", real)
    resp = _post(webhook_client, "organization", body)

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"


def test_a_failed_rename_still_raises_when_the_replay_mark_cannot_be_cleared(db, webhook_client, monkeypatch):
    class _NoDeleteClient:
        def exists(self, *a, **k):
            return 0

        def set(self, *a, **k):
            return True

        def delete(self, *a, **k):
            raise ConnectionError("redis gone")

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _NoDeleteClient())
    monkeypatch.setattr(webhooks_module, "_handle_repository_moved", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api"))


_RENAME = {"action": "renamed", "organization": {"id": 321, "login": "new-name"}, "changes": {"login": {"from": "old-name"}}}


def test_a_delivery_that_is_still_being_applied_is_not_applied_a_second_time(db, webhook_client, redis_client):
    import hashlib
    import json

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    body = json.dumps(_RENAME).encode()
    digest = hashlib.sha256(body).hexdigest()
    # Another worker holds the short "applying" mark for this exact body.
    redis_client.set(f"webhook:applying:organization:{digest}", "1", ex=300)

    resp = _post(webhook_client, "organization", _RENAME)

    # Not 2xx: GitHub redelivers, so a mark left by an attempt that died cannot swallow the rename.
    assert resp.status_code == 503
    db.refresh(org)
    assert org.github_login == "old-name"


def test_a_body_first_sent_under_another_event_name_does_not_mark_the_real_handler_applied(db, webhook_client):
    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)

    # The event header is not signed: the same signed body arrives first labelled "repository" ...
    _post(webhook_client, "repository", _RENAME)
    db.refresh(org)
    assert org.github_login == "old-name"
    # ... and must not stop the organization handler from applying it when it arrives correctly labelled.
    assert _post(webhook_client, "organization", _RENAME).status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"


def test_a_delivery_applied_while_this_one_took_the_applying_mark_is_not_applied_again(
    db, webhook_client, redis_client, monkeypatch
):
    import hashlib
    import json

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    digest = hashlib.sha256(json.dumps(_RENAME).encode()).hexdigest()
    real_set = redis_client.set

    def set_then_finish_elsewhere(key, *args, **kwargs):
        ok = real_set(key, *args, **kwargs)
        if key.startswith("webhook:applying:"):  # the first delivery finished just before we took the mark
            real_set(f"webhook:applied:organization:{digest}", "1", ex=60)
        return ok

    monkeypatch.setattr(redis_client, "set", set_then_finish_elsewhere)
    resp = _post(webhook_client, "organization", _RENAME)

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "old-name"
    assert not redis_client.exists(f"webhook:applying:organization:{digest}")


def test_an_attempt_that_died_before_completing_stays_retryable(db, webhook_client, redis_client):
    """A killed process leaves only the short applying mark, which expires: no week-long 'applied' mark exists."""
    import hashlib
    import json

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    digest = hashlib.sha256(json.dumps(_RENAME).encode()).hexdigest()
    redis_client.set(f"webhook:applying:organization:{digest}", "1", ex=300)
    assert not redis_client.exists(f"webhook:applied:organization:{digest}")
    redis_client.delete(f"webhook:applying:organization:{digest}")  # what the TTL does

    resp = _post(webhook_client, "organization", _RENAME)

    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"
    assert redis_client.exists(f"webhook:applied:organization:{digest}")
    assert not redis_client.exists(f"webhook:applying:organization:{digest}")


def test_the_applied_mark_is_written_only_after_the_rename_is_committed(db, webhook_client, monkeypatch):
    events = []
    real_commit = db.commit
    monkeypatch.setattr(db, "commit", lambda: (events.append("commit"), real_commit())[1])

    class _Client:
        def exists(self, *a, **k):
            return 0

        def set(self, key, *a, **k):
            events.append(key.split(":")[1])
            return True

        def delete(self, *a, **k):
            events.append("delete")

        def xadd(self, *a, **k):
            return "1-0"

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _Client())
    org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    _post(webhook_client, "organization", _RENAME)

    # Only what happens after the attempt starts matters (setup and the request itself commit too).
    after_start = events[events.index("applying"):]
    assert after_start.index("commit") < after_start.index("applied")


def test_a_rename_rejected_for_a_conflict_is_not_recorded_as_applied(db, webhook_client, redis_client):
    import hashlib
    import json

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    org_repo.get_or_create(db, github_login="new-name", github_org_id=999)  # another connected org holds the login
    digest = hashlib.sha256(json.dumps(_RENAME).encode()).hexdigest()

    assert _post(webhook_client, "organization", _RENAME).status_code == 200

    db.refresh(org)
    assert org.github_login == "old-name"
    assert not redis_client.exists(f"webhook:applied:organization:{digest}")  # a redelivery may still apply it


def test_a_known_replay_is_never_applied_when_clearing_the_applying_mark_fails(db, webhook_client, monkeypatch):
    calls = {"exists": 0}
    stored: dict = {}
    deletes: list = []

    class _Client:
        def exists(self, *a, **k):
            calls["exists"] += 1
            return 0 if calls["exists"] == 1 else 1  # applied while we were taking the mark

        def set(self, key, value, *a, **k):
            stored[key] = value
            return True

        def get(self, key, *a, **k):
            return stored.get(key)

        def delete(self, key, *a, **k):
            deletes.append(key)
            raise ConnectionError("redis gone")

        def xadd(self, *a, **k):
            return "1-0"

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _Client())
    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    assert _post(webhook_client, "organization", _RENAME).status_code == 200
    db.refresh(org)
    assert org.github_login == "old-name"
    assert len(deletes) == 1 and deletes[0].startswith("webhook:applying:")  # cleanup ran, and its failure was handled


def test_the_applying_mark_is_cleared_even_when_the_second_replay_check_fails(db, webhook_client, redis_client, monkeypatch):
    import hashlib
    import json

    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    digest = hashlib.sha256(json.dumps(_RENAME).encode()).hexdigest()
    real_exists = redis_client.exists
    seen = {"n": 0}

    def flaky_exists(key):
        seen["n"] += 1
        if seen["n"] == 2:
            raise ConnectionError("redis blip")
        return real_exists(key)

    monkeypatch.setattr(redis_client, "exists", flaky_exists)
    assert _post(webhook_client, "organization", _RENAME).status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"  # still applied (fail open) ...
    assert not redis_client.exists(f"webhook:applying:organization:{digest}")  # ... and finalized, no stuck mark


def test_a_redis_failure_after_the_rename_does_not_fail_the_delivery(db, webhook_client, monkeypatch):
    class _Client:
        def exists(self, *a, **k):
            return 0

        def set(self, key, *a, **k):
            if "applied" in key:
                raise ConnectionError("redis gone")
            return True

        def delete(self, *a, **k):
            return 1

        def xadd(self, *a, **k):
            return "1-0"

    monkeypatch.setattr(webhooks_module, "get_redis_client", lambda: _Client())
    org = org_repo.get_or_create(db, github_login="old-name", github_org_id=321)
    resp = _post(webhook_client, "organization", _RENAME)
    assert resp.status_code == 200
    db.refresh(org)
    assert org.github_login == "new-name"


@pytest.mark.parametrize("repository", [{"full_name": "acme/api"}, {"name": "api", "owner": {"login": "acme"}}])
def test_publicized_is_once_per_signed_body_and_installation(db, webhook_client, repository):
    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    payload = {
        "action": "publicized", "installation": {"id": 42}, "sender": {"login": "alice"},
        "repository": repository,
    }
    assert _post(webhook_client, "repository", payload, secret="wrong").status_code >= 400
    for override in ({"installation": {"id": 99}}, {"action": "privatized"}, {"repository": {}}):
        assert _post(webhook_client, "repository", {**payload, **override}).status_code == 200
    set_session_tenant(db, org.tenant_id)
    rows = db.query(AuditLog).filter(AuditLog.action == "repository.made_public")
    assert rows.count() == 0
    for delivery in ("first", "retry"):
        assert _post(webhook_client, "repository", payload, headers_extra={"X-GitHub-Delivery": delivery}).status_code == 200
    set_session_tenant(db, org.tenant_id)
    row = rows.one()
    assert (row.tenant_id, row.target, row.actor) == (org.tenant_id, "acme/api", "alice")


def test_publicized_writer_holds_sweep_slot_before_allocating_audit_id(db, webhook_client, monkeypatch):
    from src.services.sweep_lock import try_acquire_sweep_slot

    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    write = webhooks_module.audit_repo.write
    slots = []

    def observed_write(session, **kwargs):
        with SessionLocal() as other:
            slots.append(try_acquire_sweep_slot(other, "repository_alerts", kwargs["tenant_id"]))
        return write(session, **kwargs)

    monkeypatch.setattr(webhooks_module.audit_repo, "write", observed_write)
    payload = {"action": "publicized", "installation": {"id": 42}, "repository": {"full_name": "acme/api"}}
    assert _post(webhook_client, "repository", payload).status_code == 200
    assert slots == [False]


def _personal_connection(db, *, github_id=4321, login="oldname"):
    from src.core.db import ActivitySyncCursor, ScanResult, User
    from src.repositories import tenant_repo

    user = User(email="renamed@e.com", password_hash="x", github_login=login, github_user_id=github_id)
    db.add(user)
    db.commit()
    installation_repo.create(
        db, account_login=login, account_type="User", auth_mode="app", installation_id=88, owner_user_id=user.id
    )
    tenant_id = tenant_repo.ensure_personal_tenant(db, user.id).id
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    db.add(ActivitySyncCursor(tenant_id=tenant_id, account_login=login, account_type="User"))
    db.add(ScanResult(tenant_id=tenant_id, owner=login, score=1, total_checks=1, failed_checks=0, checks_json="[]",
                      scanned_by_user_id=user.id))
    db.commit()
    return user, tenant_id


def _logins(db, tenant_id):
    from src.core.db import ActivitySyncCursor, GitHubInstallation, ScanResult

    db.expire_all()
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    return (
        [r.account_login for r in db.query(GitHubInstallation).filter(GitHubInstallation.tenant_id == tenant_id)],
        [c.account_login for c in db.query(ActivitySyncCursor).filter(ActivitySyncCursor.tenant_id == tenant_id)],
        [s.owner for s in db.query(ScanResult).filter(ScanResult.tenant_id == tenant_id)],
    )


@pytest.mark.parametrize("role", [None, "clevis_api"])
def test_a_renamed_personal_account_keeps_its_connection(db, webhook_client, role):
    if role and not db.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
        pytest.skip("the clevis_api role is not provisioned in this database")
    user, tenant_id = _personal_connection(db)
    payload = {
        "action": "renamed", "target_type": "User", "installation": {"id": 88},
        "account": {"id": 4321, "login": "newname"}, "changes": {"login": {"from": "oldname"}},
    }

    if role:
        db.execute(text(f"SET ROLE {role}"))
    try:
        resp = _post(webhook_client, "installation_target", payload)
    finally:
        db.execute(text("RESET ROLE"))

    assert resp.status_code == 200
    assert _logins(db, tenant_id) == (["newname"], ["newname"], ["newname"])
    assert user.github_login == "newname"


@pytest.mark.parametrize("account", [{"id": 9999, "login": "newname"}, {"login": "newname"}])
def test_a_personal_rename_for_another_account_changes_nothing(db, webhook_client, account):
    _user, tenant_id = _personal_connection(db)

    resp = _post(webhook_client, "installation_target", {
        "action": "renamed", "target_type": "User", "installation": {"id": 88}, "account": account,
    })

    assert resp.status_code == 200
    assert _logins(db, tenant_id) == (["oldname"], ["oldname"], ["oldname"])


@pytest.mark.parametrize("role", [None, "clevis_api"])
def test_stored_alerts_follow_a_repository_and_an_org_rename(db, webhook_client, role):
    from src.core.db import SecurityAlert

    if role and not db.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
        pytest.skip("the clevis_api role is not provisioned in this database")
    org, _ = _tenant_with_repo_rows(db)
    tenant_id = org.tenant_id
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    for repo, number in (("acme/api", 1), ("acme/api", 2), ("acme/service", 2)):
        now = datetime.now(timezone.utc)
        db.add(SecurityAlert(
            tenant_id=tenant_id, repo=repo, kind="dependabot", number=number, state="open", created_at=now,
            updated_at=now,
        ))
    db.commit()

    def stored():
        db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
        return sorted((a.repo, a.number) for a in db.query(SecurityAlert).populate_existing())

    if role:
        db.execute(text(f"SET ROLE {role}"))
    try:
        assert _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api")).status_code == 200
    finally:
        db.execute(text("RESET ROLE"))
    # Alert 2 already exists under the new name, so its old row is left alone.
    assert stored() == [("acme/api", 2), ("acme/service", 1), ("acme/service", 2)]

    org_repo.get_or_create(db, github_login="newco", github_org_id=5)
    assert stored() == [("newco/api", 2), ("newco/service", 1), ("newco/service", 2)]


def test_a_rename_moves_one_of_two_casings_and_expires_the_sync_record(db, webhook_client):
    from datetime import datetime, timedelta, timezone

    from src.core.db import SecurityAlert, SecurityAlertSync
    from src.repositories import repo_move_repo

    org, _ = _tenant_with_repo_rows(db)
    tenant_id = org.tenant_id
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    now = datetime.now(timezone.utc)
    for repo in ("acme/api", "acme/API"):
        db.add(SecurityAlert(
            tenant_id=tenant_id, repo=repo, kind="dependabot", number=1, state="open", created_at=now, updated_at=now,
        ))
    db.add(SecurityAlertSync(tenant_id=tenant_id, repo="acme/api", kind="dependabot"))
    db.commit()

    assert _post(webhook_client, "repository", _repo_event("renamed", name="service", old_name="api", repo_id=11)).status_code == 200

    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    repos = sorted(a.repo.lower() for a in db.query(SecurityAlert).populate_existing())
    assert repos == ["acme/api", "acme/service"]
    assert db.query(SecurityAlertSync).populate_existing().one().synced_at < now - timedelta(days=30)
    before = now - timedelta(minutes=1)
    assert repo_move_repo.current_name(db, tenant_id, "Acme/API", before) == "acme/service"
    assert [old for old, _ in repo_move_repo.former_names(db, tenant_id, ["acme/Service"])] == ["acme/api"]


def _connected_admin_feed(db, installation_id):
    """An org with a connected installation, an admin, a subscribed destination and the admin's feed client."""
    org = org_repo.get_or_create(db, github_login="suspended-org")
    installation_repo.create(
        db, account_login="suspended-org", account_type="Organization", auth_mode="app",
        installation_id=installation_id, org_id=org.id,
    )
    admin = User(email="admin@suspended.test", name=None, password_hash=None, is_workspace_admin=False)
    db.add(admin)
    db.commit()
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    db.refresh(org)
    notification_repo.create(
        db, tenant_id=org.tenant_id, kind="slack", name="on", encrypted_url="v2:x", events=["app_access_lost"],
        min_score_drop=10, enabled=True,
    )
    app = FastAPI()
    app.include_router(notifications_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: UserOut(id=admin.id, email=admin.email, name=None, is_workspace_admin=False)
    db.execute(text(f"SET app.user_id = {admin.id}"))
    feed_client = TestClient(app)

    def titles():
        items = feed_client.get("/orgs/suspended-org/notifications").json()["items"]
        return [i["title"] for i in items if i["kind"] == "app_access"]

    return org, titles


def _delivery(action, at):
    return {"action": action, "installation": {"id": 4242, "updated_at": at}, "sender": {"login": "owner<1>"}}


def test_suspension_is_recorded_announced_once_and_cleared_on_unsuspend(db, webhook_client):
    org, titles = _connected_admin_feed(db, 4242)
    with patch("src.routers.webhooks.SessionLocal", lambda: nullcontext(db)), patch(
        "src.services.notifications.send", return_value=(True, "ok")
    ) as send, patch("src.services.notifications.allowed_emails_for", return_value=set()):
        assert _post(webhook_client, "installation", _delivery("suspend", "1")).status_code == 200
        assert titles() == ["The GitHub App is suspended"]
        assert installation_repo.list_for_org(db, org_id=org.id)[0].suspended_at is not None
        _post(webhook_client, "installation", _delivery("suspend", "2"))  # already suspended: nothing new
        assert send.call_count == 1
        assert "suspended by owner&lt;1&gt;" in send.call_args.args[2]

        assert _post(webhook_client, "installation", _delivery("unsuspend", "3")).status_code == 200
        assert titles() == []
        assert installation_repo.list_for_org(db, org_id=org.id)[0].suspended_at is None
        assert send.call_count == 1


def test_uninstall_sends_one_final_message_and_leaves_a_feed_item(db, webhook_client):
    _org, titles = _connected_admin_feed(db, 4242)
    with patch("src.routers.webhooks.SessionLocal", lambda: nullcontext(db)), patch(
        "src.services.notifications.send", return_value=(True, "ok")
    ) as send, patch("src.services.notifications.allowed_emails_for", return_value=set()):
        _post(webhook_client, "installation", _delivery("deleted", "1"))
        _post(webhook_client, "installation", _delivery("deleted", "1"))  # redelivery
    assert send.call_count == 1
    assert "was uninstalled" in send.call_args.args[2]
    assert titles() == ["The GitHub App was uninstalled"]


def test_a_disconnect_recorded_before_the_uninstall_webhook_leaves_no_item(db, webhook_client):
    org, titles = _connected_admin_feed(db, 4242)
    audit_repo.write(
        db, actor="admin@suspended.test", action="installation.disconnected", target="suspended-org",
        payload={"installation_id": 4242, "rows_deleted": 0}, tenant_id=org.tenant_id,
    )
    _post(webhook_client, "installation", _delivery("deleted", "1"))
    assert titles() == []


def test_a_late_suspend_delivery_does_not_override_what_github_says_now(db, webhook_client):
    org, titles = _connected_admin_feed(db, 4242)
    with patch("src.services.github_app.get_installation", return_value={"suspended_at": None}):
        assert _post(webhook_client, "installation", _delivery("suspend", "1")).status_code == 200
    assert installation_repo.list_for_org(db, org_id=org.id)[0].suspended_at is None
    assert titles() == []


def test_suspension_events_that_cannot_be_applied_are_harmless(webhook_client):
    assert _post(webhook_client, "installation", {"action": "suspend", "installation": {}}).status_code == 200
    unknown = {"action": "suspend", "installation": {"id": 999999}}
    assert _post(webhook_client, "installation", unknown).status_code == 200


def test_a_failed_announcement_does_not_break_the_delivery(db, webhook_client):
    _connected_admin_feed(db, 4242)
    with patch("src.routers.webhooks.SessionLocal", side_effect=RuntimeError("no database")):
        assert _post(webhook_client, "installation", _delivery("suspend", "1")).status_code == 200


def test_the_app_access_item_can_be_dismissed_and_goes_once_it_no_longer_applies(db, webhook_client):
    org, titles = _connected_admin_feed(db, 4242)
    _post(webhook_client, "installation", _delivery("suspend", "1"))
    app = FastAPI()
    app.include_router(notifications_router)
    app.dependency_overrides[get_db] = lambda: db
    admin = db.query(User).filter(User.email == "admin@suspended.test").one()
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=admin.id, email=admin.email, name=None, is_workspace_admin=False
    )
    client = TestClient(app)
    items = client.get("/orgs/suspended-org/notifications").json()["items"]
    item = next(i["id"] for i in items if i["kind"] == "app_access")
    assert client.post(f"/orgs/suspended-org/notifications/{item}/dismiss").status_code == 204
    assert next(i for i in client.get("/orgs/suspended-org/notifications").json()["items"] if i["id"] == item)["read"]

    # The state was corrected without an unsuspend row: the suspended row alone is not enough for an item.
    install = installation_repo.list_for_org(db, org_id=org.id)[0]
    install.suspended_at = None
    db.commit()
    assert titles() == []

    # An uninstall followed by a reconnect leaves nothing to tell.
    _post(webhook_client, "installation", _delivery("deleted", "2"))
    installation_repo.create(
        db, account_login="suspended-org", account_type="Organization", auth_mode="app",
        installation_id=4243, org_id=org.id,
    )
    assert titles() == []


def test_a_permissions_sync_corrects_the_recorded_suspension(db):
    from src.routers.installations import _sync_suspension

    org = org_repo.get_or_create(db, github_login="acme")
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=42, org_id=org.id
    )
    _sync_suspension(db, 42, {"suspended_at": "2026-12-01T00:00:00Z"}, "system:test")
    assert installation_repo.list_for_org(db, org_id=org.id)[0].suspended_at is not None
    _sync_suspension(db, 42, {"suspended_at": None}, "system:test")
    assert installation_repo.list_for_org(db, org_id=org.id)[0].suspended_at is None


def test_a_newer_suspension_timestamp_is_a_new_episode_and_an_exact_repeat_is_not(db):
    org = org_repo.get_or_create(db, github_login="episodes")
    installation_repo.create(
        db, account_login="episodes", account_type="Organization", auth_mode="app", installation_id=77, org_id=org.id
    )
    first, second = datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc)
    assert installation_repo.set_suspended(db, 77, first, actor="t") == org.tenant_id
    assert installation_repo.set_suspended(db, 77, first, actor="t") is None
    assert installation_repo.set_suspended(db, 77, second, actor="t", exact=False) is None
    assert installation_repo.set_suspended(db, 77, second, actor="t") == org.tenant_id


def test_disconnecting_from_clevis_sends_no_uninstall_message_and_leaves_no_item(db, webhook_client):
    org, titles = _connected_admin_feed(db, 4242)
    with patch("src.routers.webhooks._disconnecting_from_clevis", return_value=True), patch(
        "src.routers.webhooks.SessionLocal", lambda: nullcontext(db)
    ), patch("src.services.notifications.send", return_value=(True, "ok")) as send:
        _post(webhook_client, "installation", _delivery("deleted", "1"))
    audit_repo.write(
        db, actor="a@b.c", action="installation.disconnected", target=org.github_login, payload={},
        tenant_id=org.tenant_id,
    )
    assert send.call_count == 0
    assert titles() == []
