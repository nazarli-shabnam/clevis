"""Shared advisory-lock helper for the periodic sweep loops. Both do a plain
check-then-enqueue for whether a job is already active for a tenant -- safe within a
single sweep pass, but not across two concurrent passes (e.g. two API replicas), where
both could pass the check before either enqueues, producing a duplicate job.

pg_try_advisory_xact_lock serializes the check-then-enqueue around a (job_type, tenant_id)
key, transaction-scoped (released at the caller's next commit/rollback). Non-blocking (the
`_try` variant): a sweep tick that loses the race should skip this tenant and retry next
tick, not stall waiting for another replica.
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session


REPOSITORY_ALERTS = "repository_alerts"


def lock_repository_alert_writer(db: Session, tenant_id: int) -> None:
    """Serialize publication inserts before allocating audit IDs. A sweep can skip a busy tenant,
    but a webhook must wait for its turn so a later ID cannot commit and be announced first."""
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:job_type), :tenant_id)"),
        {"job_type": REPOSITORY_ALERTS, "tenant_id": tenant_id},
    )


def try_acquire_sweep_slot(db: Session, job_type: str, tenant_id: int) -> bool:
    """True if this session now holds the (job_type, tenant_id) advisory lock for the
    current transaction. False means another connection holds it right now -- skip this
    tenant this tick."""
    return bool(
        db.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:job_type), :tenant_id)"),
            {"job_type": job_type, "tenant_id": tenant_id},
        ).scalar()
    )


# Result prefix the worker writes when it refuses a job whose installation token has expired (worker.py,
# TOKEN_EXPIRED_MESSAGE). That failure says nothing about the tenant, only that the job waited too long, so
# the sweep may enqueue a fresh job (with a fresh token) right away instead of waiting out the stale window.
TOKEN_EXPIRED_PREFIX = "installation token expired"
# Result written by installation_repo when the tenant's last installation is removed and its queued jobs are
# failed. Like an expired token it says nothing about the tenant's health, so it must not hold off the
# backfill/reconcile the tenant needs once it reconnects.
# Result written when an org admin cancels a queued job (job_repo.cancel_queued). A decision, not a sign the tenant
# is unhealthy, so it does not hold the sweep off either.
CANCELLED_PREFIX = "cancelled by"
INSTALLATION_REMOVED_MESSAGE = "installation removed: the tenant's GitHub App installation was uninstalled before this job ran"


def has_blocking_job(
    db: Session, job_type: str, tenant_id: int, cutoff: datetime, *, created_since: datetime | None = None
) -> bool:
    """True if the sweep should not enqueue `job_type` for this tenant right now: a job is already
    queued/processing (the cursor only advances once one succeeds, so a slow job would otherwise be
    re-enqueued every tick), or one failed since `cutoff` other than for an expired token (a job that fails
    permanently never advances the cursor either, so without this the tenant would get a fresh job and token mint every tick;
    it is retried once the failure ages past the stale window). Jobs enqueued before `created_since` are ignored.
    jobs rows are matched on the indexed ``tenant_id`` column, which ``job_repo.enqueue`` sets."""
    row = db.execute(
        text(
            "SELECT 1 FROM jobs WHERE job_type = :job_type "
            "AND (status IN ('queued', 'processing') OR (status = 'failed' AND updated_at >= :cutoff "
            "AND COALESCE(result, '') NOT LIKE :expired || '%' AND COALESCE(result, '') NOT LIKE :cancelled || '%' "
            "AND COALESCE(result, '') <> :removed)) "
            "AND created_at >= COALESCE(CAST(:created_since AS timestamptz), '-infinity') "
            "AND tenant_id = :tenant_id LIMIT 1"
        ),
        {
            "job_type": job_type,
            "tenant_id": tenant_id,
            "cutoff": cutoff,
            "created_since": created_since,
            "expired": TOKEN_EXPIRED_PREFIX,
            "cancelled": CANCELLED_PREFIX,
            "removed": INSTALLATION_REMOVED_MESSAGE,
        },
    ).fetchone()
    return row is not None
