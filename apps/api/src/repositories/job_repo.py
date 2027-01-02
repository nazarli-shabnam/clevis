import json
from datetime import datetime

from sqlalchemy import and_, cast, func, or_, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session, defer

from src.core._sanitize import sanitize_error
from src.core.db import Job
from src.services import job_refresh


def enqueue(
    db: Session,
    job_type: str,
    payload: dict,
    tenant_id: int | None = None,
    *,
    commit: bool = True,
    status: str = "queued",
) -> int:
    """`tenant_id` links the job to the tenant it was enqueued for (an org's admins list their own
    jobs by it); None leaves it unattributed.

    commit=False flushes into the caller's transaction instead, so the job only becomes visible to
    the worker (which polls for queued rows) when the caller commits -- e.g. together with the audit
    row that records why it exists."""
    # Not now(), the start of a transaction that may be older than an installation it enqueues for (backfill_service).
    job = Job(
        job_type=job_type,
        payload=json.dumps(payload),
        status=status,
        tenant_id=tenant_id,
        created_at=func.clock_timestamp(),
        # An API job can lose its process before a pool thread ever starts it.
        heartbeat_at=func.clock_timestamp() if status == "running" else None,
    )
    db.add(job)
    db.flush()
    field = job_refresh.ACCOUNT_FIELD.get(job_type)
    if tenant_id is not None and field and isinstance(payload.get(field), str) and payload[field]:
        # Lets the worker fetch a fresh installation token for exactly this job, tenant and account; see job_refresh.
        expires_at = job_refresh.new_expiry()
        signed = {
            **payload,
            job_refresh.EXP_FIELD: expires_at,
            job_refresh.SIG_FIELD: job_refresh.sign(job.id, tenant_id, payload[field], expires_at),
        }
        job.payload = json.dumps(signed)
        db.flush()
    if commit:
        db.commit()
        db.refresh(job)
    return job.id


def list_jobs(db: Session, limit: int = 50) -> list[dict]:
    rows = db.query(Job).order_by(Job.id.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "job_type": r.job_type,
            "status": r.status,
            "retry_count": r.retry_count,
            "result": r.result,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]


def list_for_tenant(db: Session, tenant_id: int, *, limit: int = 50, before_id: int | None = None) -> list[Job]:
    """A tenant's newest jobs first. The payload column (an encrypted GitHub token) is deferred so
    it is never read for a listing; callers expose only the JobOut fields."""
    q = db.query(Job).options(defer(Job.payload)).filter(Job.tenant_id == tenant_id)
    if before_id is not None:
        q = q.filter(Job.id < before_id)
    return q.order_by(Job.id.desc()).limit(limit).all()


def list_started_by(
    db: Session, tenant_id: int, actor_user_id: int, actor: str, job_types: frozenset[str] | set[str], *, since: datetime, limit: int = 20
) -> list[tuple[Job, str | None]]:
    """The newest jobs `actor_user_id` (rows written before the id was recorded
    match on `actor`, the email in the payload, instead) started for `tenant_id` since `since`, with the
    repo each ran against ("owner/repo", None when the payload names none). Only the two payload fields it
    needs are read, so the encrypted token never leaves the database."""
    payload = cast(Job.payload, JSONB)
    owner, repo = payload["owner"].astext, payload["repo"].astext
    rows = (
        db.query(Job, owner, repo)
        .options(defer(Job.payload))
        .filter(
            Job.tenant_id == tenant_id,
            Job.job_type.in_(job_types),
            or_(
                payload["actor_user_id"].astext == str(actor_user_id),
                and_(payload["actor_user_id"].astext.is_(None), payload["actor"].astext == actor),
            ),
            Job.created_at >= since,
        )
        .order_by(Job.id.desc())
        .limit(limit)
        .all()
    )
    return [(job, f"{o}/{r}" if o and r else None) for job, o, r in rows]


def get_job(db: Session, job_id: int) -> Job | None:
    return db.query(Job).filter(Job.id == job_id).one_or_none()


def list_recent_by_type(
    db: Session, job_type: str, *, owner: str, actor_user_id: int | None = None, actor_email: str | None = None, tenant_id: int | None = None, limit: int = 20
) -> list[dict]:
    """Newest jobs of a type for one GitHub owner (login, matched case-insensitively against the
    payload's `owner`), optionally only those enqueued by `actor_user_id` (rows written before the id was recorded
    match on `actor_email` instead) and/or belonging to `tenant_id`.
    jobs has no RLS, so an unscoped read would mix other orgs' and users' jobs."""
    payload = cast(Job.payload, JSONB)
    query = db.query(Job).filter(Job.job_type == job_type, func.lower(payload["owner"].astext) == owner.lower())
    if actor_user_id is not None:
        by_id = payload["actor_user_id"].astext == str(actor_user_id)
        query = query.filter(
            or_(by_id, and_(payload["actor_user_id"].astext.is_(None), payload["actor"].astext == actor_email))
        )
    if tenant_id is not None:
        query = query.filter(Job.tenant_id == tenant_id)
    rows = (
        query
        .order_by(Job.id.desc())
        .limit(limit)
        .all()
    )
    return [{"id": r.id, "status": r.status} for r in rows]


def mark_done(db: Session, job_id: int, result: str) -> None:
    db.query(Job).filter(Job.id == job_id).update(
        {"status": "done", "result": result, "updated_at": func.now()}
    )
    db.commit()


def mark_failed(db: Session, job_id: int, error: str) -> None:
    db.query(Job).filter(Job.id == job_id).update(
        {"status": "failed", "result": sanitize_error(error), "updated_at": func.now()}
    )
    db.commit()


def get_for_tenant(db: Session, job_id: int, tenant_id: int) -> Job | None:
    """A job only if it belongs to the tenant: jobs has no RLS, so every by-id read for an org scopes it here."""
    return db.query(Job).filter(Job.id == job_id, Job.tenant_id == tenant_id).one_or_none()


def cancel_queued(db: Session, job_id: int, tenant_id: int, reason: str) -> bool:
    """Fail a job no worker has claimed yet (False if it was claimed or finished meanwhile: the update is fenced on
    ``status = 'queued'``, so it can never overwrite a running job's outcome). The token goes with it, as when a
    worker finishes a job."""
    result = db.execute(
        text(
            "UPDATE jobs SET status = 'failed', result = :reason, payload = jobs_scrub_token(payload), updated_at = NOW() "
            "WHERE id = :id AND tenant_id = :tenant_id AND status = 'queued'"
        ),
        {"reason": reason, "id": job_id, "tenant_id": tenant_id},
    )
    return result.rowcount == 1


def has_active(db: Session, job_type: str, tenant_id: int) -> bool:
    return (
        db.query(Job.id)
        .filter(Job.job_type == job_type, Job.tenant_id == tenant_id, Job.status.in_(("queued", "processing")))
        .first()
        is not None
    )
