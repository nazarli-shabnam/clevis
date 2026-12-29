"""Values the API copies from the worker, which cannot share a module with it."""

import worker
from src.services import job_backoff


def test_job_backoff_mirrors_the_worker():
    """services/job_backoff.py tells the UI when a requeued job runs again; the worker's claim query decides it."""
    api = (job_backoff.MAX_RETRIES, job_backoff._BACKOFF_BASE_SECONDS, job_backoff._BACKOFF_CAP_SECONDS)
    assert api == (worker.MAX_RETRIES, worker._RETRY_BACKOFF_BASE_SECONDS, worker._RETRY_BACKOFF_CAP_SECONDS)
