"""Counts of webhook deliveries rejected because their signature did not verify (#1602).

A wrong or rotated webhook secret makes every delivery answer 401, and nothing in Clevis said so: events simply
stopped arriving. The receiver bumps an hourly counter here and the workspace-admin Ingestion health view reads it.
Counters only, no payload and no source address: a rejected delivery is unauthenticated, so it cannot be tied to a
tenant. They live in Redis (hourly keys that expire on their own), not Postgres, so a flood of junk requests costs
a cheap INCR instead of a row, and no migration is needed. Both sides are best effort: Redis being down must never
turn a rejection into a 500, and a failed read answers "unknown" rather than zero."""

import logging
from datetime import datetime, timedelta, timezone

from src.core.redis_client import get_redis_client

logger = logging.getLogger(__name__)

WINDOW_HOURS = 24
_KEY_PREFIX = "webhook:rejected:"
# Longer than the window, so the oldest hour is still readable for the whole of the hour after it.
_KEY_TTL_SECONDS = (WINDOW_HOURS + 2) * 3600


def _key(hour: datetime) -> str:
    return f"{_KEY_PREFIX}{hour:%Y%m%d%H}"


def record_rejection(now: datetime | None = None) -> None:
    """Count one rejected delivery in the current hour. Never raises."""
    hour = now or datetime.now(timezone.utc)
    try:
        client = get_redis_client()
        key = _key(hour)
        pipe = client.pipeline()
        pipe.incr(key)
        pipe.expire(key, _KEY_TTL_SECONDS)
        pipe.execute()
    except Exception:
        logger.warning("Could not count a rejected webhook delivery in Redis", exc_info=True)


def last_24_hours(now: datetime | None = None) -> list[tuple[datetime, int]] | None:
    """(hour start, rejected count) for the last WINDOW_HOURS hours, oldest first, or None when Redis cannot be read."""
    current = (now or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    hours = [current - timedelta(hours=i) for i in range(WINDOW_HOURS - 1, -1, -1)]
    try:
        values = get_redis_client().mget([_key(h) for h in hours])
    except Exception:
        logger.warning("Could not read rejected webhook delivery counts from Redis", exc_info=True)
        return None
    return [(h, int(v or 0)) for h, v in zip(hours, values)]
