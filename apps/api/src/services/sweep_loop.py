"""Shared shape for the API's periodic background sweep loops (gap-heal, membership
reconcile, leadership digest): an asyncio while-True-plus-sleep loop, the smallest thing
that satisfies "runs periodically" without pulling in APScheduler/Celery/cron.

Each loop's per-tick session bypasses get_db()'s finally-block reset, so _run_sweep resets
app.tenant_id/app.user_id itself after the sweep runs -- the sweep sets them via plain SET
(not SET LOCAL) and commits, making it durable on the physical connection. Without this
reset, the pool would hand the next checkout a connection with a leftover tenant context.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import func, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from src.core.app_config import get_config
from src.core._sanitize import sanitize_error
from src.core.db import BackgroundLoopStatus, SessionLocal

log = logging.getLogger(__name__)


def _read_poll_seconds(*, config_key: str, default_seconds: int, min_seconds: int, max_seconds: int) -> int:
    raw = get_config(config_key, str(default_seconds))
    try:
        return max(min_seconds, min(max_seconds, int(raw)))
    except ValueError:
        log.warning("%s %r is not an integer; using %d", config_key, raw, default_seconds)
        return default_seconds


class SweepReportedError(Exception):
    """A sweep that returned normally but logged a failure it had caught (one tenant, one table, one send)."""


class _FirstError(logging.Handler):
    """Remembers the first ERROR record logged by the thread that created it."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.thread_id = threading.get_ident()
        self.message: str | None = None

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread == self.thread_id and self.message is None:
            cause = record.exc_info[1] if record.exc_info else None
            self.message = record.getMessage() + (f" ({type(cause).__name__}: {cause})" if cause else "")


def _run_sweep(sweep_fn: Callable[[Session], None]) -> str | None:
    """Run one sweep. Returns the first failure it logged and swallowed, so the loop's health does not report a
    tick in which the work failed as a good one."""
    seen = _FirstError()
    logging.getLogger().addHandler(seen)
    with SessionLocal() as db:
        try:
            sweep_fn(db)
        finally:
            logging.getLogger().removeHandler(seen)
            db.rollback()
            db.execute(text("RESET app.tenant_id"))
            db.execute(text("RESET app.user_id"))
            db.commit()
    return seen.message


def _record_tick(label: str, interval_seconds: int, error: BaseException | None) -> None:
    """Upsert the loop's row in background_loop_status. Best effort: a failure here is logged and never stops the loop."""
    now = datetime.now(timezone.utc)
    message = None if error is None else sanitize_error(f"{type(error).__name__}: {error}")
    values = {"label": label, "last_tick_at": now, "interval_seconds": interval_seconds, "last_error": message}
    if error is None:
        values["last_ok_at"] = now
    try:
        with SessionLocal() as db:
            # Bound the write: a status row locked by another transaction must fail this best-effort record fast
            # instead of holding the loop back from its next sweep.
            db.execute(text("SET LOCAL lock_timeout = '2s'"))
            db.execute(text("SET LOCAL statement_timeout = '5s'"))
            stmt = insert(BackgroundLoopStatus).values(**values)
            db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["label"],
                    set_={k: v for k, v in values.items() if k != "label"},
                    # A replica's delayed write must not replace a newer tick another replica already recorded.
                    where=BackgroundLoopStatus.last_tick_at <= now,
                )
            )
            if error is None:
                # Kept even when a newer tick already rejected the row above: the success still happened.
                db.execute(
                    update(BackgroundLoopStatus)
                    .where(BackgroundLoopStatus.label == label)
                    .values(last_ok_at=func.greatest(BackgroundLoopStatus.last_ok_at, now))
                )
            db.commit()
    except Exception:
        log.exception("%s sweep loop could not record its tick", label)


async def run_sweep_loop(
    *,
    label: str,
    sweep_fn: Callable[[Session], None],
    config_key: str,
    default_seconds: int,
    min_seconds: int,
    max_seconds: int,
) -> None:
    """Run sweep_fn in a thread, then sleep, forever. A single iteration's exception never
    kills the loop -- it's logged and the loop keeps ticking on the next cycle."""
    log.info("%s sweep loop started", label)
    while True:
        error: Exception | None = None
        try:
            reported = await asyncio.to_thread(_run_sweep, sweep_fn)
            if reported:
                error = SweepReportedError(reported)
        except Exception as exc:
            error = exc
            log.exception("%s sweep iteration failed", label)
        # get_config is a synchronous DB read on a cache miss, so keep it off the event loop too.
        poll_seconds = await asyncio.to_thread(
            _read_poll_seconds,
            config_key=config_key,
            default_seconds=default_seconds,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )
        await asyncio.to_thread(_record_tick, label, poll_seconds, error)
        await asyncio.sleep(poll_seconds)
