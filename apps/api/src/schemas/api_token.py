from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class ApiTokenCreate(BaseModel):
    # Stripped before the length check, so a spaces-only name is blank (422), not an invisible label.
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    # Omit for a token that never expires (only revocation ends it).
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiTokenOut(BaseModel):
    """Never includes the token itself, only its short prefix."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    prefix: str
    scope: str
    created_by: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    expires_at: datetime | None = None
    # The creator is known and is no longer a member of the org: the token still works unless revoked
    # (or the org auto-revokes, see ApiTokenPolicy).
    creator_left: bool = False


class ApiTokenCreated(ApiTokenOut):
    # Shown exactly once, at creation.
    token: str


class BadgeSettings(BaseModel):
    enabled: bool


class ApiTokenPolicy(BaseModel):
    # Revoke the tokens a member created when they are removed from the org (off by default).
    revoke_on_creator_leave: bool


class ScoreCheck(BaseModel):
    id: str
    title: str
    status: str
    # A waived check keeps its real status; these let a gate tell it was excluded from the score and counts.
    waived: bool = False
    scored: bool = True


class ScoreOut(BaseModel):
    """Machine-readable score: no per-check detail values, only id/title/status and whether the check is waived/scored."""

    org: str
    score: int | None
    total_checks: int
    failed_checks: int
    scanned_at: str | None = None
    # Whether this is a stored scan (True) rather than one run for this request, and how old it is, so a CI gate
    # can tell a fresh scan from a reused one. POST /scan reuses a scan under a minute old; GET /score always reads a stored one.
    reused: bool = False
    scan_age_seconds: int | None = None
    # What the score would be with no waivers applied, and the points they add. Both None when no check is waived,
    # so a CI gate or reviewer can see how much of the published score rests on accepted risk.
    score_without_waivers: int | None = None
    waivers_add: int | None = None
    # The score the org wants to stay at or above (set by an org admin), or None; lets a CI gate use it as its threshold.
    target_score: int | None = None
    checks: list[ScoreCheck]


class AlertCounts(BaseModel):
    open: int
    breaches: int
    sla_days: int | None


class AlertKindSummary(BaseModel):
    synced: bool
    severities: dict[str, AlertCounts] | None = Field(
        description="Open and overdue counts by severity, or null when listing coverage is incomplete."
    )


class AlertSummaryOut(BaseModel):
    org: str
    kinds: dict[str, AlertKindSummary]
