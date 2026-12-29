from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field

Cadence = Literal["weekly", "monthly"]


class SkippedRecipient(BaseModel):
    email: str
    reason: str


class DigestSettings(BaseModel):
    enabled: bool | None  # the org's override; None = follows the instance
    effective: bool  # whether this org gets a digest at all
    cadence: Cadence | None
    instance_cadence: Literal["off", "weekly", "monthly"]
    # The admin's chosen recipients; None = every verified org admin.
    recipients: list[str] | None
    # Who would receive it right now (chosen or default, verified members only).
    resolved_recipients: list[str]
    # The addresses that may be chosen: the org's verified members.
    available_recipients: list[str]
    smtp_configured: bool
    # Health of the scheduled digest, from its audit rows (``digest.sent`` / ``digest.failed``).
    last_sent_at: datetime | None = None
    last_sent_recipients: int | None = None
    # A scheduled send has failed for every recipient since the last one went out.
    last_failed_at: datetime | None = None
    # When the next send becomes due (the instance schedule's day and hour, UTC); None when it is not scheduled or is due now.
    next_due_at: datetime | None = None
    due_now: bool = False
    # Chosen recipients that are left out of a send, and why (they are re-checked against the verified members).
    skipped_recipients: list[SkippedRecipient] = []


class DigestSettingsUpdate(BaseModel):
    """Only the fields sent change. ``enabled: null`` follows the instance again; ``recipients: null``
    goes back to every verified org admin."""

    enabled: bool | None = None
    recipients: list[EmailStr] | None = Field(default=None, min_length=1, max_length=25)


class DigestPreview(BaseModel):
    subject: str
    body: str
    # No scan has run yet: the digest would not be sent.
    empty: bool


class DigestTestResult(BaseModel):
    sent_to: str


class DigestSendResult(BaseModel):
    sent_to: list[str]
    failed: list[str]
