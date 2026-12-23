"""Re-run a failed background job now, and say why a sweep is not re-running one yet (#1406).

A failed backfill or reconcile job pauses its tenant's sweep until the failure ages out (``has_blocking_job``: 6 h
for gap-heal, 24 h for membership reconcile and for the alert backfill by default). That pause is invisible, and
waiting out a transient failure is slow, so an org admin can ask for the run now. The new job is built from the org's
own connection with a fresh installation token (the finished row's token was scrubbed), through the same code the
sweeps use.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from src.core.db import Job, Org
from src.repositories import job_repo
from src.schemas.job import RETRYABLE_JOB_TYPES
from src.services import backfill_service, gap_heal_sweep, membership_reconcile_service, membership_reconcile_sweep
from src.services.job_token import job_token_fields
from src.services.sweep_lock import (
    CANCELLED_PREFIX,
    INSTALLATION_REMOVED_MESSAGE,
    TOKEN_EXPIRED_PREFIX,
    try_acquire_sweep_slot,
)
from src.services.token_resolution import resolve_org_token

_EVENTS = "github.backfill_repo_events"
_ALERTS = backfill_service.ALERTS_JOB_TYPE
_RECONCILE = "github.reconcile_org_membership"


class RetryRefused(Exception):
    """Why a retry was not started; the message is shown to the admin."""


def pause_window(job_type: str) -> timedelta:
    """How long after a failure the sweep leaves the tenant alone (the stale window its loop uses)."""
    if job_type == _EVENTS:
        return timedelta(hours=gap_heal_sweep._read_stale_hours())
    if job_type == _RECONCILE:
        return timedelta(hours=membership_reconcile_sweep._read_stale_hours())
    return backfill_service._ALERTS_RETRY_AFTER


@dataclass
class PausedSync:
    job_id: int
    job_type: str
    failed_at: datetime
    error: str | None
    next_automatic_retry_at: datetime
    can_retry: bool


def _says_nothing(result: str) -> bool:
    return result.startswith((TOKEN_EXPIRED_PREFIX, CANCELLED_PREFIX)) or result == INSTALLATION_REMOVED_MESSAGE


def paused_syncs(db: Session, tenant_id: int, now: datetime | None = None) -> list[PausedSync]:
    """Per job type: the newest job failed in a way that holds the sweep off, and until when. A newer queued, running
    or finished job clears it. A failure that says nothing about the tenant (see ``has_blocking_job``) neither pauses
    nor hides an older failure that still does."""
    now = now or datetime.now(timezone.utc)
    out = []
    for job_type in sorted(RETRYABLE_JOB_TYPES):
        rows = (
            db.query(Job.id, Job.status, Job.result, Job.updated_at)
            .filter(Job.job_type == job_type, Job.tenant_id == tenant_id)
            .order_by(Job.id.desc())
            .limit(20)  # ponytail: only a long run of cancelled/expired jobs could push the blocker past this
        )
        row = next((r for r in rows if not (r.status == "failed" and _says_nothing(r.result or ""))), None)
        if row is None or row.status != "failed":
            continue
        until = row.updated_at + pause_window(job_type)
        if until <= now:
            continue
        out.append(PausedSync(row.id, job_type, row.updated_at, row.result, until, can_retry=True))
    return out


def retry(db: Session, job: Job, org: Org) -> int:
    """Enqueue a fresh copy of a failed backfill/reconcile job for ``org`` and return its id. Raises ``RetryRefused``.
    Does not commit: the caller writes its audit row and commits, so the job and its trail land together."""
    if job.status != "failed":
        raise RetryRefused("Only a failed job can be retried")
    if job.job_type not in RETRYABLE_JOB_TYPES:
        raise RetryRefused("This kind of job can't be retried from here; run the action that started it again")
    # Serialised with the sweeps (same advisory key), so a retry and a sweep tick cannot both enqueue.
    # The alert backfill is enqueued by the gap-heal sweep, under the repo-events key.
    lock_type = _EVENTS if job.job_type == _ALERTS else job.job_type
    if not try_acquire_sweep_slot(db, lock_type, org.tenant_id):
        raise RetryRefused("This job is being started right now; try again in a moment")
    if job_repo.has_active(db, job.job_type, org.tenant_id):
        raise RetryRefused("A job of this kind is already queued or running")
    try:
        old = json.loads(job.payload or "{}")
    except ValueError:
        old = {}
    account_type = old.get("account_type") if isinstance(old.get("account_type"), str) else "Organization"
    try:
        token = resolve_org_token(
            db, org_id=org.id, account_login=org.github_login, client_token=None, for_job=True, read_only=True
        )
    except Exception as exc:  # NoGitHubTokenAvailable: no installation to mint from
        db.rollback()
        raise RetryRefused(f"No GitHub token is available for {org.github_login}: {exc}") from exc
    if job.job_type == _RECONCILE:
        new_id = membership_reconcile_service.enqueue(
            db, tenant_id=org.tenant_id, org_login=org.github_login, token=token, commit=False
        )
    else:
        new_id = job_repo.enqueue(
            db,
            job.job_type,
            {
                "tenant_id": org.tenant_id,
                "account_login": org.github_login,
                "account_type": account_type,
                **job_token_fields(token),
            },
            tenant_id=org.tenant_id,
            commit=False,
        )
    return new_id
