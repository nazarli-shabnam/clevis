import logging
from datetime import datetime, timezone

from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.db import ActivitySyncCursor, GitHubInstallation, ScanResult, set_session_tenant, tenant_write
from src.core.redis_client import get_redis_client
from src.repositories import audit_repo, tenant_repo
from src.services import webhook_requeue_sweep
from src.services.sweep_lock import INSTALLATION_REMOVED_MESSAGE

logger = logging.getLogger(__name__)

# pg_advisory_xact_lock(namespace, tenant_id): serializes installation writes for a tenant
# with the uninstall purge, so a new installation can't commit between the purge's
# "no installation left?" check and its deletes.
_TENANT_INSTALL_LOCK_NS = 727101


# webhook_deliveries.drop_reason of a row the uninstall purge dropped: never reprocessable (that would re-create
# events, alerts and collaborators for a disconnected tenant, #1324) and not listed as a loss.
INSTALLATION_REMOVED_DROP_REASON = "installation_removed"


def lock_tenant_installs(db: Session, tenant_id: int) -> None:
    """Serialise with the uninstall purge and install upserts for this tenant until the transaction ends."""
    _lock_tenant_installs(db, tenant_id)


def _lock_tenant_installs(db: Session, tenant_id: int) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :t)"), {"ns": _TENANT_INSTALL_LOCK_NS, "t": int(tenant_id)}
    )


def _resolve_tenant_id(db: Session, org_id: int | None, owner_user_id: int | None) -> int:
    if org_id is not None:
        return tenant_repo.get_or_create_org_tenant(db, org_id).id
    return tenant_repo.ensure_personal_tenant(db, owner_user_id).id


def upsert(
    db: Session,
    account_login: str,
    account_type: str,
    auth_mode: str,
    installation_id: int | None = None,
    org_id: int | None = None,
    owner_user_id: int | None = None,
) -> GitHubInstallation:
    if (org_id is None) == (owner_user_id is None):
        raise ValueError("Exactly one of org_id or owner_user_id must be set")

    # GitHub logins are case-insensitive, so a re-sync in another casing finds the existing row instead of
    # inserting a second one (the unique indexes are case-sensitive and would allow it).
    query = db.query(GitHubInstallation).filter(func.lower(GitHubInstallation.account_login) == account_login.lower())
    if org_id is not None:
        query = query.filter(GitHubInstallation.org_id == org_id)
    else:
        query = query.filter(GitHubInstallation.owner_user_id == owner_user_id)

    token_ref = f"tok_{account_login}"
    tenant_id = _resolve_tenant_id(db, org_id, owner_user_id)
    with tenant_write(db, tenant_id):
        _lock_tenant_installs(db, tenant_id)
        existing = query.first()
        if existing:
            existing.account_type = account_type
            existing.auth_mode = auth_mode
            if installation_id is not None:
                # A re-sync without an id (e.g. the org/personal sync routes) must not wipe the
                # one GitHub gave us -- token minting and webhook tenant resolution depend on it.
                existing.installation_id = installation_id
            existing.token_ref = f"tok_{existing.account_login}"  # the stored (canonical) casing, not the caller's
            existing.tenant_id = tenant_id
            db.commit()
            db.refresh(existing)
            return existing

        row = GitHubInstallation(
            account_login=account_login,
            account_type=account_type,
            installation_id=installation_id,
            auth_mode=auth_mode,
            token_ref=token_ref,
            org_id=org_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            # Lost a race with a concurrent sync (unique constraint); update the row it just inserted.
            db.rollback()
            db.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)})
            _lock_tenant_installs(db, tenant_id)
            existing = query.first()
            if existing is None:
                raise
            existing.account_type = account_type
            existing.auth_mode = auth_mode
            if installation_id is not None:
                # A re-sync without an id (e.g. the org/personal sync routes) must not wipe the
                # one GitHub gave us -- token minting and webhook tenant resolution depend on it.
                existing.installation_id = installation_id
            existing.token_ref = token_ref
            existing.tenant_id = tenant_id
            db.commit()
            db.refresh(existing)
            return existing
        db.refresh(row)
        return row


def rename_personal_account(db: Session, user_id: int, new_login: str, *, installation_id: int) -> None:
    """Follow a renamed personal GitHub account: the user's installation row(s) for ``installation_id``, the backfill
    cursor and the personal scan history, all of which are matched by login. The caller vouches that this
    installation belongs to the account now called ``new_login``. Commits."""
    tenant_id = tenant_repo.ensure_personal_tenant(db, user_id).id
    with tenant_write(db, tenant_id):
        _lock_tenant_installs(db, tenant_id)
        mine = db.query(GitHubInstallation).filter(
            GitHubInstallation.owner_user_id == user_id, GitHubInstallation.account_type == "User"
        )
        rows = mine.filter(GitHubInstallation.installation_id == installation_id).all()
        stale = [row for row in rows if row.account_login != new_login]
        if not stale:
            return
        old_logins = {row.account_login.lower() for row in stale}
        # A row already under the new name (a re-sync made it) stays; otherwise one stale row becomes it.
        current = mine.filter(GitHubInstallation.account_login == new_login).first()
        if current is None:
            current = stale.pop(0)
            current.account_login, current.token_ref = new_login, f"tok_{new_login}"
        elif current.installation_id is None:  # a sync without an id made it: keep what only the old row has
            current.installation_id, current.auth_mode = installation_id, stale[0].auth_mode
            current.granted_permissions = stale[0].granted_permissions
        for row in stale:
            db.delete(row)
        db.query(ActivitySyncCursor).filter(
            ActivitySyncCursor.tenant_id == tenant_id, func.lower(ActivitySyncCursor.account_login).in_(old_logins)
        ).update({ActivitySyncCursor.account_login: new_login}, synchronize_session=False)
        db.query(ScanResult).filter(
            ScanResult.tenant_id == tenant_id, func.lower(ScanResult.owner).in_(old_logins)
        ).update({ScanResult.owner: new_login}, synchronize_session=False)
        db.commit()


# Deliveries that arrived before the installation was synced (installation.created is a no-op) are adopted
# only while still recent: older ones are outside what the activity views would show anyway.
ORPHAN_DELIVERY_ADOPT_DAYS = 7


def adopt_orphan_deliveries(db: Session, installation_id: int, tenant_id: int) -> int:
    """Give still-queued ``webhook_deliveries`` that arrived for this installation before it was linked
    to a tenant that tenant, and put them on the stream so the consumer normalizes them like any other
    delivery. The requeue sweep can't be left to do that: it ignores ``queued`` rows older than its own
    age limit, which is shorter than ORPHAN_DELIVERY_ADOPT_DAYS.

    Takes the tenant lock first so it serializes with an uninstall that has deleted the row but not yet
    committed (the EXISTS below alone would still see the row and adopt)."""
    _lock_tenant_installs(db, tenant_id)
    adopted = db.execute(
        text(
            "UPDATE webhook_deliveries SET tenant_id = :tenant_id "
            "WHERE installation_id = :installation_id AND tenant_id IS NULL AND status = 'queued' "
            "AND received_at >= now() - make_interval(days => :days) "
            # An uninstall can commit between upsert() and this statement; adopting then would bind
            # deliveries to a tenant whose installation is already gone (and whose data was purged).
            "AND EXISTS (SELECT 1 FROM github_installations "
            "WHERE installation_id = :installation_id AND tenant_id = :tenant_id) "
            "RETURNING id, event_type"
        ),
        {"tenant_id": tenant_id, "installation_id": installation_id, "days": ORPHAN_DELIVERY_ADOPT_DAYS},
    ).fetchall()
    # Commit first: the consumer acks and forgets an entry whose row has no tenant_id yet.
    db.commit()
    _enqueue_adopted(db, tenant_id, sorted((row.id, row.event_type) for row in adopted))
    return len(adopted)


def _enqueue_adopted(db: Session, tenant_id: int, deliveries: list[tuple[int, str]]) -> None:
    """Best effort: connecting the installation must not fail because Redis is down."""
    pending = [d for d in deliveries if d[1] not in webhook_requeue_sweep.NOT_YET_NORMALIZED_EVENT_TYPES]
    for position, (row_id, event_type) in enumerate(pending):
        try:
            webhook_requeue_sweep.enqueue_delivery(get_redis_client(), row_id, event_type, tenant_id)
        except Exception:
            unsent = [d[0] for d in pending[position:]]
            logger.exception("could not enqueue %d adopted webhook deliveries of tenant %d", len(unsent), tenant_id)
            # The requeue sweep retries the recent ones. It would never look at the older ones, so hand
            # those back: the next sync of the installation adopts them again.
            db.execute(
                text(
                    "UPDATE webhook_deliveries SET tenant_id = NULL WHERE id = ANY(:ids) "
                    "AND tenant_id = :tenant_id AND status = 'queued' "
                    "AND received_at < now() - make_interval(hours => :hours)"
                ),
                {"ids": unsent, "tenant_id": tenant_id, "hours": webhook_requeue_sweep.MAX_AGE_HOURS},
            )
            db.commit()
            return


def create(
    db: Session,
    account_login: str,
    account_type: str,
    auth_mode: str,
    installation_id: int | None = None,
    org_id: int | None = None,
    owner_user_id: int | None = None,
) -> GitHubInstallation:
    row = upsert(
        db,
        account_login=account_login,
        account_type=account_type,
        auth_mode=auth_mode,
        installation_id=installation_id,
        org_id=org_id,
        owner_user_id=owner_user_id,
    )
    if row.installation_id is not None:
        adopt_orphan_deliveries(db, row.installation_id, row.tenant_id)
    return row


def get_for_org(db: Session, org_id: int, account_login: str) -> GitHubInstallation | None:
    # Case-insensitive: account_login is stored verbatim from GitHub, and the RBAC/ownership checks
    # elsewhere compare case-insensitively, so an exact match could miss a real installation.
    return (
        db.query(GitHubInstallation)
        .filter(
            GitHubInstallation.org_id == org_id,
            func.lower(GitHubInstallation.account_login) == account_login.lower(),
        )
        .first()
    )


def get_for_user(db: Session, owner_user_id: int, account_login: str) -> GitHubInstallation | None:
    return (
        db.query(GitHubInstallation)
        .filter(
            GitHubInstallation.owner_user_id == owner_user_id,
            func.lower(GitHubInstallation.account_login) == account_login.lower(),
        )
        .first()
    )


def get_by_installation_id_for_org(db: Session, org_id: int, installation_id: int) -> GitHubInstallation | None:
    """Lookup scoped to this org, so an org admin can't disconnect another tenant's installation by id."""
    return (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.org_id == org_id, GitHubInstallation.installation_id == installation_id)
        .first()
    )


def get_by_installation_id_for_user(db: Session, owner_user_id: int, installation_id: int) -> GitHubInstallation | None:
    """Same contract as get_by_installation_id_for_org, for personal-installation disconnect."""
    return (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.owner_user_id == owner_user_id, GitHubInstallation.installation_id == installation_id)
        .first()
    )


def list_for_org(db: Session, org_id: int) -> list[GitHubInstallation]:
    return (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.org_id == org_id)
        .order_by(GitHubInstallation.created_at.desc())
        .all()
    )


def list_for_user(db: Session, owner_user_id: int) -> list[GitHubInstallation]:
    return (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.owner_user_id == owner_user_id)
        .order_by(GitHubInstallation.created_at.desc())
        .all()
    )


def delete_by_installation_id(db: Session, installation_id: int) -> tuple[int, int | None]:
    """Remove every row referencing a GitHub installation_id (e.g. on uninstall).

    Returns (rows deleted, tenant_id of the first deleted row) for audit attribution. Called from
    the unauthenticated webhook receiver, so the tenant is resolved first via the SECURITY DEFINER
    resolve_installation_tenant_id() and set as session context; otherwise RLS hides every row."""
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is not None:
        set_session_tenant(db, tenant_id)
        # Lock first (same order as upsert()), then delete and purge in ONE transaction: if the purge
        # fails the row delete rolls back with it, so GitHub's redelivery re-resolves the tenant and
        # retries instead of finding nothing left to purge.
        _lock_tenant_installs(db, tenant_id)

    rows = db.query(GitHubInstallation).filter(GitHubInstallation.installation_id == installation_id).all()
    resolved_tenant_id = rows[0].tenant_id if rows else tenant_id
    count = db.query(GitHubInstallation).filter(GitHubInstallation.installation_id == installation_id).delete()
    if resolved_tenant_id is None:
        db.commit()
    else:
        purge_tenant_github_data_if_disconnected(db, resolved_tenant_id)  # commits
    return count, resolved_tenant_id


def purge_tenant_github_data_if_disconnected(db: Session, tenant_id: int) -> None:
    """Delete a tenant's GitHub-derived rows once its last installation is gone.

    The deletes run in the SECURITY DEFINER purge_tenant_github_data() (migration 0069): under the
    restricted clevis_api role several of these tables grant no DELETE. A failure there is not
    swallowed, so a purge that cannot run fails the webhook and GitHub redelivers it."""
    set_session_tenant(db, tenant_id)
    # Check-then-delete runs under the tenant lock upsert() also takes, in one transaction.
    _lock_tenant_installs(db, tenant_id)
    if db.query(GitHubInstallation).filter(GitHubInstallation.tenant_id == tenant_id).first() is None:
        # Deliveries still waiting (consumer backlog, or queue_failed rows for the sweep) would otherwise be
        # processed after the purge and re-create alerts, events and collaborators for the disconnected tenant
        # (#1324). 'dropped' makes the consumer skip them and the requeue sweep ignore them. This runs before the
        # purge so its row locks come first: the consumer locks the delivery row before writing, so a write in
        # flight commits before the purge deletes it, and a later one sees 'dropped'.
        db.execute(
            text(
                "UPDATE webhook_deliveries SET status = 'dropped', drop_reason = :reason, drop_error = :error "
                "WHERE tenant_id = :t AND status IN ('queued', 'queue_failed')"
            ),
            {
                "t": tenant_id,
                "reason": INSTALLATION_REMOVED_DROP_REASON,
                "error": "The GitHub App was uninstalled, so the delivery was not processed",
            },
        )
        # Queued jobs (including ones waiting out a retry backoff) would otherwise still be claimed and fail
        # against a connection that no longer exists. Fail them with a clear reason and drop the encrypted
        # token like the worker does for any finished job. A job already 'processing' is left to its worker.
        db.execute(
            text(
                "UPDATE jobs SET status = 'failed', result = :reason, payload = jobs_scrub_token(payload), "
                "updated_at = now() WHERE tenant_id = :t AND status = 'queued'"
            ),
            {"t": tenant_id, "reason": INSTALLATION_REMOVED_MESSAGE},
        )
        db.execute(text("SELECT purge_tenant_github_data(:t)"), {"t": tenant_id})
    db.commit()  # also releases the lock


def update_permissions(
    db: Session, *, installation_id: int, permissions: dict, synced_at: datetime | None = None
) -> tuple[int, bool]:
    """Record GitHub's installation `permissions` object on every row for `installation_id`.

    Returns `(rows_updated, changed)`: `rows_updated` is 0 if the installation isn't connected;
    `changed` lets the webhook handler skip a duplicate audit row on redelivery. `synced_at` is
    bumped either way. Resolves the tenant for RLS the same way as delete_by_installation_id.
    Updating an already-connected row is safe from the webhook; only creating rows would cross
    a trust boundary. `with_for_update()` keeps concurrent redeliveries from both seeing
    `changed=True`.
    """
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is not None:
        set_session_tenant(db, tenant_id)

    rows = (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.installation_id == installation_id)
        .with_for_update()
        .all()
    )
    stamp = synced_at or datetime.now(timezone.utc)
    changed = False
    for r in rows:
        if r.granted_permissions != permissions:
            changed = True
            # Only a real difference moves permissions_changed_at (what the notification feed dates the
            # "permission drift" item by); permissions_synced_at moves on every sync.
            r.permissions_changed_at = stamp
        r.granted_permissions = permissions
        r.permissions_synced_at = stamp
    count = len(rows)
    db.commit()
    return count, changed


def lock_installation(db: Session, installation_id: int) -> None:
    """Lock the installation's rows until commit, so two observations of its state are read and written in turn."""
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is None:
        return
    set_session_tenant(db, tenant_id)
    db.query(GitHubInstallation).filter(GitHubInstallation.installation_id == installation_id).with_for_update().all()


def set_suspended(
    db: Session, installation_id: int, suspended_at: datetime | None, *, actor: str, exact: bool = True
) -> int | None:
    """`exact` says `suspended_at` is GitHub's own timestamp, so a different one is a new suspension.

    Record that GitHub suspended (a time) or unsuspended (None) an installation, and audit it. Returns the tenant id
    when the state changed, else None (not connected, or a redelivery). Tenant resolved as in update_permissions."""
    tenant_id = db.execute(
        text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": installation_id}
    ).scalar()
    if tenant_id is None:
        return None
    set_session_tenant(db, tenant_id)
    rows = (
        db.query(GitHubInstallation)
        .filter(GitHubInstallation.installation_id == installation_id)
        .with_for_update()
        .populate_existing()  # a caller may hold a copy loaded before another transaction changed it
        .all()
    )
    changed = [
        r
        for r in rows
        if (r.suspended_at is None) != (suspended_at is None)
        or (exact and suspended_at is not None and r.suspended_at != suspended_at)
    ]
    if not changed:
        db.commit()  # release the row locks
        return None
    for r in changed:
        r.suspended_at = suspended_at
    audit_repo.write(
        db,
        actor=actor,
        action="installation.suspended" if suspended_at else "installation.unsuspended",
        target=changed[0].account_login,
        payload={"installation_id": installation_id},
        tenant_id=tenant_id,
        commit=False,
    )
    db.commit()
    return tenant_id
