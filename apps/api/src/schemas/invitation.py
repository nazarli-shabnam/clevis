from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, EmailStr, Field, StringConstraints

InvitationStatus = Literal["pending", "accepted", "revoked", "expired"]


# "limited": not sent because the org is over its hourly cap on invitation emails, or a bulk request ran out of
# its delivery time before this one started. "unconfirmed": the send was still running when a bulk request had to
# answer, so it may yet go out. Either way the invitation and its link exist.
EmailStatus = Literal["sent", "failed", "limited", "unconfirmed"]


class MyInvitation(BaseModel):
    """A pending invitation addressed to the signed-in, email-verified caller. ``token`` is the accept capability
    (the same one the emailed link carries): safe to show only because the caller owns the mailbox."""

    org_login: str
    token: str
    expires_at: datetime


InvitationRole = Literal["member", "admin"]


class InvitationCreate(BaseModel):
    email: EmailStr
    # What accepting grants. An existing membership is never changed by accepting.
    role: InvitationRole = "member"
    # Opt in to emailing the link too (needs SMTP). Off by default: the link is always returned to copy.
    send_email: bool = False


MAX_BULK_INVITES = 50
# RFC 5321 caps an address at 254 characters, so a longer string can't be one. Rejecting it up front
# (the whole request 422s) keeps each rejected string we echo back in the response bounded.
MAX_EMAIL_LENGTH = 254


class InvitationBulkCreate(BaseModel):
    # Plain strings, not EmailStr: one malformed address must come back as an "invalid" result for
    # that address instead of failing the whole request with a 422.
    # Stripped before the length check, so padding around a valid address can't 422 the request.
    emails: list[
        Annotated[
            str,
            BeforeValidator(lambda v: v.strip() if isinstance(v, str) else v),
            StringConstraints(max_length=MAX_EMAIL_LENGTH),
        ]
    ] = Field(
        min_length=1, max_length=MAX_BULK_INVITES
    )
    send_email: bool = False
    role: InvitationRole = "member"


class InvitationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    org_id: int
    email: str
    status: InvitationStatus
    role: InvitationRole = "member"
    created_at: datetime
    accepted_at: datetime | None
    expires_at: datetime
    # Only the list sets it: a "revoked" invitation that the invitee turned down, not an admin.
    declined: bool = False


class InvitationCreateResponse(BaseModel):
    invitation: InvitationOut
    invite_link: str
    # None unless `send_email` was requested. "failed" still leaves a valid invitation and link.
    email_status: EmailStatus | None = None


class InvitationBulkItem(BaseModel):
    email: str
    status: Literal["created", "already_pending", "already_member", "invalid", "failed"]
    # For "already_member": who they already are ("already a member, role admin, access via GitHub").
    detail: str | None = None
    invitation: InvitationOut | None = None
    invite_link: str | None = None
    email_status: EmailStatus | None = None


class InvitationBulkResponse(BaseModel):
    results: list[InvitationBulkItem]


class InvitationPreview(BaseModel):
    org_login: str
    status: InvitationStatus
    # Masked ("a***@acme.com"), never the full address: this endpoint is unauthenticated and invite
    # links are shareable. Enough for someone signed in with the wrong account to notice before accepting.
    email: str


class InvitationAcceptResponse(BaseModel):
    org_login: str
    role: str
