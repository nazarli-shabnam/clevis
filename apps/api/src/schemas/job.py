from datetime import datetime

from pydantic import BaseModel, ConfigDict


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_type: str
    status: str
    result: str | None
    created_at: datetime
    updated_at: datetime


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
