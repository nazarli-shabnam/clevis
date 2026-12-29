import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.app_config import get_config
from src.core.db import Invitation, Membership, User, set_session_tenant
from src.repositories import tenant_repo

DEFAULT_LIFETIME_DAYS = 7
_LIFETIME_KEY = "invitation_lifetime_days"


def lifetime_days() -> int:
    """How long a new or reissued invitation stays valid: the instance's ``invitation_lifetime_days``, clamped to
    [1, 90] (the value is DB-editable and only the PUT route validates it), 7 when unset or malformed."""
    try:
        days = int(get_config(_LIFETIME_KEY, str(DEFAULT_LIFETIME_DAYS)))
    except ValueError:
        days = DEFAULT_LIFETIME_DAYS
    return min(90, max(1, days))


def _new_lifetime() -> tuple[datetime, datetime | None]:
    """``(expires_at, reminder_sent_at)`` of a new or reissued invitation, from one read of the lifetime. The marker
    is NULL (a reminder is owed), except that with a lifetime of one day or less the 24 h before expiry is the whole
    lifetime, so none is owed."""
    days = lifetime_days()
    now = datetime.now(timezone.utc)
    return now + timedelta(days=days), now if days <= 1 else None


class DuplicatePendingInvitation(Exception):
    """Raised by create() when an active pending invitation already exists for this (org, email).

    The partial unique index uq_invitations_org_email_pending makes the losing side of a
    concurrent double-insert fail."""

    def __init__(self, email: str):
        self.email = email
        super().__init__(f"A pending invitation already exists for {email} in this organization")


def _expire_lapsed(db: Session, org_id: int, email: str, exclude_id: int | None = None) -> None:
    """Expire lapsed 'pending' rows for this (org, email) so a re-invite isn't blocked.

    The partial unique index keys on status='pending', not on expiry. ``exclude_id`` spares the row
    being reissued: the bulk UPDATE doesn't sync the ORM object, so expiring it here would leave
    the session believing it is still 'pending' and the flush would skip writing its status."""
    query = db.query(Invitation).filter(
        Invitation.org_id == org_id,
        func.lower(Invitation.email) == email.lower(),
        Invitation.status == "pending",
        Invitation.expires_at <= datetime.now(timezone.utc),
    )
    if exclude_id is not None:
        query = query.filter(Invitation.id != exclude_id)
    query.update({Invitation.status: "expired"}, synchronize_session=False)


_ACCESS_VIA = {"github": "access via GitHub", "invite": "access via invitation", "pat": "access via a GitHub token"}


def existing_member_note(db: Session, tenant_id: int, email: str) -> str | None:
    """"already a member, role admin, access via GitHub" when ``email`` belongs to a verified user who already has
    access to the org, else None. An unverified account does not count: its address is unproven, and accepting an
    invitation requires a verified one anyway."""
    row = (
        db.query(Membership)
        .join(User, User.id == Membership.user_id)
        .filter(
            Membership.tenant_id == tenant_id,
            func.lower(User.email) == email.lower(),
            User.email_verified.is_(True),
        )
        .first()
    )
    if row is None:
        return None
    return f"already a member, role {row.role}, {_ACCESS_VIA.get(row.source, 'access via ' + row.source)}"


def create(
    db: Session, org_id: int, email: str, invited_by_user_id: int, *, role: str = "member", commit: bool = True
) -> Invitation:
    """commit=False flushes into the caller's transaction, so the invitation and its audit row
    commit (or roll back) together."""
    _expire_lapsed(db, org_id, email)
    tenant = tenant_repo.get_or_create_org_tenant(db, org_id, commit=commit)
    expires_at, reminder_sent_at = _new_lifetime()
    invitation = Invitation(
        org_id=org_id,
        email=email,
        token=secrets.token_urlsafe(32),
        status="pending",
        invited_by_user_id=invited_by_user_id,
        role=role,
        expires_at=expires_at,
        reminder_sent_at=reminder_sent_at,
        tenant_id=tenant.id,
    )
    db.add(invitation)
    try:
        db.flush()
        if commit:
            db.commit()
    except IntegrityError as exc:
        db.rollback()
        # Only a duplicate pending invite (the concurrent-insert race) becomes a 409; any other
        # IntegrityError must surface as itself.
        if get_pending_for_org_and_email(db, org_id=org_id, email=email) is None:
            raise
        raise DuplicatePendingInvitation(email) from exc
    db.refresh(invitation)
    return invitation


def reissue(db: Session, invitation: Invitation) -> Invitation:
    """Give an existing invitation a fresh token and a fresh lifetime, making it pending again.

    The old link stops working. An expired invitation coming back to life can collide with a live
    pending invite for the same address (partial unique index), which surfaces as
    DuplicatePendingInvitation; a lapsed one is expired first, as create() does. Flushes without
    committing: the caller commits the rotation together with its audit row."""
    _expire_lapsed(db, invitation.org_id, invitation.email, exclude_id=invitation.id)
    invitation.token = secrets.token_urlsafe(32)
    invitation.expires_at, invitation.reminder_sent_at = _new_lifetime()
    invitation.status = "pending"
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise DuplicatePendingInvitation(invitation.email) from exc
    db.refresh(invitation)
    return invitation


def set_tenant_by_token(db: Session, token: str) -> int | None:
    """Point the session at the tenant of the invitation with this token, without reading the invitation."""
    tenant_id = db.execute(text("SELECT invitation_tenant_by_token(:t)"), {"t": token}).scalar()
    if tenant_id is not None:
        set_session_tenant(db, tenant_id)
    return tenant_id


def get_by_token(db: Session, token: str, *, for_update: bool = False) -> Invitation | None:
    # Token holders (preview/accept) have no tenant context yet; under the non-owner clevis_api
    # role RLS would hide the row. Resolve its tenant via the narrow SECURITY DEFINER lookup
    # (migration 0047) and set it first. The token itself is the capability.
    if set_tenant_by_token(db, token) is None:
        return None
    query = db.query(Invitation).filter(Invitation.token == token)
    if for_update:
        # Serialises accept against revoke/regenerate: whoever locks second re-reads the new status.
        query = query.with_for_update()
    return query.first()


def get_by_id_and_org(
    db: Session, invitation_id: int, org_id: int, *, for_update: bool = False
) -> Invitation | None:
    query = db.query(Invitation).filter(Invitation.id == invitation_id, Invitation.org_id == org_id)
    if for_update:
        query = query.with_for_update()
    return query.first()


def list_for_org(db: Session, org_id: int) -> list[Invitation]:
    return db.query(Invitation).filter(Invitation.org_id == org_id).order_by(Invitation.created_at.desc()).all()


def get_pending_for_org_and_email(db: Session, org_id: int, email: str) -> Invitation | None:
    return (
        db.query(Invitation)
        .filter(
            Invitation.org_id == org_id,
            # Case-insensitive *exact* match: ilike() would treat `_`/`%` in the address as wildcards.
            func.lower(Invitation.email) == email.lower(),
            Invitation.status == "pending",
            Invitation.expires_at > datetime.now(timezone.utc),
        )
        .first()
    )


def sender_still_valid(db: Session, tenant_id: int, user_id: int) -> bool:
    """An invitation carries its sender's authority, so it is only good while they are an admin of the org on an
    enabled account. Needs that tenant's RLS context."""
    return (
        db.query(Membership.id)
        .join(User, User.id == Membership.user_id)
        .filter(
            Membership.tenant_id == tenant_id,
            Membership.user_id == user_id,
            Membership.role == "admin",
            User.disabled_at.is_(None),
        )
        .first()
        is not None
    )


def list_usable_for_email(db: Session, email: str) -> list[Invitation]:
    """``list_pending_for_email`` minus invitations whose sender may no longer invite: the ones that may open a
    closed registration."""
    set_tenant = text("SELECT set_config('app.tenant_id', :tenant, true)")
    previous = db.execute(text("SELECT current_setting('app.tenant_id', true)")).scalar()
    usable = []
    for invitation in list_pending_for_email(db, email):
        db.execute(set_tenant, {"tenant": str(invitation.tenant_id)})  # memberships is tenant-isolated
        if sender_still_valid(db, invitation.tenant_id, invitation.invited_by_user_id):
            usable.append(invitation)
    db.execute(set_tenant, {"tenant": previous or ""})
    return usable


def list_pending_for_email(db: Session, email: str) -> list[Invitation]:
    """Pending, unexpired invitations for an address, across every org.

    Goes through a SECURITY DEFINER function (migration 0068): the lookup is cross-tenant by
    nature, and under the clevis_api role RLS on `invitations` would otherwise hide every row."""
    return (
        db.query(Invitation)
        .from_statement(text("SELECT * FROM pending_invitations_for_email(:email)"))
        .params(email=email)
        .all()
    )
