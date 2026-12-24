from datetime import datetime

from pydantic import BaseModel, ConfigDict, computed_field

from src.services import job_backoff

# Job types whose failed row can be re-run from the UI: each is rebuilt from the org's own connection (a fresh
# installation token), never from the finished row, whose token was scrubbed. Keep in step with
# services/job_retry.py.
RETRYABLE_JOB_TYPES = frozenset(
    {"github.backfill_repo_events", "github.backfill_security_alerts", "github.reconcile_org_membership"}
)


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_type: str
    status: str
    result: str | None
    created_at: datetime
    updated_at: datetime
    # How many times the worker has already given up on this job and put it back (crash reclaims included).
    retry_count: int = 0

    @computed_field
    @property
    def max_retries(self) -> int:
        return job_backoff.MAX_RETRIES

    @computed_field
    @property
    def next_attempt_at(self) -> datetime | None:
        return job_backoff.next_attempt_at(self.status, self.retry_count, self.updated_at)

    @computed_field
    @property
    def can_cancel(self) -> bool:
        """Only a job no worker has claimed yet; the cancel is fenced on that in SQL."""
        return self.status == "queued"

    @computed_field
    @property
    def can_retry(self) -> bool:
        return self.status == "failed" and self.job_type in RETRYABLE_JOB_TYPES


class MyJobOut(BaseModel):
    """One of the caller's own jobs, as "My recent jobs" lists it. Deliberately not ``JobOut``: ``result`` of a
    finished scan is the whole scan, so only a failure's (already redacted) reason is returned, and the payload,
    which holds an encrypted GitHub token, never is."""

    id: int
    job_type: str
    status: str
    # What it ran against: "owner/repo" for a cache clear, the org login for the API-run jobs.
    target: str | None
    # Why it failed; None unless status is "failed".
    error: str | None
    created_at: datetime
    updated_at: datetime
