from datetime import date, datetime

from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, SecretStr, model_validator


MAX_EVENTS_WINDOW_DAYS = 31


class OrgEventsInput(BaseModel):
    # Optional: falls back to a GitHub App installation token when one is connected
    # for this org (see src.services.token_resolution).
    token: SecretStr | None = None
    per_page: int = Field(default=30, ge=1, le=100)
    # Only events on these UTC calendar days, both inclusive (a heatmap week drills down to its events). Either
    # alone is open-ended; the span is capped so one request cannot ask for a whole year.
    since: date | None = None
    until: date | None = None

    @model_validator(mode="after")
    def _check_window(self):
        if self.since and self.until:
            if self.until < self.since:
                raise ValueError("until must not be before since")
            if (self.until - self.since).days >= MAX_EVENTS_WINDOW_DAYS:
                raise ValueError(f"the window may span at most {MAX_EVENTS_WINDOW_DAYS} days")
        return self


class OrgEvent(BaseModel):
    id: str
    type: str
    actor: str
    actor_avatar: str
    repo: str
    summary: str
    created_at: datetime


class OrgEventsResponse(BaseModel):
    org: str
    events: list[OrgEvent]
    # Why a windowed (heatmap week) list may not show everything the cell counted (#2217):
    # before_retention (stored events purged, only the daily rollup remains), bots_only (every
    # stored event that week is a bot's, and bots are filtered out), beyond_live_history (the
    # week is older than the one live GitHub page covered), partial_live_history (that page was
    # full and its oldest event falls inside the week, so the week's start was never searched),
    # capped (more events than the page).
    window_note: (
        Literal["before_retention", "bots_only", "beyond_live_history", "partial_live_history", "capped"] | None
    ) = None
    # Bot event times from the live page, kept off the wire so a windowed read can say bots_only.
    _bot_event_times: list[datetime] = PrivateAttr(default_factory=list)
    # Raw live-page size (bots included), kept off the wire: a full page is what makes an
    # oldest-event-inside-the-week mean the rest of the week may be missing, not just quiet.
    _raw_event_count: int = PrivateAttr(default=0)


class FailedRunsInput(BaseModel):
    token: SecretStr | None = None
    limit: int = Field(default=20, ge=1, le=100)


class FailedRunSummary(BaseModel):
    repo: str
    workflow_name: str
    branch: str
    run_id: int
    started_at: datetime
    duration_seconds: int | None
    url: str
    actor: str
    consecutive_failures: int


class FailedRunsResponse(BaseModel):
    org: str
    runs: list[FailedRunSummary]
    # Repositories whose runs could not be read (a rate limit, or a token without Actions read), and whether
    # the org has more repositories than the feed reads. Either makes an empty list weak evidence (#2519).
    repos_failed: int = 0
    repos_truncated: bool = False


class ReleaseTimelineInput(BaseModel):
    token: SecretStr | None = None
    days: int = Field(default=90, ge=1, le=365)


class ReleaseSummary(BaseModel):
    repo: str
    tag_name: str
    name: str
    published_at: datetime
    is_prerelease: bool
    body_preview: str
    url: str


class ReleaseTimelineResponse(BaseModel):
    org: str
    releases: list[ReleaseSummary]
    # As in FailedRunsResponse: an empty list is not "no releases" when repositories could not be read (#2519).
    repos_failed: int = 0
    repos_truncated: bool = False


class ActivitySummaryEntry(BaseModel):
    repo: str
    event_type: str
    count: int


class ActivitySummaryResponse(BaseModel):
    org: str
    days: int
    # False for a legacy PAT-only org (no GitHub App installation -> repo_event_daily_counts
    # is never populated for its tenant) -- totals is always [] in that case, not an error,
    # since a dashboard polling this should degrade gracefully rather than treat it as a
    # failure. See src.routers.github's org_activity_summary docstring.
    connected: bool
    generated_at: datetime
    totals: list[ActivitySummaryEntry]
