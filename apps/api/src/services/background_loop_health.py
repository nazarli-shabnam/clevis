"""One staleness rule for Ingestion health, Diagnostics and Prometheus."""

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from src.core.db import BackgroundLoopStatus


def loop_health(db: Session) -> list[tuple[BackgroundLoopStatus, bool]]:
    """Pair each recorded loop with its stale flag. Allow three intervals plus a minute for the tick."""
    rows = db.query(BackgroundLoopStatus).order_by(BackgroundLoopStatus.label).all()
    now = datetime.now(timezone.utc)
    return [(row, now - row.last_tick_at > timedelta(seconds=3 * row.interval_seconds + 60)) for row in rows]
