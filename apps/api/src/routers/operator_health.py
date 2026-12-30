"""Machine-readable operator health: the numbers that silently stall (#1740).

GET /internal/metrics answers Prometheus text exposition format. It is for the operator running the stack, so it is
instance-wide (not per tenant) and gated by either ``METRICS_API_TOKEN`` (a scraper's bearer token) or a workspace
admin's session. Everything is read live and nothing is stored. A section whose source is down (Redis) is left out
and ``clevis_redis_up`` says why, so one dead dependency never hides the others.

The event consumer's heartbeat is a file inside the worker container (its healthcheck reads it), which the API
cannot see, so the consumer also publishes it to a Redis key with a short TTL (``HEARTBEAT_KEY``). A missing key
therefore means "stale or consumer down"; alert on its absence."""

import logging
import time

import redis
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.core.auth import require_auth, require_workspace_admin
from src.core.version import BUILD_COMMIT, BUILD_VERSION
from src.core.db import get_db, set_session_tenant
from src.core.redis_client import get_redis_client
from src.core.config import settings
from src.routers.internal_jobs import bearer_matches
from src.services.background_loop_health import loop_health

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])

# Shared with apps/worker/src/event_consumer.py (the API and worker do not import each other).
STREAM_KEY = "webhook_events"
GROUP_NAME = "event_processors"
HEARTBEAT_KEY = "worker:event_consumer:heartbeat"

_JOB_STATUSES = ("queued", "processing", "failed", "done")
_DELIVERY_STATUSES = ("queued", "queue_failed", "queue_abandoned", "processed", "dropped")


def _authorize(authorization: str | None, db: Session) -> None:
    """The metrics token (never ``WORKER_API_TOKEN``, which can mint GitHub tokens), else a workspace admin's bearer
    session. Never the cookie: a scraper sends a header."""
    if bearer_matches(authorization, settings.metrics_api_token):
        return
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=authorization[7:])
    require_workspace_admin(require_auth(credentials=credentials, session=None, db=db))


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _build_lines() -> list[str]:
    return [
        "# HELP clevis_build_info The running version and commit; the value is always 1.",
        "# TYPE clevis_build_info gauge",
        f'clevis_build_info{{version="{_label(BUILD_VERSION)}",commit="{_label(BUILD_COMMIT)}"}} 1',
    ]


def _db_lines(db: Session) -> list[str]:
    now = time.time()
    lines = ["# HELP clevis_jobs Jobs by status.", "# TYPE clevis_jobs gauge"]
    by_status = dict(db.execute(text("SELECT status, count(*) FROM jobs GROUP BY status")).all())
    lines += [f'clevis_jobs{{status="{s}"}} {by_status.get(s, 0)}' for s in _JOB_STATUSES]

    oldest_queued = db.execute(text("SELECT extract(epoch FROM min(created_at)) FROM jobs WHERE status = 'queued'")).scalar()
    # A processing job's heartbeat is touched every ~10 s; a stale one means a crashed or wedged worker.
    stalest = db.execute(
        text("SELECT extract(epoch FROM min(coalesce(heartbeat_at, updated_at))) FROM jobs WHERE status = 'processing'")
    ).scalar()
    lines += [
        "# HELP clevis_jobs_oldest_queued_age_seconds Age of the oldest queued job (0 when none).",
        "# TYPE clevis_jobs_oldest_queued_age_seconds gauge",
        f"clevis_jobs_oldest_queued_age_seconds {max(0.0, now - float(oldest_queued)) if oldest_queued else 0}",
        "# HELP clevis_jobs_processing_stalest_heartbeat_age_seconds Longest time since a processing job last proved it was alive (0 when none).",
        "# TYPE clevis_jobs_processing_stalest_heartbeat_age_seconds gauge",
        f"clevis_jobs_processing_stalest_heartbeat_age_seconds {max(0.0, now - float(stalest)) if stalest else 0}",
    ]

    deliveries = dict(db.execute(text("SELECT status, count(*) FROM webhook_deliveries GROUP BY status")).all())
    oldest_backlog = db.execute(
        text(
            "SELECT extract(epoch FROM min(received_at)) FROM webhook_deliveries "
            # A tenant-less 'queued' row (an event for an installation Clevis does not know) is acknowledged and left
            # queued on purpose until retention purges it, so it is not a stuck delivery.
            "WHERE status = 'queue_failed' OR (status = 'queued' AND tenant_id IS NOT NULL)"
        )
    ).scalar()
    lines += ["# HELP clevis_webhook_deliveries Stored webhook deliveries by status.", "# TYPE clevis_webhook_deliveries gauge"]
    lines += [f'clevis_webhook_deliveries{{status="{s}"}} {deliveries.get(s, 0)}' for s in _DELIVERY_STATUSES]
    lines += [
        "# HELP clevis_webhook_deliveries_oldest_backlog_age_seconds Age of the oldest delivery still waiting to be processed, leaving out tenant-less ones that are deliberately left queued (0 when none).",
        "# TYPE clevis_webhook_deliveries_oldest_backlog_age_seconds gauge",
        f"clevis_webhook_deliveries_oldest_backlog_age_seconds {max(0.0, now - float(oldest_backlog)) if oldest_backlog else 0}",
    ]
    return lines


def _loop_lines(db: Session) -> list[str]:
    stale = [
        "# HELP clevis_background_loop_stale Whether the last tick is overdue.",
        "# TYPE clevis_background_loop_stale gauge",
    ]
    failing = [
        "# HELP clevis_background_loop_failing Whether the latest tick failed.",
        "# TYPE clevis_background_loop_failing gauge",
    ]
    for row, overdue in loop_health(db):
        label = row.label.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        stale.append(f'clevis_background_loop_stale{{loop="{label}"}} {int(overdue)}')
        failing.append(f'clevis_background_loop_failing{{loop="{label}"}} {int(row.last_error is not None)}')
    return stale + failing


def _org_lines(db: Session) -> list[str]:
    """Per connected org: age of its newest stored scan, and how many notification destinations failed their last send.
    Destinations are tenant-isolated (RLS), so each org is read under its own tenant, the way the sweeps do."""
    now = time.time()
    scan_age: list[str] = []
    failing: list[str] = []
    orgs = db.execute(text("SELECT t.id, o.github_login FROM tenants t JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org' ORDER BY o.github_login")).all()
    for tenant_id, login in orgs:
        set_session_tenant(db, tenant_id)
        label = login.replace("\\", "\\\\").replace('"', '\\"')
        newest = db.execute(
            text("SELECT extract(epoch FROM max(created_at)) FROM scan_results WHERE owner = :o AND tenant_id = :t"),
            {"o": login, "t": tenant_id},
        ).scalar()
        if newest:
            scan_age.append(f'clevis_last_scan_age_seconds{{org="{label}"}} {max(0.0, now - float(newest)):.0f}')
        count = db.execute(
            text(
                "SELECT count(*) FROM notification_destinations "
                # 'paused' is a failure outcome too: after 10 failed sends the destination is switched off
                # and marked paused, and it must stay visible until someone re-enables it (#2523).
                "WHERE last_status IN ('failed', 'paused') AND tenant_id = :t"
            ),
            {"t": tenant_id},
        ).scalar()
        failing.append(f'clevis_destination_failures{{org="{label}"}} {int(count or 0)}')
    return [
        "# HELP clevis_last_scan_age_seconds Seconds since the org's newest stored scan (absent for an org never scanned).",
        "# TYPE clevis_last_scan_age_seconds gauge",
        *scan_age,
        "# HELP clevis_destination_failures Notification destinations whose last send failed, or that were paused after repeated failures, per org.",
        "# TYPE clevis_destination_failures gauge",
        *failing,
    ]


def _redis_lines() -> list[str]:
    try:
        client = get_redis_client()
        length = client.xlen(STREAM_KEY)
        try:
            groups = client.xinfo_groups(STREAM_KEY)
        except redis.ResponseError:  # the stream (and so its group) does not exist yet
            groups = []
        heartbeat = client.get(HEARTBEAT_KEY)
    except (redis.RedisError, OSError):
        logger.warning("operator metrics: redis unreachable", exc_info=True)
        return ["# HELP clevis_redis_up Whether the API could read Redis.", "# TYPE clevis_redis_up gauge", "clevis_redis_up 0"]
    group = next((g for g in groups if g.get("name") == GROUP_NAME), None)
    lines = [
        "# HELP clevis_redis_up Whether the API could read Redis.",
        "# TYPE clevis_redis_up gauge",
        "clevis_redis_up 1",
        "# HELP clevis_event_stream_length Entries retained on the webhook event stream.",
        "# TYPE clevis_event_stream_length gauge",
        f"clevis_event_stream_length {length}",
        "# HELP clevis_event_stream_group_present Whether the consumer group exists.",
        "# TYPE clevis_event_stream_group_present gauge",
        f"clevis_event_stream_group_present {1 if group else 0}",
    ]
    if group:
        lines += [
            "# HELP clevis_event_stream_pending Entries delivered to a consumer and not yet acknowledged.",
            "# TYPE clevis_event_stream_pending gauge",
            f"clevis_event_stream_pending {int(group.get('pending') or 0)}",
        ]
        if group.get("lag") is not None:  # Redis >= 7 only
            lines += [
                "# HELP clevis_event_stream_lag Entries not yet delivered to the group.",
                "# TYPE clevis_event_stream_lag gauge",
                f"clevis_event_stream_lag {int(group['lag'])}",
            ]
    if heartbeat is not None:
        try:
            age = max(0.0, time.time() - float(heartbeat))
        except ValueError:
            age = None
        if age is not None:
            lines += [
                "# HELP clevis_event_consumer_heartbeat_age_seconds Seconds since the event consumer last proved it was alive (startup, a completed cycle, or progress while waiting on a busy tenant lock). Absent when the heartbeat has expired.",
                "# TYPE clevis_event_consumer_heartbeat_age_seconds gauge",
                f"clevis_event_consumer_heartbeat_age_seconds {age:.1f}",
            ]
    return lines


@router.get("/metrics", response_class=Response)
def metrics(authorization: str | None = Header(default=None), db: Session = Depends(get_db)) -> Response:
    _authorize(authorization, db)
    lines = _db_lines(db)
    try:
        # Roll back just the loop query so the org queries can still run on this transaction.
        with db.begin_nested():
            loop_lines = _loop_lines(db)
    except SQLAlchemyError:
        logger.warning("metrics: background loop status unavailable", exc_info=True)
    else:
        lines.extend(loop_lines)
    body = "\n".join(_build_lines() + lines + _org_lines(db) + _redis_lines()) + "\n"
    return Response(content=body, media_type="text/plain; version=0.0.4; charset=utf-8")
