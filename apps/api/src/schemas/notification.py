from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, StringConstraints, model_validator


EventName = Literal[
    "score_drop",
    "waiver_expired",
    "waiver_expiring",
    "waiver_requested",
    "new_critical_alert",
    "stale_pr_summary",
    "automation_failed",
    "sla_breach",
    "membership_changed",
    "repo_made_public",
    "app_access_lost",
]


Severity = Literal["low", "medium", "high", "critical"]

# Stripped before the length check, so a spaces-only name is blank (422), not an invisible label.
DestinationName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class DestinationCreate(BaseModel):
    kind: Literal["slack", "teams", "generic", "email"]
    name: DestinationName
    # The webhook URL for slack/teams/generic; not used by `email`.
    url: SecretStr | None = None
    # `email` only: where to send. Must be verified members of the org (checked by the route).
    recipients: list[EmailStr] | None = Field(default=None, max_length=10)
    # HMAC-SHA256 signing secret; only meaningful for `generic`.
    secret: SecretStr | None = None
    # At least one: a destination with no events is "Active" yet never fires.
    events: list[EventName] = Field(default=["score_drop"], min_length=1)
    min_score_drop: int = Field(default=10, ge=1, le=100)
    min_severity: Severity | None = None
    repo_glob: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def _shape_matches_kind(self):
        if self.kind == "email":
            if not self.recipients:
                raise ValueError("an email destination needs at least one recipient")
            if self.url is not None:
                raise ValueError("an email destination takes recipients, not a url")
        elif self.url is None:
            raise ValueError("url is required")
        return self


class DestinationUpdate(BaseModel):
    """Partial update: only the fields sent change. ``url``/``secret`` rotate the stored (encrypted) values;
    ``recipients`` replaces an email destination's list. ``kind`` is fixed at creation."""

    name: DestinationName | None = None
    enabled: bool | None = None
    events: list[EventName] | None = None
    # Deltas applied to the stored set, so concurrent admins' toggles don't overwrite each other.
    add_events: list[EventName] | None = None
    remove_events: list[EventName] | None = None
    min_score_drop: int | None = Field(default=None, ge=1, le=100)
    # Unlike the NOT NULL fields above, `null` here clears the filter (when the key is sent).
    min_severity: Severity | None = None
    repo_glob: str | None = Field(default=None, max_length=300)
    url: SecretStr | None = None
    recipients: list[EmailStr] | None = Field(default=None, min_length=1, max_length=10)
    secret: SecretStr | None = None
    # Explicit clear for a generic webhook's signing secret: `null` here means "not provided", so a
    # secret can't be removed by sending one.
    remove_secret: bool | None = None


class DestinationOut(BaseModel):
    """Never includes the URL or secret: a webhook URL is itself a credential."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    name: str
    events: list[str]
    min_score_drop: int
    min_severity: Severity | None = None
    repo_glob: str | None = None
    enabled: bool
    created_at: datetime
    signed: bool = False
    # Delivery health, set by the send path: None until the first attempt.
    last_status: Literal["ok", "failed", "paused"] | None = None
    last_error: str | None = None
    last_attempt_at: datetime | None = None
    consecutive_failures: int = 0
    # `email` destinations only (an admin-only endpoint): who receives it.
    recipients: list[str] | None = None


class TestSendResult(BaseModel):
    ok: bool
    detail: str


class AnnounceOpenAlertsResult(BaseModel):
    announced: int
    # More than the per-announcement cap are open; only the oldest `announced` were listed.
    truncated: bool = False
