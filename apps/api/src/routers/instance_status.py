"""Instance status for the operator (#1346): one workspace-admin-only answer to "is the stack healthy?", between
``/healthz`` (the API is up) and "scans never finish". Instance-wide, read live, nothing stored. A row whose source
is down says so instead of failing the whole page. The same numbers (jobs, webhook backlog, event consumer) are
exposed to Prometheus by ``routers/operator_health.py``; this is the human-readable view of them."""

import logging
import time
from typing import Literal

import httpx
import redis
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_workspace_admin
from src.core.config import settings
from src.core.db import get_db
from src.core.redis_client import get_redis_client
from src.core.version import BUILD_COMMIT, BUILD_VERSION
from src.routers.operator_health import HEARTBEAT_KEY
from src.services import github_app_credentials
from src.services.email import is_configured as smtp_configured

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])

_DOC = "docs/self-hosting.md#observability"
_QUEUE_WARN_S, _QUEUE_ERROR_S = 300, 1800
_HEARTBEAT_WARN_S = 120
_BACKLOG_WARN_S, _BACKLOG_ERROR_S = 300, 3600
_ERROR_TEXT_MAX = 200


class StatusRow(BaseModel):
    id: str
    label: str
    status: Literal["ok", "warn", "error", "info"]
    detail: str
    # Where to read about fixing a non-ok row (a path in this repository).
    doc: str = _DOC


class InstanceStatus(BaseModel):
    checked_at: float
    rows: list[StatusRow]
    # Failed jobs in the last 24 h, newest first (error text is already redacted when stored).
    recent_failures: list[str] = []


def _age(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _graded(value: float, warn: float, error: float) -> Literal["ok", "warn", "error"]:
    return "error" if value >= error else "warn" if value >= warn else "ok"


def _db_rows(db: Session, now: float) -> tuple[list[StatusRow], list[str]]:
    rows = [StatusRow(id="database", label="Database", status="ok", detail="Reachable")]
    queued, oldest = db.execute(
        text("SELECT count(*), extract(epoch FROM min(created_at)) FROM jobs WHERE status = 'queued'")
    ).one()
    age = max(0.0, now - float(oldest)) if oldest else 0.0
    rows.append(
        StatusRow(
            id="queue",
            label="Job queue",
            status=_graded(age, _QUEUE_WARN_S, _QUEUE_ERROR_S),
            detail=f"{queued} queued" + (f", oldest waiting {_age(age)}" if queued else "") + ". A growing queue means the worker is down or stuck.",
        )
    )
    running, stalest = db.execute(
        text("SELECT count(*), extract(epoch FROM min(coalesce(heartbeat_at, updated_at))) FROM jobs WHERE status = 'processing'")
    ).one()
    stale = max(0.0, now - float(stalest)) if stalest else 0.0
    last_done = db.execute(text("SELECT extract(epoch FROM max(updated_at)) FROM jobs WHERE status IN ('done', 'failed')")).scalar()
    rows.append(
        StatusRow(
            id="worker",
            label="Worker",
            status="warn" if stale >= _HEARTBEAT_WARN_S else "ok",
            detail=(f"{running} running" + (f", stalest heartbeat {_age(stale)} ago" if running else ""))
            + (f". Last job finished {_age(max(0.0, now - float(last_done)))} ago." if last_done else ". No job has finished yet."),
        )
    )
    api_running, api_stalest = db.execute(
        text("SELECT count(*), extract(epoch FROM min(coalesce(heartbeat_at, updated_at))) FROM jobs WHERE status = 'running'")
    ).one()
    api_stale = max(0.0, now - float(api_stalest)) if api_stalest else 0.0
    rows.append(
        StatusRow(
            id="api_jobs",
            label="API jobs",
            status="warn" if api_stale >= _HEARTBEAT_WARN_S else "ok",
            detail=(
                f"{api_running} running" + (f", stalest heartbeat {_age(api_stale)} ago" if api_running else "")
                + ". Async scans, bulk fixes and triage run here, in the API process; the Worker row covers worker jobs."
            ),
        )
    )
    failed = db.execute(
        text("SELECT job_type, result FROM jobs WHERE status = 'failed' AND updated_at >= now() - interval '24 hours' ORDER BY updated_at DESC")
    ).all()
    rows.append(
        StatusRow(
            id="failed_jobs",
            label="Failed jobs (24 h)",
            status="warn" if failed else "ok",
            detail=f"{len(failed)} failed" if failed else "None",
        )
    )
    deliveries, backlog_oldest = db.execute(
        text(
            "SELECT count(*), extract(epoch FROM min(received_at)) FROM webhook_deliveries "
            "WHERE status = 'queue_failed' OR (status = 'queued' AND tenant_id IS NOT NULL)"
        )
    ).one()
    backlog_age = max(0.0, now - float(backlog_oldest)) if backlog_oldest else 0.0
    rows.append(
        StatusRow(
            id="webhooks",
            label="Webhook backlog",
            status=_graded(backlog_age, _BACKLOG_WARN_S, _BACKLOG_ERROR_S),
            detail=f"{deliveries} waiting" + (f", oldest {_age(backlog_age)}" if deliveries else ""),
        )
    )
    return rows, [f"{job_type}: {(result or 'no error text')[:_ERROR_TEXT_MAX]}" for job_type, result in failed[:5]]


def _redis_row(now: float) -> StatusRow:
    try:
        heartbeat = get_redis_client().get(HEARTBEAT_KEY)
    except (redis.RedisError, OSError):
        logger.warning("instance status: redis unreachable", exc_info=True)
        return StatusRow(id="redis", label="Redis and event consumer", status="error", detail="Redis is unreachable, so webhook events cannot be queued or processed.")
    if heartbeat is None:
        return StatusRow(id="redis", label="Redis and event consumer", status="warn", detail="Redis is up, but the event consumer has not reported in (its heartbeat expired or it never started).")
    try:
        age = max(0.0, now - float(heartbeat))
    except ValueError:
        return StatusRow(id="redis", label="Redis and event consumer", status="warn", detail="Redis is up; the consumer heartbeat is unreadable.")
    return StatusRow(
        id="redis", label="Redis and event consumer", status="warn" if age >= _HEARTBEAT_WARN_S else "ok",
        detail=f"Redis is up; the event consumer last reported {_age(age)} ago.",
    )


def _smtp_row() -> StatusRow:
    if smtp_configured():
        return StatusRow(id="smtp", label="Email (SMTP)", status="ok", detail="Configured")
    return StatusRow(
        id="smtp", label="Email (SMTP)", status="info",
        detail="Not configured: verification emails, password resets and email digests are not sent.",
    )


def _github_rows() -> list[StatusRow]:
    app_ready = bool(github_app_credentials.app_id() and github_app_credentials.private_key())
    rows = [
        StatusRow(
            id="github_app", label="GitHub App", status="ok" if app_ready else "warn",
            detail="Credentials are set" if app_ready else "No GitHub App credentials: installation tokens, GitHub sign-in and webhooks do not work.",
        )
    ]
    try:
        # /rate_limit costs no quota. Unauthenticated, so the remaining figure is the server's anonymous allowance,
        # shown only to prove GitHub answers; per-org limits come from each org's own token.
        r = httpx.get(f"{settings.github_api_base}/rate_limit", timeout=4.0)
        if r.status_code >= 500:
            r.raise_for_status()
        rows.append(StatusRow(id="github_api", label="GitHub API", status="ok", detail=f"Reachable (HTTP {r.status_code})"))
    except httpx.HTTPError as exc:
        rows.append(StatusRow(id="github_api", label="GitHub API", status="error", detail=f"Not reachable from the API container: {type(exc).__name__}"))
    return rows


@router.get("/status", response_model=InstanceStatus)
def instance_status(_admin: UserOut = Depends(require_workspace_admin), db: Session = Depends(get_db)) -> InstanceStatus:
    now = time.time()
    rows, failures = _db_rows(db, now)
    rows += [_redis_row(now), _smtp_row(), *_github_rows()]
    rows.append(
        StatusRow(id="build", label="Running build", status="ok", detail=f"Version {BUILD_VERSION}, commit {BUILD_COMMIT[:12]}")
    )
    return InstanceStatus(checked_at=now, rows=rows, recent_failures=failures)
