"""Is GitHub data reaching Clevis? One read-only summary for an org admin.

Several views (activity by repo, the Dependabot and code-scanning columns, the member access review, the
burn-down) are filled from webhook deliveries, so "No events recorded" is ambiguous: a quiet org, or
broken ingestion. This answers it from rows that already exist (``webhook_deliveries``, the event
rollup and the sync cursors); nothing is stored for it."""

from datetime import datetime, timedelta, timezone

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import (
    ActivitySyncCursor,
    GitHubInstallation,
    OrgMembershipSyncCursor,
    RepoEventDailyCount,
    WebhookDelivery,
    get_db,
)
from src.core.path_params import RowId
from src.core.rate_limit import rate_limit
from src.core.rbac import OrgContext, require_org_role
from src.core.redis_client import get_redis_client
from src.repositories import audit_repo, installation_repo
from src.services import webhook_requeue_sweep

logger = logging.getLogger(__name__)

router = APIRouter()

_WINDOW = timedelta(hours=24)
# Permanent losses (abandoned / dropped) stay on the card for a month, long enough to be noticed.
_LOSS_LOOKBACK = timedelta(days=30)


class IngestionHealth(BaseModel):
    # Whether GitHub data ever reached this org: a stored delivery, or (once the retention sweep has purged a
    # quiet org's old deliveries) an event in the permanent daily rollup. False is the "webhook URL or secret
    # not configured?" case.
    has_deliveries: bool
    # Whether a webhook delivery row is stored for this org. False with has_deliveries true means the data
    # came from backfill, or the quiet org's old deliveries were purged: not evidence the webhook works.
    has_webhook_deliveries: bool
    # Newest delivery, else the start of the newest day with a recorded event (day precision, and it also
    # covers backfilled events, so it is a "data arrived" signal rather than strictly a webhook one).
    last_received_at: datetime | None
    # received_at of the newest delivery the worker has finished with (no separate processed time is kept).
    last_processed_at: datetime | None
    # Deliveries received in the last `window_hours`, by outcome.
    window_hours: int
    received: int
    queue_failed: int
    queue_abandoned: int
    dropped: int
    # Still waiting for the worker (status "queued").
    pending: int
    # Rows still waiting for the worker (queued or queue_failed) however old, and the oldest one's received_at:
    # a worker or Redis outage longer than the window must not look healthy.
    backlog: int
    oldest_backlog_at: datetime | None
    # Deliveries permanently lost (abandoned or dropped) in the last `loss_lookback_days`.
    loss_lookback_days: int
    lost_recent: int
    # Last successful event backfill / gap-heal, and membership reconcile.
    last_backfill_at: datetime | None
    # Why that backfill could not read all of the history (a page/repo cap was hit, a repo was skipped), or None.
    # repo_events and the weekly counts may under-report until a later run reads more.
    backfill_incomplete_reason: str | None = None
    last_membership_reconcile_at: datetime | None


def _not_removed_by_uninstall():
    """An uninstall drops the rows still waiting. That is not a loss to investigate, so neither the counts nor the
    dropped list include them (a NULL reason predates the column and stays in)."""
    return or_(
        WebhookDelivery.drop_reason.is_(None),
        WebhookDelivery.drop_reason != installation_repo.INSTALLATION_REMOVED_DROP_REASON,
    )


@router.get("/orgs/{org_login}/ingestion-health", response_model=IngestionHealth)
def ingestion_health(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    tenant_id = ctx.org.tenant_id
    since = datetime.now(timezone.utc) - _WINDOW
    mine = WebhookDelivery.tenant_id == tenant_id

    last_received, total = db.query(func.max(WebhookDelivery.received_at), func.count()).filter(mine).one()
    if last_received is None:
        # Retention deletes processed deliveries after `retention_webhook_deliveries_days`, so a quiet org can
        # have none left although ingestion works; the daily rollup is never purged.
        last_day = db.query(func.max(RepoEventDailyCount.day)).filter(RepoEventDailyCount.tenant_id == tenant_id).scalar()
        if last_day is not None:
            last_received = datetime(last_day.year, last_day.month, last_day.day, tzinfo=timezone.utc)
    last_processed = (
        db.query(func.max(WebhookDelivery.received_at)).filter(mine, WebhookDelivery.status == "processed").scalar()
    )
    by_status = dict(
        db.query(WebhookDelivery.status, func.count())
        .filter(mine, WebhookDelivery.received_at >= since)
        .group_by(WebhookDelivery.status)
        .all()
    )
    dropped = (
        db.query(func.count())
        .filter(
            mine,
            WebhookDelivery.status == "dropped",
            WebhookDelivery.received_at >= since,
            _not_removed_by_uninstall(),
        )
        .scalar()
    )
    backlog, oldest_backlog = (
        db.query(func.count(), func.min(WebhookDelivery.received_at))
        .filter(mine, WebhookDelivery.status.in_(("queued", "queue_failed")))
        .one()
    )
    lost_recent = (
        db.query(func.count())
        .filter(
            mine,
            WebhookDelivery.status.in_(("queue_abandoned", "dropped")),
            WebhookDelivery.received_at >= datetime.now(timezone.utc) - _LOSS_LOOKBACK,
            _not_removed_by_uninstall(),
        )
        .scalar()
    )
    backfill, backfill_incomplete = (
        db.query(ActivitySyncCursor.last_synced_at, ActivitySyncCursor.incomplete_reason)
        .filter(ActivitySyncCursor.tenant_id == tenant_id)
        .one_or_none()
        or (None, None)
    )
    reconcile = (
        db.query(OrgMembershipSyncCursor.last_synced_at).filter(OrgMembershipSyncCursor.tenant_id == tenant_id).scalar()
    )
    return IngestionHealth(
        has_deliveries=total > 0 or last_received is not None,
        has_webhook_deliveries=total > 0,
        last_received_at=last_received,
        last_processed_at=last_processed,
        window_hours=int(_WINDOW.total_seconds() // 3600),
        received=sum(by_status.values()),
        queue_failed=by_status.get("queue_failed", 0),
        queue_abandoned=by_status.get("queue_abandoned", 0),
        dropped=dropped,
        pending=by_status.get("queued", 0),
        backlog=backlog,
        oldest_backlog_at=oldest_backlog,
        loss_lookback_days=_LOSS_LOOKBACK.days,
        lost_recent=lost_recent,
        last_backfill_at=backfill,
        backfill_incomplete_reason=backfill_incomplete,
        last_membership_reconcile_at=reconcile,
    )


class DroppedDelivery(BaseModel):
    id: int
    event_type: str
    received_at: datetime
    # Short code set by the worker (malformed_payload, missing_fields, too_many_failures,
    # delivery_attempts_exceeded); None for a delivery dropped before the reason was recorded.
    drop_reason: str | None
    drop_error: str | None
    # False for a row dropped before the reason was recorded (it may have been dropped by an uninstall).
    reprocessable: bool = False


_DROPPED_LIST_LIMIT = 50
# The reasons the worker's event consumer records when it gives up on a delivery. Only those can be reprocessed:
# a row with no reason predates the column and may have been dropped by an uninstall, and the uninstall purge's own
# reason (installation_removed) must never bring a disconnected tenant's events back.
_REPROCESSABLE_REASONS = ("malformed_payload", "missing_fields", "too_many_failures", "delivery_attempts_exceeded")


@router.get("/orgs/{org_login}/webhook-deliveries/dropped", response_model=list[DroppedDelivery])
def list_dropped_deliveries(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    """The org's newest dropped deliveries (within the loss lookback), with why each was dropped."""
    rows = (
        db.query(WebhookDelivery)
        .filter(
            WebhookDelivery.tenant_id == ctx.org.tenant_id,
            WebhookDelivery.status == "dropped",
            WebhookDelivery.received_at >= datetime.now(timezone.utc) - _LOSS_LOOKBACK,
            _not_removed_by_uninstall(),
        )
        .order_by(WebhookDelivery.id.desc())
        .limit(_DROPPED_LIST_LIMIT)
        .all()
    )
    return [
        DroppedDelivery(
            id=r.id, event_type=r.event_type, received_at=r.received_at, drop_reason=r.drop_reason,
            drop_error=r.drop_error, reprocessable=r.drop_reason in _REPROCESSABLE_REASONS,
        )
        for r in rows
    ]


@router.post(
    "/orgs/{org_login}/webhook-deliveries/{delivery_row_id}/reprocess",
    response_model=DroppedDelivery,
    dependencies=[Depends(rate_limit())],
)
def reprocess_dropped_delivery(
    delivery_row_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Put a dropped delivery back on the queue, for one dropped because of a since-fixed bug or a transient
    failure. Only this org's own rows the consumer dropped qualify (anything else is 404, not revealing other
    tenants' rows); one with no recorded reason or dropped by an uninstall is 409, and so is any reprocess while the
    org has no GitHub App installation (checked under the same lock as the uninstall purge).
    The status flips back to ``queued`` and the entry is added to the stream in one transaction: if Redis is
    down nothing changes and the answer is 503. The consumer is idempotent per delivery (see
    webhook_requeue_sweep), so a reprocess cannot double-count. Audited as ``webhook_delivery.reprocess``."""
    row = (
        db.query(WebhookDelivery)
        .filter(
            WebhookDelivery.id == delivery_row_id,
            WebhookDelivery.tenant_id == ctx.org.tenant_id,
            WebhookDelivery.status == "dropped",
        )
        .with_for_update()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No dropped delivery with that id")
    if row.drop_reason not in _REPROCESSABLE_REASONS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery was not dropped because of a processing failure, so it cannot be reprocessed",
        )
    installation_repo.lock_tenant_installs(db, ctx.org.tenant_id)
    if db.query(GitHubInstallation.id).filter(GitHubInstallation.tenant_id == ctx.org.tenant_id).first() is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The GitHub App is not installed for this organization, so there is nothing to process this into",
        )
    previous = {"drop_reason": row.drop_reason, "drop_error": row.drop_error}
    snapshot = DroppedDelivery(
        id=row.id, event_type=row.event_type, received_at=row.received_at, **previous
    )
    row.status = "queued"
    row.drop_reason = None
    row.drop_error = None
    try:
        webhook_requeue_sweep.enqueue_delivery(get_redis_client(), row.id, row.event_type, row.tenant_id)
    except Exception:
        logger.exception("reprocess of webhook delivery %d could not be queued", row.id)
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The queue is unavailable; try again shortly"
        )
    audit_repo.write(
        db, actor=user.email, action="webhook_delivery.reprocess", target=ctx.org.github_login,
        payload={"delivery_row_id": row.id, "event_type": row.event_type, **previous},
        tenant_id=ctx.org.tenant_id, commit=False,
    )
    db.commit()
    return snapshot

