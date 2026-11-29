"""Run a long request's work off the request thread, tracked in the `jobs` table.

Scans and the bulk GitHub automations loop over many repos and used to run inside the HTTP request, so a
slow GitHub tied up a client connection and a pooled DB connection for minutes. With `?async=1` the router
validates and authorizes as before, writes its audit row, then calls `submit()`: the work runs on a small
bounded pool in this process with its own DB session, and the client polls `GET /jobs/{id}`.

API-run jobs are inserted as ``running``, never ``queued``: the worker claims every ``queued`` row and would
fail one with no handler. A running job touches ``heartbeat_at`` every HEARTBEAT_INTERVAL; if the API
restarts mid-job the row stays ``running`` with a stale heartbeat, and `reap_orphans` (retention sweep) marks
it failed. A reaped job never runs or records an outcome afterwards, so "run it again" can't apply it twice.
"""

import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from src.core._sanitize import sanitize_error
from src.core.db import Job, SessionLocal, set_session_tenant, set_session_user
from src.repositories import job_repo

log = logging.getLogger(__name__)

JOB_TYPE_ANALYTICS = "api.analytics_overview"
JOB_TYPE_REMEDIATE = "api.remediate_bulk"
JOB_TYPE_BRANCH_PROTECTION = "api.branch_protection_bulk"
JOB_TYPE_DEPENDABOT_TRIAGE = "api.dependabot_triage"
API_JOB_TYPES = frozenset(
    {JOB_TYPE_ANALYTICS, JOB_TYPE_REMEDIATE, JOB_TYPE_BRANCH_PROTECTION, JOB_TYPE_DEPENDABOT_TRIAGE}
)

# A running job whose last sign of life (heartbeat, else its last update) is older than this is dead.
ORPHAN_AFTER = timedelta(hours=2)
# How often a running job records that it is alive; far below ORPHAN_AFTER.
HEARTBEAT_INTERVAL = timedelta(seconds=60)

# Bounds how many long GitHub loops run at once; excess jobs wait in the pool's queue, still `running`.
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="api-job")


@contextmanager
def _open_session():
    with SessionLocal() as db:
        yield db


def accepted(job_id: int) -> JSONResponse:
    return JSONResponse(status_code=202, content={"job_id": job_id})


def submit(
    db: Session,
    job_type: str,
    *,
    tenant_id: int | None,
    user_id: int,
    actor: str,
    work: Callable[[Session], Any],
) -> int:
    """Record the job (committing the caller's pending audit rows with it) and start `work(session)`.

    `work` gets a fresh session with the tenant/user context set; its return value (a pydantic model or
    JSON-able object) becomes the job result. Raising HTTPException fails the job with its detail."""
    # The payload keeps only the actor: GET /jobs/{id} scopes a non-admin read to it, and no token.
    job_id = job_repo.enqueue(db, job_type, {"actor": actor}, tenant_id, status="running")
    _executor.submit(_run, job_id, tenant_id, user_id, work)
    return job_id


def _still_running(db: Session, job_id: int) -> bool:
    return db.query(Job.id).filter(Job.id == job_id, Job.status == "running").first() is not None


def _finish(db: Session, job_id: int, status: str, result: str) -> None:
    """Record the outcome only while the row is still ``running``: a job the reaper already failed (and told
    the user to run again) must not flip to done afterwards."""
    db.query(Job).filter(Job.id == job_id, Job.status == "running").update(
        {"status": status, "result": result, "updated_at": func.now()}, synchronize_session=False
    )
    db.commit()


def _beat(db: Session, job_id: int) -> None:
    db.query(Job).filter(Job.id == job_id, Job.status == "running").update(
        {"heartbeat_at": func.now()}, synchronize_session=False
    )
    db.commit()


def _heartbeat_loop(job_id: int, stop: threading.Event) -> None:
    """Own session (never the job's: a Session is not thread-safe); a failed beat is retried next interval."""
    while not stop.wait(HEARTBEAT_INTERVAL.total_seconds()):
        try:
            with SessionLocal() as db:
                _beat(db, job_id)
        except Exception:
            log.warning("api job %s heartbeat failed", job_id, exc_info=True)


def _run(job_id: int, tenant_id: int | None, user_id: int, work: Callable[[Session], Any]) -> None:
    stop = threading.Event()
    try:
        with _open_session() as db:
            try:
                # Waited in the pool long enough to be reaped: the user was told to run it again, so don't.
                if not _still_running(db, job_id):
                    log.warning("api job %s was reaped before it started; not running it", job_id)
                    return
                threading.Thread(target=_heartbeat_loop, args=(job_id, stop), daemon=True).start()
                if tenant_id is not None:
                    set_session_tenant(db, tenant_id)
                set_session_user(db, user_id)
                result = work(db)
                payload = result.model_dump_json() if isinstance(result, BaseModel) else json.dumps(result, default=str)
                _finish(db, job_id, "done", payload)
            except HTTPException as exc:
                db.rollback()
                _finish(db, job_id, "failed", sanitize_error(str(exc.detail)))
            except Exception:
                log.exception("api job %s failed", job_id)
                db.rollback()
                _finish(db, job_id, "failed", "Internal error")
            finally:
                stop.set()
                # Plain SET survives commit on the pooled connection; clear it like get_db does.
                db.rollback()
                db.execute(text("RESET app.tenant_id"))
                db.execute(text("RESET app.user_id"))
                db.commit()
    except Exception:
        log.exception("api job %s could not record its outcome", job_id)


def reap_orphans(db: Session) -> int:
    """Fail `running` API jobs with no sign of life for ORPHAN_AFTER (the API restarted under them). A live
    job's heartbeat keeps it out, however long it runs."""
    cutoff = datetime.now(timezone.utc) - ORPHAN_AFTER
    reaped = (
        db.query(Job)
        .filter(
            Job.status == "running",
            Job.job_type.in_(API_JOB_TYPES),
            func.coalesce(Job.heartbeat_at, Job.updated_at) < cutoff,
        )
        .update(
            {"status": "failed", "result": "Interrupted by an API restart; run it again."},
            synchronize_session=False,
        )
    )
    db.commit()
    return reaped
