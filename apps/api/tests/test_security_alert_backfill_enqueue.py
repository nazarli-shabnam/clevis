"""The alert backfill is enqueued with the activity backfill, once, until it has recorded something (#814)."""
import pytest
from sqlalchemy import text

from src.core.db import Job
from src.repositories import installation_repo, org_repo
from src.services import backfill_service

JOB = "github.backfill_security_alerts"


def _enqueue(db, org):
    backfill_service.enqueue(db, tenant_id=org.tenant_id, account_login="acme", account_type="Organization", token="ghp_x")


def _alert_jobs(db):
    return db.query(Job).filter(Job.job_type == JOB).all()


def test_enqueues_the_alert_backfill_alongside_the_activity_backfill(db):
    org = org_repo.get_or_create(db, github_login="acme")
    _enqueue(db, org)

    (job,) = _alert_jobs(db)
    assert job.tenant_id == org.tenant_id and job.status == "queued"
    assert db.query(Job).filter(Job.job_type == "github.backfill_repo_events").count() == 1
    assert "ghp_x" not in job.payload  # the token is encrypted like the other job's


def test_not_enqueued_again_while_one_is_pending(db):
    org = org_repo.get_or_create(db, github_login="acme")
    _enqueue(db, org)
    _enqueue(db, org)

    assert len(_alert_jobs(db)) == 1


def test_not_enqueued_once_alerts_have_been_synced(db):
    org = org_repo.get_or_create(db, github_login="acme")
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.execute(
        text("INSERT INTO security_alert_syncs (tenant_id, repo, kind) VALUES (:t, 'acme/api', 'dependabot')"),
        {"t": org.tenant_id},
    )
    db.commit()

    _enqueue(db, org)

    assert _alert_jobs(db) == []


@pytest.mark.parametrize(("repo", "state", "expected"), [
    ("acme/new", "open", 1), ("ACME/API", "open", 0), ("acme/new", "fixed", 0),
])
def test_fresh_sync_does_not_mask_a_webhook_only_repository(db, repo, state, expected):
    org = org_repo.get_or_create(db, github_login="acme")
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.execute(text(
        "INSERT INTO security_alert_syncs (tenant_id, repo, kind) "
        "VALUES (:t, 'acme/api', 'dependabot'), (:t, 'acme/api', 'code_scanning')"
    ), {"t": org.tenant_id})
    db.execute(text(
        "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, created_at, updated_at) "
        "VALUES (:t, :repo, 'dependabot', 1, :state, now(), now())"
    ), {"t": org.tenant_id, "repo": repo, "state": state})
    db.commit()

    _enqueue(db, org)
    _enqueue(db, org)
    assert len(_alert_jobs(db)) == expected
    if expected:
        _finish_an_hour_ago(db, "done")
        _enqueue(db, org)
        assert len(_alert_jobs(db)) == 1  # preserve the cooldown for incomplete runs


@pytest.mark.parametrize(("status", "job_days", "age_days", "expected"), [
    ("done", 3, 4, 1), ("done", 3, 1, 2), ("failed", 3, 4, 2), ("done", 32, 33, 2),
])
def test_unreadable_webhook_repo_does_not_force_daily_tenant_backfills(db, status, job_days, age_days, expected):
    org = org_repo.get_or_create(db, github_login="acme")
    _enqueue(db, org)
    db.execute(text(
        "UPDATE jobs SET status = :status, created_at = now() - make_interval(days => :days), "
        "updated_at = now() - make_interval(days => :days) + interval '1 hour' WHERE job_type = :job"
    ), {"status": status, "days": job_days, "job": JOB})
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.execute(text(
        "INSERT INTO security_alert_syncs (tenant_id, repo, kind) VALUES (:t, 'acme/api', 'dependabot')"
    ), {"t": org.tenant_id})
    db.execute(text(
        "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, created_at, updated_at, ingested_at) "
        "VALUES (:t, 'acme/unreadable', 'dependabot', 1, 'open', now(), now(), now() - make_interval(days => :days))"
    ), {"t": org.tenant_id, "days": age_days})
    db.commit()

    _enqueue(db, org)
    assert len(_alert_jobs(db)) == expected


@pytest.mark.parametrize("gap", [None, "dependabot", "code_scanning"])
def test_secret_scanning_only_stops_repeat_jobs_but_not_a_new_gap(db, gap):
    org = org_repo.get_or_create(db, github_login="acme")
    _enqueue(db, org)
    db.execute(text(
        "UPDATE jobs SET status = 'done', created_at = now() - interval '3 days', "
        "updated_at = now() - interval '2 days' WHERE job_type = :job"
    ), {"job": JOB})
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.execute(text(
        "INSERT INTO security_alert_syncs (tenant_id, repo, kind) VALUES (:t, 'acme/api', 'secret_scanning')"
    ), {"t": org.tenant_id})
    if gap:
        db.execute(text(
            "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, created_at, updated_at) "
            "VALUES (:t, 'acme/api', :kind, 1, 'open', now(), now())"
        ), {"t": org.tenant_id, "kind": gap})
    db.commit()
    _enqueue(db, org)
    assert len(_alert_jobs(db)) == (2 if gap else 1)


@pytest.mark.parametrize("old_alert, listed", [(False, False), (True, False), (False, True)])
def test_rename_needs_a_post_move_backfill_even_when_another_repo_is_fresh(db, old_alert, listed):
    from src.repositories import repo_move_repo, security_alert_repo

    org = org_repo.get_or_create(db, github_login="acme")
    tenant = org.tenant_id
    _enqueue(db, org)
    db.execute(text(
        "UPDATE jobs SET status = 'done', created_at = now() - interval '4 days', "
        "updated_at = now() - interval '3 days' WHERE job_type = :job"
    ), {"job": JOB})
    db.execute(text(f"SET app.tenant_id = {int(tenant)}"))
    db.execute(text(
        "INSERT INTO security_alert_syncs (tenant_id, repo, kind) "
        "VALUES (:t, 'acme/other', 'dependabot'), (:t, 'Acme/Old', 'dependabot')"
    ), {"t": tenant})
    if old_alert:
        db.execute(text(
            "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, created_at, updated_at, ingested_at) "
            "VALUES (:t, 'acme/old', 'dependabot', 1, 'open', now(), now(), now() - interval '5 days')"
        ), {"t": tenant})
    repo_move_repo.record(db, tenant, 7, "acme/old", "acme/new")
    security_alert_repo.rename_repo(db, tenant, "acme/old", "acme/new")
    if listed:
        db.execute(text(
            "INSERT INTO security_alert_syncs (tenant_id, repo, kind) "
            "VALUES (:t, 'acme/new', 'dependabot'), (:t, 'acme/new', 'code_scanning')"
        ), {"t": tenant})
        db.commit()
        _enqueue(db, org)
        assert len(_alert_jobs(db)) == 1
        return
    db.commit()

    _enqueue(db, org)
    _enqueue(db, org)
    assert len(_alert_jobs(db)) == 2  # pre-rename run plus a single pending retry
    db.execute(text(f"SET app.tenant_id = {int(tenant)}"))
    db.execute(text("UPDATE repo_move_edges SET created_at = now() - interval '3 days' WHERE tenant_id = :t"), {"t": tenant})
    db.execute(text(
        "UPDATE jobs SET status = 'done', created_at = now() - interval '2 days', "
        "updated_at = now() - interval '2 days' WHERE job_type = :job AND status = 'queued'"
    ), {"job": JOB})
    db.commit()
    _enqueue(db, org)
    assert len(_alert_jobs(db)) == 2  # the old key is still expired, but a post-move attempt completed


def test_enqueued_again_once_the_sync_record_has_aged_out(db):
    org = org_repo.get_or_create(db, github_login="acme")
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.execute(
        text(
            "INSERT INTO security_alert_syncs (tenant_id, repo, kind, synced_at) "
            "VALUES (:t, 'acme/api', 'dependabot', now() - interval '31 days')"
        ),
        {"t": org.tenant_id},
    )
    db.commit()

    _enqueue(db, org)

    assert len(_alert_jobs(db)) == 1


def test_not_retried_right_after_a_run_that_recorded_nothing_or_failed(db):
    org = org_repo.get_or_create(db, github_login="acme")
    _enqueue(db, org)
    for status in ("done", "failed"):
        db.execute(text("UPDATE jobs SET status = :s WHERE job_type = :j"), {"s": status, "j": JOB})
        db.commit()
        _enqueue(db, org)
        assert len(_alert_jobs(db)) == 1, status


def _install(db, org, installation_id):
    return installation_repo.upsert(
        db,
        account_login="acme",
        account_type="Organization",
        auth_mode="app",
        installation_id=installation_id,
        org_id=org.id,
    )


def _finish_an_hour_ago(db, status):
    """The test runs in one transaction, where now() stands still, so the job is moved into the past instead."""
    db.execute(
        text(
            "UPDATE jobs SET status = :s, created_at = now() - interval '2 hours', "
            "updated_at = now() - interval '1 hour' WHERE job_type = :j"
        ),
        {"s": status, "j": JOB},
    )
    db.commit()


@pytest.mark.parametrize("status", ["done", "failed", "processing"])
def test_a_job_of_an_earlier_installation_does_not_hold_it_off(db, status):
    """The uninstall deleted the alerts that job recorded, so a reinstall has to read them again (#2366)."""
    org = org_repo.get_or_create(db, github_login="acme")
    _install(db, org, 555)
    _enqueue(db, org)
    _finish_an_hour_ago(db, status)
    installation_repo.delete_by_installation_id(db, 555)

    _install(db, org, 556)
    _enqueue(db, org)
    assert sorted(job.status for job in _alert_jobs(db)) == sorted([status, "queued"])

    _enqueue(db, org)
    assert len(_alert_jobs(db)) == 2  # the new installation's own job still counts


@pytest.mark.parametrize("status", ["done", "failed"])
def test_a_resync_of_the_same_installation_does_not_repeat_a_recent_run(db, status):
    org = org_repo.get_or_create(db, github_login="acme")
    row = _install(db, org, 555)
    db.execute(
        text("UPDATE github_installations SET created_at = now() - interval '3 hours' WHERE id = :i"), {"i": row.id}
    )
    _enqueue(db, org)
    _finish_an_hour_ago(db, status)

    _install(db, org, 555)
    _enqueue(db, org)

    assert len(_alert_jobs(db)) == 1


def test_other_tenants_syncs_do_not_suppress_it(db):
    other = org_repo.get_or_create(db, github_login="other-org")
    db.execute(text(f"SET app.tenant_id = {int(other.tenant_id)}"))
    db.execute(
        text("INSERT INTO security_alert_syncs (tenant_id, repo, kind) VALUES (:t, 'other-org/x', 'dependabot')"),
        {"t": other.tenant_id},
    )
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")

    _enqueue(db, org)

    assert len(_alert_jobs(db)) == 1


def test_both_jobs_are_committed_together_so_a_sweep_lock_spans_them(db, monkeypatch):
    org = org_repo.get_or_create(db, github_login="acme")
    commits = []
    real_commit = db.commit
    monkeypatch.setattr(db, "commit", lambda: (commits.append(db.query(Job).count()), real_commit())[1])

    _enqueue(db, org)

    # One commit, taken only after both jobs were added (the first one would end the lock's transaction).
    assert commits == [2]


def test_a_job_enqueued_in_a_transaction_older_than_the_installation_still_counts(db):
    """As when a gap-heal pass is under way while the App is installed: now() there is before the installation."""
    org = org_repo.get_or_create(db, github_login="acme")
    _install(db, org, 111)
    db.execute(text("UPDATE github_installations SET created_at = clock_timestamp()"))
    _enqueue(db, org)
    _enqueue(db, org)

    assert len(_alert_jobs(db)) == 1
