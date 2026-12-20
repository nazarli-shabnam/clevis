import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth, require_workspace_admin
from src.core.db import get_db
from src.core.path_params import RowId
from src.repositories import job_repo
from src.schemas.job import JobOut
from src.services.api_job_runner import API_JOB_TYPES

router = APIRouter()

# Job types a non-admin caller is allowed to poll by id, and which record the enqueuing
# user in their payload (`actor_user_id`, plus the email as `actor`) so we can scope the read to its owner.
_SELF_READABLE_JOB_TYPES = {"github.clear_actions_cache"} | API_JOB_TYPES


@router.get("", response_model=list[JobOut])
def jobs(db: Session = Depends(get_db), _user: UserOut = Depends(require_workspace_admin)):
    return job_repo.list_jobs(db)


@router.get("/{job_id}", response_model=JobOut)
def job(job_id: RowId, db: Session = Depends(get_db), user: UserOut = Depends(require_auth)):
    # The cache-clear panel polls this to show a queued job's real terminal status. The
    # `jobs` table has no owner/tenant column, so to avoid cross-tenant id enumeration this
    # is scoped to the job's own `actor` and to job types that record one.
    row = job_repo.get_job(db, job_id)
    if row is None or row.job_type not in _SELF_READABLE_JOB_TYPES:
        raise HTTPException(status_code=404, detail="Unknown job")
    try:
        payload = json.loads(row.payload or "{}")
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    actor_user_id = payload.get("actor_user_id")
    # An email is released when its owner changes it or deletes the account, so rows that carry the
    # user id match on that alone; only rows written before the id was recorded fall back to the email.
    owned = actor_user_id == user.id if isinstance(actor_user_id, int) else payload.get("actor") == user.email
    if not owned:
        raise HTTPException(status_code=404, detail="Unknown job")
    return row
