"""When a requeued background job is tried again, as the worker decides it.

Mirrors apps/worker/src/worker.py: ``MAX_RETRIES``, and the claim query's rule that a requeued job (retry_count > 0)
is taken once ``updated_at <= NOW() - LEAST(30 * 2^retry_count, 480) seconds``. A job held for a spent GitHub quota
has ``updated_at`` stamped ahead so the same rule yields the end of that hold. Keep these in step with the worker.
"""

from datetime import datetime, timedelta

MAX_RETRIES = 5
_BACKOFF_BASE_SECONDS = 30
_BACKOFF_CAP_SECONDS = 480


def backoff_seconds(retry_count: int) -> int:
    return min(_BACKOFF_BASE_SECONDS * 2**retry_count, _BACKOFF_CAP_SECONDS)


def next_attempt_at(status: str, retry_count: int, updated_at: datetime) -> datetime | None:
    """When a queued job that already failed once becomes claimable; None for any other job (a first attempt is
    claimed as soon as a worker polls)."""
    if status != "queued" or retry_count <= 0:
        return None
    return updated_at + timedelta(seconds=backoff_seconds(retry_count))
