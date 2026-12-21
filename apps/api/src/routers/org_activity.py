"""An org's own audit trail and background jobs, for the org's admins.

``/audit`` and ``/jobs`` are workspace-admin only, which leaves an org admin who isn't the
instance's workspace admin unable to see who did what in their org or whether their jobs ran. These
read the same data, scoped to the org's tenant, behind ``require_org_role("admin")``.

* Audit: only rows written under the org's tenant (instance-wide ``config.update`` rows are
  attributed to the acting admin's personal tenant, and rows from before attribution have no
  tenant, so neither appears here).
* Audit export: the same rows and filters as a CSV, all matching rows up to a cap rather than the pages a
  browser has loaded; the export is itself recorded in the audit log.
* Jobs: only jobs enqueued for the org's tenant. The response carries the ``JobOut`` fields and
  never the payload, which holds an encrypted GitHub token.
"""

import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.path_params import RowId
from src.core.rate_limit import check_account_rate_limit
from src.core.rbac import OrgContext, require_org_role
from src.repositories import audit_repo, job_repo
from src.schemas.audit import AuditLogOut
from src.services import job_retry
from src.schemas.job import JobOut, MyJobOut
from src.routers.jobs import SELF_READABLE_JOB_TYPES
from src.services.api_job_runner import API_JOB_TYPES
from src.services.evidence_bundle import to_csv
from src.services.sweep_lock import CANCELLED_PREFIX

router = APIRouter()

MAX_LIMIT = 500
# One export holds every matching row in memory, so it is capped; past the cap the response says so
# (``X-Audit-Truncated``) instead of being silently partial. Same order of magnitude as the evidence bundle's cap.
AUDIT_EXPORT_LIMIT = 50_000
_EXPORTS_PER_WINDOW = 5


def _utc(value: datetime | None) -> datetime | None:
    """A timestamp without an offset is read as UTC, not in the DB session's timezone."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _checked_range(since: datetime | None, until: datetime | None) -> tuple[datetime | None, datetime | None]:
    since, until = _utc(since), _utc(until)
    if since is not None and until is not None and since >= until:
        raise HTTPException(status_code=422, detail="'since' must be earlier than 'until'")
    return since, until


@router.get("/orgs/{org_login}/audit", response_model=list[AuditLogOut])
def org_audit_log(
    org_login: str,
    action_prefix: str | None = Query(default=None, max_length=100, description="Actions starting with this, e.g. 'token.'"),
    actor: str | None = Query(default=None, max_length=320, description="Exact actor (case-insensitive)"),
    target: str | None = Query(default=None, max_length=200, description="Target containing this text"),
    since: datetime | None = Query(default=None, description="Created at or after this time"),
    until: datetime | None = Query(default=None, description="Created before this time"),
    before_id: int | None = Query(default=None, ge=1, le=2_147_483_647, description="Cursor: only rows older than this id"),
    limit: int = Query(default=100, ge=1, le=MAX_LIMIT),
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    since, until = _checked_range(since, until)
    return audit_repo.list_for_tenant(
        db,
        ctx.org.tenant_id,
        action_prefix=action_prefix,
        actor=actor,
        target=target,
        since=since,
        until=until,
        before_id=before_id,
        limit=limit,
    )


@router.get("/orgs/{org_login}/audit/export")
def export_org_audit_log(
    org_login: str,
    action_prefix: str | None = Query(default=None, max_length=100),
    actor: str | None = Query(default=None, max_length=320),
    target: str | None = Query(default=None, max_length=200),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Every audit row matching the filters (newest first, up to ``AUDIT_EXPORT_LIMIT``) as CSV, with each
    row's payload. Takes the same filters as the list above."""
    since, until = _checked_range(since, until)
    # A large export reads and renders many rows; bound how often one org can ask (as the evidence bundle does).
    check_account_rate_limit(f"audit-export:{ctx.org.tenant_id}", max_requests=_EXPORTS_PER_WINDOW)
    # One extra row tells a full export from a capped one.
    rows = audit_repo.list_for_tenant(
        db,
        ctx.org.tenant_id,
        action_prefix=action_prefix,
        actor=actor,
        target=target,
        since=since,
        until=until,
        limit=AUDIT_EXPORT_LIMIT + 1,
    )
    truncated = len(rows) > AUDIT_EXPORT_LIMIT
    rows = rows[:AUDIT_EXPORT_LIMIT]
    body = to_csv(
        ["id", "created_at", "actor", "action", "target", "payload"],
        [[r.id, r.created_at.isoformat() if r.created_at else "", r.actor, r.action, r.target, r.payload] for r in rows],
    )
    # Written after the read, so the export does not list itself.
    audit_repo.write(
        db,
        actor=user.email,
        action="audit.export",
        target=ctx.org.github_login,
        payload={
            "filters": {
                k: v.isoformat() if isinstance(v, datetime) else v
                for k, v in {"action_prefix": action_prefix, "actor": actor, "target": target, "since": since, "until": until}.items()
                if v
            },
            "rows": len(rows),
            "truncated": truncated,
        },
        tenant_id=ctx.org.tenant_id,
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_org = re.sub(r"[^A-Za-z0-9_.-]", "_", ctx.org.github_login)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="clevis-audit-{safe_org}-{stamp}.csv"',
            # The audit trail: never keep it in a shared or browser cache.
            "Cache-Control": "no-store",
            "X-Audit-Truncated": "true" if truncated else "false",
        },
    )


# "My recent jobs": the last few days' worth, capped.
MY_JOBS_DAYS = 7
MY_JOBS_LIMIT = 20


@router.get("/orgs/{org_login}/jobs/mine", response_model=list[MyJobOut])
def my_org_jobs(
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """The jobs the caller started in this org (scans, bulk fixes, cache clears) over the last 7 days, newest
    first, so a plain member can see how one ended after reloading or leaving the page that started it. Scoped
    to the org's tenant and to the caller's own email, so nobody sees another member's jobs (the org-wide list
    above stays admin-only)."""
    # Plain value: the repo call below must not reload the ORM org after a commit.
    org_login = ctx.org.github_login
    since = datetime.now(timezone.utc) - timedelta(days=MY_JOBS_DAYS)
    rows = job_repo.list_started_by(db, ctx.org.tenant_id, user.id, user.email, SELF_READABLE_JOB_TYPES, since=since, limit=MY_JOBS_LIMIT)
    return [
        MyJobOut(
            id=job.id,
            job_type=job.job_type,
            status=job.status,
            target=target or (org_login if job.job_type in API_JOB_TYPES else None),
            error=job.result if job.status == "failed" else None,
            created_at=job.created_at,
            updated_at=job.updated_at,
        )
        for job, target in rows
    ]


@router.get("/orgs/{org_login}/jobs", response_model=list[JobOut])
def org_jobs(
    org_login: str,
    before_id: int | None = Query(default=None, ge=1, le=2_147_483_647, description="Cursor: only jobs older than this id"),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    return job_repo.list_for_tenant(db, ctx.org.tenant_id, limit=limit, before_id=before_id)


def _job_or_404(db: Session, job_id: int, ctx: OrgContext):
    job = job_repo.get_for_tenant(db, job_id, ctx.org.tenant_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    return job


@router.post("/orgs/{org_login}/jobs/{job_id}/cancel", response_model=JobOut)
def cancel_job(
    org_login: str,
    job_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Cancel a job no worker has claimed yet. Fenced in SQL on ``status = 'queued'``, so a job that started (or
    finished) a moment earlier is left alone and answered 409."""
    job = _job_or_404(db, job_id, ctx)
    if not job_repo.cancel_queued(db, job.id, ctx.org.tenant_id, f"{CANCELLED_PREFIX} {user.email}"):
        db.rollback()
        raise HTTPException(status_code=409, detail="Only a queued job can be cancelled; this one has already started or finished")
    audit_repo.write(
        db, actor=user.email, action="job.cancelled", target=ctx.org.github_login,
        payload={"job_id": job.id, "job_type": job.job_type}, tenant_id=ctx.org.tenant_id, commit=False,
    )
    db.commit()
    db.refresh(job)
    return job


@router.post("/orgs/{org_login}/jobs/{job_id}/retry", response_model=JobOut, status_code=status.HTTP_201_CREATED)
def retry_job(
    org_login: str,
    job_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Run a failed backfill or membership-reconcile job again now, with a fresh installation token, instead of
    waiting for its sweep's pause to end. The failed row stays as the record; the answer is the new job."""
    job = _job_or_404(db, job_id, ctx)
    try:
        new_id = job_retry.retry(db, job, ctx.org)
    except job_retry.RetryRefused as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    audit_repo.write(
        db, actor=user.email, action="job.retried", target=ctx.org.github_login,
        payload={"job_id": job.id, "new_job_id": new_id, "job_type": job.job_type},
        tenant_id=ctx.org.tenant_id, commit=False,
    )
    db.commit()
    return job_repo.get_job(db, new_id)


class PausedSyncOut(BaseModel):
    job_id: int
    job_type: str
    failed_at: datetime
    error: str | None
    # When the sweep tries again by itself.
    next_automatic_retry_at: datetime
    can_retry: bool


@router.get("/orgs/{org_login}/sync-status", response_model=list[PausedSyncOut])
def sync_status(
    org_login: str,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    """Background syncs (activity backfill, alert backfill, membership reconcile) whose last job failed and whose
    sweep is therefore waiting before it tries again, with when that is. Empty when nothing is paused."""
    return [PausedSyncOut(**vars(p)) for p in job_retry.paused_syncs(db, ctx.org.tenant_id)]

