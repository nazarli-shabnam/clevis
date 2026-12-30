"""Enqueue a one-shot install-time activity backfill.

Mirrors cache_service.clear()'s job-enqueue pattern: Fernet-encrypt the token for the
worker payload, then insert a `jobs` row for the worker's SELECT ... FOR UPDATE SKIP
LOCKED poll loop. See apps/worker/src/backfill.py and worker.py's
_handle_backfill_repo_events for the worker-side handler.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.repositories import job_repo
from src.services.job_token import job_token_fields
from src.services.sweep_lock import has_blocking_job

ALERTS_JOB_TYPE = "github.backfill_security_alerts"
# How long a security_alert_syncs record is trusted. Webhooks keep a synced repo current, so this only bounds
# the damage of a missed one: past it the matrix asks GitHub live again and the next gap-heal re-reads the alerts.
ALERT_SYNC_TTL = timedelta(days=30)
# An alert backfill that failed, or finished without recording anything, is not re-enqueued for this long (it
# would otherwise mint a new job and token on every install/gap-heal pass).
_ALERTS_RETRY_AFTER = timedelta(hours=24)


def enqueue(db: Session, *, tenant_id: int, account_login: str, account_type: str, token: str) -> int:
    """Enqueue the activity backfill and, if this tenant's open security alerts were never read, the alert
    backfill too. Both call sites (install time, gap-heal) go through here, so existing installs pick up the
    alert backfill on their next gap-heal pass."""
    token_fields = job_token_fields(token)
    _enqueue_security_alerts_if_needed(
        db, tenant_id=tenant_id, account_login=account_login, account_type=account_type, token_fields=token_fields
    )
    return job_repo.enqueue(
        db,
        "github.backfill_repo_events",
        {
            "tenant_id": tenant_id,
            "account_login": account_login,
            "account_type": account_type,
            **token_fields,
        },
        tenant_id=tenant_id,
    )


def _enqueue_security_alerts_if_needed(
    db: Session, *, tenant_id: int, account_login: str, account_type: str, token_fields: dict
) -> None:
    """Refresh expired coverage and new webhook-only inventory, respecting active jobs and the retry cooldown."""
    # security_alert_syncs is tenant-isolated: set the context for this read (SET LOCAL, ends with the commit).
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    # A job enqueued before the current installation was connected says nothing about it: the uninstall purged the
    # alerts and sync records that job wrote. The row was deleted with it, so created_at is the reinstall time.
    installed_at = db.execute(
        text("SELECT max(created_at) FROM github_installations WHERE tenant_id = :t"), {"t": tenant_id}
    ).scalar()
    # Any completed kind can suppress repeat work, but only the same (repo, kind) fills a webhook gap.
    # Count a completed run queued after the earliest still-open alert as an attempt.
    # Suppress repeated tenant-wide work for that gap, without claiming coverage.
    already = db.execute(
        text("""
            WITH fresh AS (
                SELECT lower(repo) AS repo, kind FROM security_alert_syncs
                WHERE tenant_id = :t AND synced_at >= :fresh
            ), attempted AS (
                SELECT COALESCE(max(created_at), '-infinity') AS at FROM jobs
                WHERE tenant_id = :t AND job_type = :job_type AND status = 'done'
                  AND created_at >= :fresh
                  AND created_at >= COALESCE(CAST(:installed_at AS timestamptz), '-infinity')
            )
            SELECT 1 FROM attempted WHERE EXISTS (SELECT 1 FROM fresh) AND NOT EXISTS (
                SELECT lower(repo), kind FROM security_alerts
                WHERE tenant_id = :t AND state = 'open' AND kind IN ('dependabot', 'code_scanning')
                GROUP BY lower(repo), kind
                HAVING min(ingested_at) > attempted.at
                EXCEPT SELECT repo, kind FROM fresh
            ) AND NOT EXISTS (
                -- A rename expires the old listing even for an empty repository. A job
                -- queued before the move could only have attempted the old name.
                SELECT 1 FROM repo_move_edges m JOIN security_alert_syncs s
                  ON s.tenant_id = m.tenant_id AND lower(s.repo) = m.old_name
                WHERE m.tenant_id = :t AND m.created_at > attempted.at
                  AND s.synced_at = 'epoch' AND s.kind IN ('dependabot', 'code_scanning')
                  AND NOT EXISTS (SELECT 1 FROM fresh f WHERE f.repo = m.new_name AND f.kind = s.kind)
            )
        """),
        {"t": tenant_id, "fresh": datetime.now(timezone.utc) - ALERT_SYNC_TTL,
         "job_type": ALERTS_JOB_TYPE, "installed_at": installed_at},
    ).fetchone()
    if already is not None:
        return
    cutoff = datetime.now(timezone.utc) - _ALERTS_RETRY_AFTER
    if has_blocking_job(db, ALERTS_JOB_TYPE, tenant_id, cutoff, created_since=installed_at):
        return
    # A job that finished but recorded nothing (e.g. the token can read no alerts at all) is not retried every
    # pass either: it would cost a request per repo and kind each time.
    ran_recently = db.execute(
        text(
            "SELECT 1 FROM jobs WHERE job_type = :job_type AND tenant_id = :t AND status = 'done' "
            "AND updated_at >= :cutoff AND created_at >= COALESCE(CAST(:installed_at AS timestamptz), '-infinity') "
            "LIMIT 1"
        ),
        {"job_type": ALERTS_JOB_TYPE, "t": tenant_id, "cutoff": cutoff, "installed_at": installed_at},
    ).fetchone()
    if ran_recently is not None:
        return
    job_repo.enqueue(
        db,
        ALERTS_JOB_TYPE,
        {
            "tenant_id": tenant_id,
            "account_login": account_login,
            "account_type": account_type,
            **token_fields,
        },
        tenant_id=tenant_id,
        # No commit: the caller's repo-events enqueue commits both, so the gap-heal sweep's transaction-scoped
        # advisory lock covers the whole check-then-enqueue window and a crash leaves neither or both.
        commit=False,
    )
