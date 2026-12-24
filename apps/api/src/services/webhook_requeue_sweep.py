"""Periodically re-XADD webhook_deliveries rows stuck at status='queue_failed', and also
a row still at status='queued' well past normal processing time -- the recovery path for
one whose stream entry was trimmed (see routers/webhooks.py's _WEBHOOK_STREAM_MAXLEN)
before the consumer group ever read it, not just for a failed XADD.

A transient Redis blip at receive time durably stores the verified payload but never
gets a second chance onto the stream without this -- the row would sit there forever,
silently absent from every downstream pipeline. Mirrors gap_heal_sweep.py's shape.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.redis_client import get_redis_client

logger = logging.getLogger(__name__)

# Must match routers/webhooks.py's own _WEBHOOK_STREAM_KEY/_WEBHOOK_STREAM_MAXLEN --
# duplicated since these are independently deployable services with no shared code.
_STREAM_KEY = "webhook_events"
_STREAM_MAXLEN = 50_000
# A row this old is treated as permanently lost rather than retried forever -- an outage
# lasting longer than this needs an operator, not an indefinite silent background retry.
_MAX_AGE_HOURS = 24
# A row still 'queued' this long after receipt is well past any normal XREADGROUP pickup
# latency -- either its stream entry was trimmed by _WEBHOOK_STREAM_MAXLEN before the
# consumer group read it, or the original XADD's success was never actually durable. We
# can't tell that apart from "consumer group is just genuinely backlogged," so under
# sustained backlog this can add a second stream entry for a delivery already in flight --
# the normalizer in apps/worker/src/event_consumer.py then runs twice for the same
# delivery_row_id. Safe only because every currently-ingested event type's DB write there
# is a genuine idempotent upsert: repo_events (ON CONFLICT DO NOTHING), security_alerts
# (ON CONFLICT DO UPDATE guarded by updated_at), org_members and repo_collaborators
# (guarded upserts) -- enforced by apps/worker/tests/test_event_consumer.py. A new
# ingested event type that skips a matching idempotency test would make re-XADD unsafe for it.
#
# Excludes rows event_consumer.py deliberately leaves 'queued' (not stuck): a null tenant_id (adopted
# when its installation syncs, else purged by retention_sweep), or an event_type with no normalizer yet (membership/team). Without this
# exclusion, this sweep would re-XADD those every tick forever -- the consumer re-acks
# without ever changing their status, defeating the whole point of bounding the stream.
# A delivery the consumer gives up on (malformed payload, missing required fields, too many
# failed attempts) is marked 'dropped' there, so it leaves this query for good instead of
# being re-queued each tick and crowding out genuinely stuck rows within the batch limit.
_STUCK_QUEUED_MINUTES = 30
_NOT_YET_NORMALIZED_EVENT_TYPES = ("membership", "team")
# Cap per tick so a large backlog can't block the loop indefinitely; the next tick picks
# up whatever's left.
_BATCH_LIMIT = 200


def enqueue_delivery(client, row_id: int, event_type: str, tenant_id: int | None) -> None:
    """Put one stored delivery on the stream for the worker's event consumer (XADD, trimmed like the receiver does)."""
    client.xadd(
        _STREAM_KEY,
        {
            "delivery_row_id": row_id,
            "event_type": event_type,
            "tenant_id": tenant_id if tenant_id is not None else "",
        },
        maxlen=_STREAM_MAXLEN,
        approximate=True,
    )


def run_webhook_requeue_sweep(db: Session) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=_MAX_AGE_HOURS)
    stuck_queued_cutoff = datetime.now(timezone.utc) - timedelta(minutes=_STUCK_QUEUED_MINUTES)
    # FOR UPDATE SKIP LOCKED so concurrent API replicas each claim a disjoint set of rows
    # instead of racing to re-XADD the same one. Held for the whole batch (single commit
    # at the end), not released mid-loop.
    #
    # queue_failed rows first: a stuck 'queued' row stays 'queued' after its re-XADD, so it matches again on
    # every tick, and with plain id order a few hundred of them would fill every batch and starve the
    # queue_failed rows (which never reached the stream at all). Stuck 'queued' rows are also only retried
    # within _MAX_AGE_HOURS of receipt, so one the consumer never settles is not re-added forever; it keeps
    # its status (it may still be in the stream) for the retention sweep.
    rows = db.execute(
        text(
            "SELECT id, tenant_id, event_type, received_at, status FROM webhook_deliveries "
            "WHERE status = 'queue_failed' OR ("
            "  status = 'queued' AND received_at < :stuck_queued_cutoff AND received_at >= :max_age_cutoff"
            "  AND tenant_id IS NOT NULL AND event_type != ALL(:not_yet_normalized)"
            ") "
            "ORDER BY CASE WHEN status = 'queue_failed' THEN 0 ELSE 1 END, id "
            "LIMIT :limit FOR UPDATE SKIP LOCKED"
        ),
        {
            "limit": _BATCH_LIMIT,
            "stuck_queued_cutoff": stuck_queued_cutoff,
            "max_age_cutoff": cutoff,
            "not_yet_normalized": list(_NOT_YET_NORMALIZED_EVENT_TYPES),
        },
    ).fetchall()
    if not rows:
        return

    # The 24h abandon cutoff only applies to 'queue_failed' rows -- a stuck 'queued' row
    # hasn't failed anything, it just needs another XADD, so it's always retryable.
    stale_ids = [row.id for row in rows if row.status == "queue_failed" and row.received_at < cutoff]
    retryable = [row for row in rows if row.id not in stale_ids]

    if stale_ids:
        logger.error(
            "webhook requeue sweep abandoning %d row(s) older than %dh -- never made it onto "
            "the queue and won't be retried again: ids=%s",
            len(stale_ids), _MAX_AGE_HOURS, stale_ids,
        )
        db.execute(
            text("UPDATE webhook_deliveries SET status = 'queue_abandoned' WHERE id = ANY(:ids)"),
            {"ids": stale_ids},
        )

    if retryable:
        logger.warning("webhook requeue sweep retrying %d row(s) stuck at queue_failed or queued", len(retryable))
        client = get_redis_client()
        requeued_ids = []
        for row in retryable:
            try:
                enqueue_delivery(client, row.id, row.event_type, row.tenant_id)
            except Exception:
                # Redis is still down -- leave this and every remaining row in this
                # tick's batch at queue_failed rather than hammering a dead Redis.
                logger.exception(
                    "webhook requeue sweep failed to re-enqueue row %d, aborting this tick's remaining retries", row.id
                )
                break
            requeued_ids.append(row.id)
        if requeued_ids:
            db.execute(
                text("UPDATE webhook_deliveries SET status = 'queued' WHERE id = ANY(:ids)"),
                {"ids": requeued_ids},
            )

    db.commit()
