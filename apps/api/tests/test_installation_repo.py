"""Tests for installation_repo.upsert, focused on the concurrent-sync race path."""

from unittest.mock import patch

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query

from src.core.db import GitHubInstallation
from src.repositories import installation_repo, org_repo


def _acme_org_id(db) -> int:
    # github_installations.org_id has a foreign key to orgs.id -- needs a real row.
    return org_repo.get_or_create(db, github_login="acme").id


def test_upsert_creates_new_row(db):
    org_id = _acme_org_id(db)
    row = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org_id
    )
    assert row.account_login == "acme"
    assert row.installation_id == 1


def test_upsert_sets_tenant_id_for_org_scoped_installation(db):
    from src.core.db import Tenant

    org_id = _acme_org_id(db)
    row = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org_id
    )
    assert row.tenant_id is not None
    tenant = db.query(Tenant).filter(Tenant.id == row.tenant_id).first()
    assert tenant.kind == "org"
    assert tenant.org_id == org_id


def test_upsert_sets_tenant_id_for_personal_installation(db):
    from src.core.db import Tenant, User

    user = User(email="dev2@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)

    row = installation_repo.upsert(
        db, account_login="octocat", account_type="User", auth_mode="app", installation_id=7, owner_user_id=user.id
    )

    assert row.tenant_id is not None
    tenant = db.query(Tenant).filter(Tenant.id == row.tenant_id).first()
    assert tenant.kind == "personal"
    assert tenant.personal_user_id == user.id


def test_upsert_update_branch_backfills_tenant_id(db):
    org_id = _acme_org_id(db)
    installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org_id
    )
    updated = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=2, org_id=org_id
    )
    assert updated.tenant_id is not None


def test_upsert_updates_existing_row(db):
    org_id = _acme_org_id(db)
    installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org_id
    )
    updated = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=2, org_id=org_id
    )
    assert updated.installation_id == 2


def test_upsert_falls_back_to_update_on_concurrent_sync_race(db):
    # Simulates a concurrent sync: the existence check misses, the insert hits the unique
    # constraint, and upsert must recover by updating the existing row.
    org_id = _acme_org_id(db)
    existing = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org_id
    )

    original_first = Query.first
    calls = {"n": 0}

    def racy_first(self):
        if self.column_descriptions[0]["entity"] is not GitHubInstallation:
            return original_first(self)
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return original_first(self)

    with patch.object(Query, "first", racy_first):
        result = installation_repo.upsert(
            db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=2, org_id=org_id
        )

    assert result.id == existing.id
    assert result.installation_id == 2


def test_upsert_reraises_when_the_integrity_error_was_not_actually_a_race(db):
    # An FK-violation IntegrityError has no row to fall back to, so it must re-raise.
    with pytest.raises(IntegrityError):
        installation_repo.upsert(
            db,
            account_login="acme",
            account_type="Organization",
            auth_mode="app",
            installation_id=1,
            org_id=999999,
        )


def test_get_for_org_matches_regardless_of_login_casing(db):
    # Ownership checks compare logins case-insensitively, so this lookup must too.
    org_id = _acme_org_id(db)
    installation_repo.upsert(
        db, account_login="Acme", account_type="Organization", auth_mode="app", installation_id=1, org_id=org_id
    )

    found = installation_repo.get_for_org(db, org_id=org_id, account_login="acme")

    assert found is not None
    assert found.installation_id == 1


def test_get_for_user_matches_regardless_of_login_casing(db):
    from src.core.db import User

    user = User(email="dev@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    installation_repo.upsert(
        db,
        account_login="Octocat",
        account_type="User",
        auth_mode="app",
        installation_id=7,
        owner_user_id=user.id,
    )

    found = installation_repo.get_for_user(db, owner_user_id=user.id, account_login="octocat")

    assert found is not None
    assert found.installation_id == 7


def test_resync_without_installation_id_keeps_the_stored_id(db):
    org_id = _acme_org_id(db)
    installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=77, org_id=org_id
    )
    row = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=None, org_id=org_id
    )
    assert row.installation_id == 77


def test_last_uninstall_purges_the_tenants_github_data(db):
    from sqlalchemy import text

    from src.repositories import automation_settings_repo

    org_id = _acme_org_id(db)
    row = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=88, org_id=org_id
    )
    tenant_id = row.tenant_id
    automation_settings_repo.upsert(db, tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_only")
    db.execute(
        text("INSERT INTO org_members (tenant_id, login, avatar_url, role, added_at) VALUES (:t, 'octo', '', 'member', NOW())"),
        {"t": tenant_id},
    )
    db.commit()

    count, _ = installation_repo.delete_by_installation_id(db, 88)

    assert count == 1
    assert automation_settings_repo.list_for_feature(db, tenant_id, "dependabot_triage") == []
    assert db.execute(text("SELECT count(*) FROM org_members WHERE tenant_id = :t"), {"t": tenant_id}).scalar() == 0


def test_create_adopts_recent_tenantless_deliveries_for_the_installation(db):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from src.core.db import WebhookDelivery

    def delivery(name, installation_id, status="queued", age_days=0):
        row = WebhookDelivery(
            delivery_id=name, event_type="push", installation_id=installation_id, payload=b"{}", status=status
        )
        db.add(row)
        db.commit()
        db.execute(
            text("UPDATE webhook_deliveries SET received_at = :ts WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(days=age_days), "id": row.id},
        )
        db.commit()

    delivery("mine", 7)
    delivery("other-installation", 8)
    delivery("too-old", 7, age_days=30)
    delivery("already-done", 7, status="processed")

    row = installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7,
        org_id=_acme_org_id(db),
    )

    tenants = {d.delivery_id: d.tenant_id for d in db.query(WebhookDelivery).all()}
    assert tenants == {"mine": row.tenant_id, "other-installation": None, "too-old": None, "already-done": None}


def _add_tenantless_deliveries(db, *deliveries):
    """Add queued deliveries for installation 7, given as (delivery_id, event_type, age in hours)."""
    from datetime import datetime, timedelta, timezone

    from src.core.db import WebhookDelivery

    for name, event_type, age_hours in deliveries:
        db.add(WebhookDelivery(
            delivery_id=name, event_type=event_type, installation_id=7, payload=b"{}", status="queued",
            received_at=datetime.now(timezone.utc) - timedelta(hours=age_hours),
        ))
    db.commit()


def _connect_installation_7(db):
    return installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7,
        org_id=_acme_org_id(db),
    )


def test_adopted_deliveries_of_any_age_are_put_on_the_stream(db):
    from unittest.mock import MagicMock, patch

    from src.core.db import WebhookDelivery

    _add_tenantless_deliveries(
        db,
        ("fresh", "push", 2),
        ("three-days", "secret_scanning_alert", 72),
        ("six-days", "member", 144),
        ("too-old", "push", 24 * 8),
        ("no-consumer-membership", "membership", 72),
        ("no-consumer-team", "team", 2),
    )
    ids = {d.delivery_id: d.id for d in db.query(WebhookDelivery).all()}
    client = MagicMock()

    def xadd(_stream, fields, **_kwargs):
        # The consumer drops the entry of a row without a tenant, so the adoption must be committed by now.
        assert not db.in_transaction()

    client.xadd.side_effect = xadd
    with patch("src.repositories.installation_repo.get_redis_client", return_value=client):
        row = _connect_installation_7(db)
        tenant_id = row.tenant_id
        db.commit()
        _connect_installation_7(db)  # a second sync finds nothing left to adopt

    assert [call.args for call in client.xadd.call_args_list] == [
        ("webhook_events", {"delivery_row_id": ids[name], "event_type": event_type, "tenant_id": tenant_id})
        for name, event_type in (("fresh", "push"), ("three-days", "secret_scanning_alert"), ("six-days", "member"))
    ]


def test_adoption_with_redis_down_leaves_every_delivery_retryable(db):
    from unittest.mock import MagicMock, patch

    from src.core.db import WebhookDelivery

    # "aging" is just inside the requeue sweep's 24 hours, and past them by the time the sweep runs.
    _add_tenantless_deliveries(
        db, ("sent", "push", 72), ("fresh", "push", 2), ("aging", "push", 23.99), ("old", "push", 72),
    )
    ids = {d.delivery_id: d.id for d in db.query(WebhookDelivery).all()}
    client = MagicMock()
    client.xadd.side_effect = [None, ConnectionError("redis down")]
    with patch("src.repositories.installation_repo.get_redis_client", return_value=client):
        tenant_id = _connect_installation_7(db).tenant_id  # connecting still works

    assert client.xadd.call_count == 2  # no further attempts while Redis is down
    db.expire_all()
    # Everything that was not sent waits for the next sync.
    assert {d.delivery_id: d.tenant_id for d in db.query(WebhookDelivery).all()} == {
        "sent": tenant_id, "fresh": None, "aging": None, "old": None,
    }
    assert {d.status for d in db.query(WebhookDelivery).all()} == {"queued"}

    client.xadd.reset_mock(side_effect=True)
    with patch("src.repositories.installation_repo.get_redis_client", return_value=client):
        _connect_installation_7(db)
    assert [call.args[1]["delivery_row_id"] for call in client.xadd.call_args_list] == [
        ids["fresh"], ids["aging"], ids["old"],
    ]


def test_adoption_does_nothing_once_the_installation_is_gone(db):
    from src.core.db import WebhookDelivery

    db.add(WebhookDelivery(delivery_id="late", event_type="push", installation_id=7, payload=b"{}", status="queued"))
    db.commit()

    # No github_installations row for (7, tenant): an uninstall committed between upsert and adoption.
    assert installation_repo.adopt_orphan_deliveries(db, 7, tenant_id=_acme_org_id(db)) == 0
    assert db.query(WebhookDelivery).one().tenant_id is None


def test_adoption_waits_for_a_concurrent_uninstall_holding_the_tenant_lock(db, _engine):
    import pytest
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    tenant_id = _acme_org_id(db)
    with _engine.connect() as other_conn:
        other_conn.begin()
        # What delete_by_installation_id holds from its row delete until its purge commits.
        other_conn.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :t)"),
            {"ns": installation_repo._TENANT_INSTALL_LOCK_NS, "t": tenant_id},
        )
        db.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(DBAPIError):
            installation_repo.adopt_orphan_deliveries(db, 7, tenant_id=tenant_id)
        other_conn.rollback()


def _jobs(db, tenant_id):
    from sqlalchemy import text

    return {
        r.id: r
        for r in db.execute(
            text("SELECT id, status, result, payload FROM jobs WHERE tenant_id = :t"), {"t": tenant_id}
        )
    }


def test_last_uninstall_fails_the_tenants_queued_jobs_but_not_running_or_other_tenants(db):
    from src.repositories import job_repo
    from src.services.sweep_lock import INSTALLATION_REMOVED_MESSAGE

    org_id = _acme_org_id(db)
    row = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=89, org_id=org_id
    )
    t = row.tenant_id
    queued = job_repo.enqueue(db, "github.backfill_repo_events", {"token": "secret", "x": 1}, t)
    retrying = job_repo.enqueue(db, "github.reconcile_org_membership", {"token": "secret"}, t)
    running = job_repo.enqueue(db, "github.backfill_repo_events", {"token": "secret"}, t, status="processing")
    other_tenant = org_repo.ensure_tenant_linked(db, org_repo.get_or_create(db, github_login="other-org")).tenant_id
    other = job_repo.enqueue(db, "github.backfill_repo_events", {"token": "secret"}, other_tenant)

    installation_repo.delete_by_installation_id(db, 89)

    jobs = _jobs(db, t)
    for jid in (queued, retrying):
        assert jobs[jid].status == "failed"
        assert jobs[jid].result == INSTALLATION_REMOVED_MESSAGE
        assert "secret" not in jobs[jid].payload
    assert jobs[running].status == "processing"
    assert _jobs(db, other_tenant)[other].status == "queued"


def test_jobs_failed_by_an_uninstall_do_not_hold_off_the_sweeps_after_a_reinstall(db):
    from datetime import datetime, timedelta, timezone

    from src.repositories import job_repo
    from src.services.sweep_lock import has_blocking_job

    org_id = _acme_org_id(db)
    row = installation_repo.upsert(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=90, org_id=org_id
    )
    t = row.tenant_id
    job_repo.enqueue(db, "github.backfill_repo_events", {"token": "x"}, t)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    assert has_blocking_job(db, "github.backfill_repo_events", t, cutoff) is True

    installation_repo.delete_by_installation_id(db, 90)

    assert has_blocking_job(db, "github.backfill_repo_events", t, cutoff) is False
