"""Run a long request's work off the request thread, tracked in the `jobs` table.

Scans and the bulk GitHub automations loop over many repos and used to run inside the HTTP request, so a
slow GitHub tied up a client connection and a pooled DB connection for minutes. With `?async=1` the router
validates and authorizes as before, writes its audit row, then calls `submit()`: the work runs on a small
bounded pool in this process with its own DB session, and the client polls `GET /jobs/{id}`.

API-run jobs are inserted as ``running``, never ``queued``: the worker claims every ``queued`` row and would
fail one with no handler. Jobs touch ``heartbeat_at`` every HEARTBEAT_INTERVAL, even while waiting for a
pool thread. If the API restarts, the row stays ``running`` with a stale heartbeat, and `reap_orphans` marks
it failed. A reaped job that has not started never runs, and a late outcome never overwrites the reaped
`failed` row; but the runner cannot cancel a handler already running, so work in flight when a job is reaped can
still apply its changes, and "run it again" may then apply them twice.

Admission is checked in `submit()`, before the job row is written: scans and the bulk automations run on
separate pools, and each pool caps both its total backlog and how much of it one tenant (or one user, for
personal jobs) may hold, answering 429 straight away instead of queueing without limit. Like the other
in-memory limiters this is per process.
"""

import asyncio
import contextvars
import json
import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import Session

from src.core._sanitize import sanitize_error
from src.core.db import Job, SessionLocal, set_session_tenant, set_session_user
from src.repositories import job_repo
from src.services.scan_service import ScanAllErrored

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
# At API startup the cutoff is far shorter: a job a restarted API left `running` stops beating at once, and a
# live job on another replica beats every HEARTBEAT_INTERVAL, so a few minutes of silence already means dead.
STARTUP_ORPHAN_AFTER = timedelta(minutes=5)
# How often a running job records that it is alive; far below ORPHAN_AFTER.
HEARTBEAT_INTERVAL = timedelta(seconds=60)

# Scans and the bulk GitHub automations run on separate pools, so a burst of one kind cannot hold every
# thread (and the DB connection each running job uses) while the other kind waits behind it.
_SCAN_WORKERS = 4
_BULK_WORKERS = 2
# Running plus waiting jobs one pool accepts, and how many of those one tenant/user may hold. Past either
# cap submit() answers 429 instead of leaving the job `running` in an unbounded queue until reap_orphans
# fails it.
MAX_PENDING_PER_POOL = 32
MAX_PENDING_PER_KEY = 3


class _Pool:
    def __init__(self, name: str, workers: int):
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"api-job-{name}")
        self._lock = threading.Lock()
        self._waiting: set[int] = set()
        self._total = 0
        self._per_key: defaultdict[str, int] = defaultdict(int)

    def reserve(self, key: str) -> None:
        with self._lock:
            if self._total >= MAX_PENDING_PER_POOL:
                raise HTTPException(status_code=429, detail="The server is busy with other jobs. Try again shortly.")
            if self._per_key[key] >= MAX_PENDING_PER_KEY:
                raise HTTPException(
                    status_code=429,
                    detail="Too many jobs of this kind are already running for this account. "
                    "Wait for one to finish and try again.",
                )
            self._total += 1
            self._per_key[key] += 1

    def submit(self, job_id: int, run: Callable[[], None]) -> None:
        def start() -> None:
            with self._lock:
                self._waiting.remove(job_id)
            run()  # The running job takes over its own heartbeat.

        with self._lock:
            self._waiting.add(job_id)
        try:
            self.executor.submit(start)
        except BaseException:
            with self._lock:
                self._waiting.discard(job_id)
            raise

    def waiting_ids(self) -> set[int]:
        with self._lock:
            return self._waiting.copy()

    def release(self, key: str) -> None:
        with self._lock:
            self._total -= 1
            self._per_key[key] -= 1
            if self._per_key[key] <= 0:
                del self._per_key[key]


_scan_pool = _Pool("scan", _SCAN_WORKERS)
_bulk_pool = _Pool("bulk", _BULK_WORKERS)


def _pool_for(job_type: str) -> _Pool:
    return _scan_pool if job_type == JOB_TYPE_ANALYTICS else _bulk_pool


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
    on_finish: Callable[[], None] | None = None,
) -> int:
    """Record the job (committing the caller's pending audit rows with it) and start `work(session)`.

    `work` gets a fresh session with the tenant/user context set; its return value (a pydantic model or
    JSON-able object) becomes the job result. Raising HTTPException fails the job with its detail.

    Raises 429 without writing anything when the job's pool, or the tenant's (user's) share of it, is
    full. `on_finish` (e.g. a scan slot's release) runs exactly once: when the job ends, or right away if
    it is never started."""
    pool = _pool_for(job_type)
    key = f"tenant:{tenant_id}" if tenant_id is not None else f"user:{user_id}"
    try:
        pool.reserve(key)
    except BaseException:
        if on_finish is not None:
            on_finish()
        raise

    def finish() -> None:
        pool.release(key)
        if on_finish is not None:
            on_finish()

    try:
        # The payload keeps only the actor (id for the access check, email for display): GET /jobs/{id}
        # scopes a non-admin read to it, and no token.
        job_id = job_repo.enqueue(db, job_type, {"actor": actor, "actor_user_id": user_id}, tenant_id, status="running")
        pool.submit(job_id, lambda: _run(job_id, tenant_id, user_id, work, finish))
    except BaseException:
        finish()
        raise
    return job_id


# The job whose work() runs on this thread, so a bulk loop can report progress without being handed the job.
_current_job_id: contextvars.ContextVar[int | None] = contextvars.ContextVar("api_job_id", default=None)


def report_progress(done: int, total: int, unit: str | None = None, label: str | None = None) -> None:
    """Record "done of total" repos on the running job (``result`` holds ``{"progress": {...}}`` until the job
    ends), and count it as a sign of life. ``unit`` (default repos, so omitted) and ``label`` (what was just
    finished) are kept only when given. A no-op outside an API job (the synchronous call of the same route)
    and never raises: losing a progress update must not fail the work."""
    job_id = _current_job_id.get()
    if job_id is None:
        return
    progress: dict[str, Any] = {"done": done, "total": total}
    if unit:
        progress["unit"] = unit
    if label:
        progress["label"] = label[:80]
    try:
        with _open_session() as db:
            db.query(Job).filter(Job.id == job_id, Job.status == "running").update(
                {"result": json.dumps({"progress": progress}), "heartbeat_at": func.now()},
                synchronize_session=False,
            )
            db.commit()
    except Exception:
        log.warning("api job %s progress update failed", job_id, exc_info=True)


def report_check_progress(done: int, total: int, label: str) -> None:
    """``checks.runner.run_all_checks``'s ``on_progress``: a scan reports how many of its checks are done."""
    report_progress(done, total, unit="checks", label=label)


def _finish(db: Session, job_id: int, status: str, result: str) -> None:
    """Record the outcome only while the row is still ``running``: a job the reaper already failed (and told
    the user to run again) must not flip to done afterwards."""
    db.query(Job).filter(Job.id == job_id, Job.status == "running").update(
        {"status": status, "result": result, "updated_at": func.now()}, synchronize_session=False
    )
    db.commit()


def _beat(db: Session, job_id: int) -> bool:
    updated = db.query(Job).filter(Job.id == job_id, Job.status == "running").update(
        {"heartbeat_at": func.now()}, synchronize_session=False
    )
    db.commit()
    return updated == 1


def _beat_waiting() -> None:
    # Snapshot only this process's queues. No pool lock is held during database I/O.
    waiting = _scan_pool.waiting_ids() | _bulk_pool.waiting_ids()
    if not waiting:
        return
    with _open_session() as db:
        db.query(Job).filter(Job.id.in_(waiting), Job.status == "running").update(
            {"heartbeat_at": func.clock_timestamp()}, synchronize_session=False
        )
        db.commit()


async def waiting_heartbeat_loop() -> None:
    """One batch per interval, independent of the two potentially saturated executors."""
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL.total_seconds())
        try:
            await asyncio.to_thread(_beat_waiting)
        except Exception:
            log.warning("waiting API job heartbeat failed", exc_info=True)


def _heartbeat_loop(job_id: int, stop: threading.Event) -> None:
    """Own session (never the job's: a Session is not thread-safe); a failed beat is retried next interval."""
    while not stop.wait(HEARTBEAT_INTERVAL.total_seconds()):
        try:
            with SessionLocal() as db:
                _beat(db, job_id)
        except Exception:
            log.warning("api job %s heartbeat failed", job_id, exc_info=True)


def _run(
    job_id: int, tenant_id: int | None, user_id: int, work: Callable[[Session], Any], finish: Callable[[], None]
) -> None:
    stop = threading.Event()
    try:
        with _open_session() as db:
            try:
                # Check and take over the heartbeat in one write so a reaper cannot win between them.
                if not _beat(db, job_id):
                    log.warning("api job %s was reaped before it started; not running it", job_id)
                    return
                threading.Thread(target=_heartbeat_loop, args=(job_id, stop), daemon=True).start()
                if tenant_id is not None:
                    set_session_tenant(db, tenant_id)
                set_session_user(db, user_id)
                _current_job_id.set(job_id)
                result = work(db)
                payload = result.model_dump_json() if isinstance(result, BaseModel) else json.dumps(result, default=str)
                _finish(db, job_id, "done", payload)
            except (HTTPException, ScanAllErrored) as exc:
                db.rollback()
                _finish(db, job_id, "failed", sanitize_error(str(exc.detail)))
            except Exception:
                log.exception("api job %s failed", job_id)
                db.rollback()
                _finish(db, job_id, "failed", "Internal error")
            finally:
                stop.set()
                _current_job_id.set(None)  # the pool thread is reused
                # Belt and braces, like get_db: nothing scoped to this job may reach the pool.
                db.rollback()
                db.execute(text("RESET app.tenant_id"))
                db.execute(text("RESET app.user_id"))
                db.commit()
    except Exception:
        log.exception("api job %s could not record its outcome", job_id)
    finally:
        finish()


def reap_orphans(db: Session, older_than: timedelta = ORPHAN_AFTER) -> int:
    """Fail `running` API jobs with no sign of life for `older_than` (the API restarted under them). A live
    job's heartbeat keeps it out, however long it runs."""
    cutoff = datetime.now(timezone.utc) - older_than
    reaped = (
        db.query(Job)
        .filter(
            Job.status == "running",
            Job.job_type.in_(API_JOB_TYPES),
            # New jobs beat from insertion. A NULL heartbeat can still belong to a live queue
            # on an older replica during a rolling deploy, so keep its original grace period.
            or_(
                Job.heartbeat_at < cutoff,
                and_(Job.heartbeat_at.is_(None), Job.updated_at < datetime.now(timezone.utc) - ORPHAN_AFTER),
            ),
        )
        .update(
            {"status": "failed", "result": "Interrupted by an API restart; run it again."},
            synchronize_session=False,
        )
    )
    db.commit()
    return reaped


async def run_startup_reaps() -> None:
    """Catch both long outages and restarts too quick for the last heartbeat to look stale."""
    await asyncio.to_thread(reap_orphans_at_startup)
    # A job interrupted just before startup still looks live. Give other replicas time to beat again.
    await asyncio.sleep((STARTUP_ORPHAN_AFTER + HEARTBEAT_INTERVAL).total_seconds())
    await asyncio.to_thread(reap_orphans_at_startup)


def reap_orphans_at_startup() -> int:
    """Fail the jobs a previous API process left `running`, right away rather than at the next retention tick
    (up to ORPHAN_AFTER + 6 h later). The retention sweep stays as the backstop. Never raises: it must not
    stop the API from starting."""
    try:
        with _open_session() as db:
            reaped = reap_orphans(db, STARTUP_ORPHAN_AFTER)
        if reaped:
            log.info("failed %d API job(s) orphaned by a restart", reaped)
        return reaped
    except Exception:
        log.warning("startup reap of orphaned API jobs failed", exc_info=True)
        return 0
