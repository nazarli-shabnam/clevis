from datetime import datetime
from typing import Literal

from pydantic import BaseModel

NotificationKind = Literal[
    "critical_alert", "score_drop", "job_failed", "permission_drift", "waiver_expired", "waiver_expiring", "waiver_request", "below_target", "sla_breach",
    "api_token_expiring", "saved_token_health", "destination_paused",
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


class NotificationFeed(BaseModel):
    org: str
    items: list[NotificationItem]
    unread_count: int
    # None until the user first marks this org's notifications read.
    last_read_at: datetime | None = None
