from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

NotificationKind = Literal[
    "critical_alert", "score_drop", "job_failed", "permission_drift", "waiver_expired", "waiver_expiring", "waiver_request", "below_target", "sla_breach",
    "api_token_expiring", "saved_token_health", "automation_failed", "destination_paused", "repo_made_public",
    "app_access",
]


class NotificationItem(BaseModel):
    # Stable across requests (kind plus the source row), so the UI can key on it.
    id: str
    kind: NotificationKind
    at: datetime
    title: str
    detail: str = ""
    # App route to open for this item.
    href: str
    read: bool


class NotificationPreferences(BaseModel):
    """Kinds this user has hidden from the org's feed and unread count (empty = show everything)."""

    muted_kinds: list[NotificationKind] = []


class SnoozeIn(BaseModel):
    scope: Literal["kind", "repo"]
    # A notification kind, or "owner/repo".
    target: str = Field(min_length=1, max_length=200)
    days: int = Field(ge=1, le=90)


class SnoozeOut(BaseModel):
    scope: Literal["kind", "repo"]
    target: str
    until: datetime


class NotificationFeed(BaseModel):
    org: str
    items: list[NotificationItem]
    unread_count: int
    # None until the user first marks this org's notifications read.
    last_read_at: datetime | None = None
