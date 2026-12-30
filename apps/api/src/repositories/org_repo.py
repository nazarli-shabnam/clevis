import logging

from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.db import ActivitySyncCursor, GitHubInstallation, Invitation, NotificationDestination, Org, OrgMembershipSyncCursor, SavedToken, ScanResult, set_session_tenant, tenant_write
from src.repositories import (
    audit_repo, automation_settings_repo, notification_repo, notification_snooze_repo, security_alert_repo, tenant_repo,
)

logger = logging.getLogger(__name__)


class OrgIdentityMismatch(Exception):
    """A login matches an existing Org whose stored github_org_id is a different GitHub org: the
    login was deleted/renamed away and claimed by someone else."""


def ensure_tenant_linked(db: Session, org: Org) -> Org:
    if org.tenant_id is not None:
        return org
    tenant = tenant_repo.get_or_create_org_tenant(db, org.id)
    # RLS WITH CHECK requires tenant_id = app.tenant_id, which no caller could have set for a
    # brand-new tenant. SET LOCAL (not plain SET) so no tenant context leaks past this commit.
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant.id)}"))
    org.tenant_id = tenant.id
    db.commit()
    db.refresh(org)
    return org


def get_by_login(db: Session, github_login: str) -> Org | None:
    return db.query(Org).filter(Org.github_login == github_login).first()


def get_by_login_ci(db: Session, github_login: str) -> Org | None:
    # Case-insensitive: callers pass arbitrary user-typed logins, and a casing variant of a
    # connected org must still resolve to it rather than fall through to personal resolution.
    return db.query(Org).filter(func.lower(Org.github_login) == github_login.lower()).first()


def get_by_id(db: Session, org_id: int) -> Org | None:
    return db.query(Org).filter(Org.id == org_id).first()


def get_by_org_id(db: Session, github_org_id: int) -> Org | None:
    return db.query(Org).filter(Org.github_org_id == github_org_id).first()


def _refuse_other_orgs_row(org: Org, github_login: str, github_org_id: int | None) -> None:
    if github_org_id is not None and org.github_org_id is not None and org.github_org_id != github_org_id:
        # Reusing the row would hand the old org's tenant (members, events, alerts, scans) to
        # whoever GitHub now reports as admin of this login.
        logger.warning(
            "refusing to reuse org %r (id %d): login now belongs to GitHub org id %d",
            github_login, org.id, github_org_id,
        )
        raise OrgIdentityMismatch(github_login)


def _apply_rename(db: Session, org: Org, new_login: str) -> None:
    """Move everything keyed by the org's login string over to its new GitHub login, atomically.

    Installation lookups (token resolution) match ``account_login`` and scan history, export, digest
    and the public badge match ``scan_results.owner``, so leaving either on the old login orphans
    them after a rename. The sync cursors cache the login too, and the gap-heal and membership-reconcile
    sweeps resolve a token from it. The PAT saved for the org is keyed by login too (``saved_tokens.org``);
    for a PAT-only org it is the only token source. Automation opt-ins (``automation_repo_settings.repo``, ``owner/name``) follow too. Scans an org member ran from their personal tenant keep the old owner."""
    if org.tenant_id is not None:
        # These tables' RLS WITH CHECK needs app.tenant_id = the org's tenant. SET LOCAL so the
        # context ends with this commit (same pattern as ensure_tenant_linked).
        db.execute(text(f"SET LOCAL app.tenant_id = {int(org.tenant_id)}"))
    # Locked and re-read: a release or another rename may have committed since `org` was loaded, and the rows
    # to move are keyed by the login the org has now.
    db.refresh(org, with_for_update=True)
    old_login = org.github_login
    org.github_login = new_login
    if org.tenant_id is not None:
        db.query(GitHubInstallation).filter(GitHubInstallation.org_id == org.id).update(
            {GitHubInstallation.account_login: new_login, GitHubInstallation.token_ref: f"tok_{new_login}"},
            synchronize_session=False,
        )
        db.query(ScanResult).filter(
            ScanResult.tenant_id == org.tenant_id, func.lower(ScanResult.owner) == old_login.lower()
        ).update({ScanResult.owner: new_login}, synchronize_session=False)
        db.query(ActivitySyncCursor).filter(ActivitySyncCursor.tenant_id == org.tenant_id).update(
            {ActivitySyncCursor.account_login: new_login}, synchronize_session=False
        )
        db.query(OrgMembershipSyncCursor).filter(OrgMembershipSyncCursor.tenant_id == org.tenant_id).update(
            {OrgMembershipSyncCursor.org_login: new_login}, synchronize_session=False
        )
        automation_settings_repo.rename_owner(db, org.tenant_id, old_login, new_login)
        notification_snooze_repo.rename_owner(db, org.tenant_id, old_login, new_login)
        security_alert_repo.rename_owner(db, org.tenant_id, old_login, new_login)
        prefix = f"{old_login.lower()}/"
        notification_repo.rewrite_repo_globs(
            db, org.tenant_id, lambda e: f"{new_login}/{e[len(prefix):]}" if e.startswith(prefix) else None
        )
        # saved_tokens.org is unique. RLS hides other tenants' rows, so a pre-check could miss a token saved
        # under the new login; try the move in a savepoint and leave the old row if the name is taken.
        try:
            with db.begin_nested():
                db.query(SavedToken).filter(
                    SavedToken.tenant_id == org.tenant_id, func.lower(SavedToken.org) == old_login.lower()
                ).update({SavedToken.org: new_login}, synchronize_session=False)
        except IntegrityError:
            logger.warning("saved token for %r not moved: a token already exists under %r", old_login, new_login)
    db.commit()
    db.refresh(org)


def release_login(db: Session, org: Org) -> str | None:
    """Rename a stale org row so its login can be connected by the GitHub organization that now has it, and switch
    off what would keep publishing or sending from it. Everything keyed by the login moves with the row; nothing is
    deleted. Returns the placeholder login ("_" cannot occur in a GitHub login, so it never collides), or None,
    having changed nothing, when the row was renamed after `org` was loaded (the operator confirmed that login)."""
    confirmed = org.github_login
    org = ensure_tenant_linked(db, org)
    # The tenant context comes first: under RLS, FOR UPDATE finds no row without it.
    set_session_tenant(db, org.tenant_id)
    # Locked and re-read: a rename or a settings change may have committed while the operator was typing.
    db.refresh(org, with_for_update=True)
    old_login = org.github_login
    if old_login != confirmed:
        db.rollback()
        return None
    suffix = f"_released_{org.id}"
    released = old_login[: 39 - len(suffix)] + suffix  # 39: the longest owner the API and UI routes accept
    org.badge_enabled, org.digest_enabled, org.scheduled_scans = False, False, False
    org.pr_nudge_schedule, org.dependabot_triage_schedule, org.stale_cache_clear_schedule = False, False, False
    # An old "join <login>" link would still admit people to the old organization's data.
    db.query(Invitation).filter(Invitation.org_id == org.id, Invitation.status == "pending").update(
        {Invitation.status: "revoked"}, synchronize_session=False
    )
    db.query(NotificationDestination).filter(NotificationDestination.tenant_id == org.tenant_id).update(
        {NotificationDestination.enabled: False}, synchronize_session=False
    )
    audit_repo.write(
        db, actor="operator-cli", action="org.login_released", target=old_login,
        payload={"released_as": released, "github_org_id": org.github_org_id}, tenant_id=org.tenant_id, commit=False,
    )
    db.flush()
    _apply_rename(db, org, released)  # commits all of the above with the rename
    return released


def get_or_create(db: Session, github_login: str, github_org_id: int | None = None) -> Org:
    # Case-insensitive: GitHub logins are, and an exact-case lookup would miss a casing variant of a
    # connected org and insert a duplicate instead of reaching the identity check below.
    org = get_by_login_ci(db, github_login)
    if org is not None:
        _refuse_other_orgs_row(org, github_login, github_org_id)
        org = ensure_tenant_linked(db, org)
        if github_org_id is not None and org.github_org_id is None:
            with tenant_write(db, org.tenant_id):
                org.github_org_id = github_org_id
                db.commit()
            db.refresh(org)
        return org

    if github_org_id is not None:
        # The org may have been renamed on GitHub; github_org_id is the stable identity, so
        # update the login in place.
        org = get_by_org_id(db, github_org_id)
        if org is not None:
            if org.github_login != github_login:
                org = ensure_tenant_linked(db, org)
                _apply_rename(db, org, github_login)
            return ensure_tenant_linked(db, org)

    org = Org(github_login=github_login, github_org_id=github_org_id)
    db.add(org)
    try:
        db.commit()
    except IntegrityError:
        # Lost a race with a concurrent insert of the same github_login or github_org_id.
        db.rollback()
        org = get_by_login_ci(db, github_login)
        if org is not None:
            _refuse_other_orgs_row(org, github_login, github_org_id)
        elif github_org_id is not None:
            org = get_by_org_id(db, github_org_id)
        if org is None:
            raise
        return ensure_tenant_linked(db, org)
    db.refresh(org)
    return ensure_tenant_linked(db, org)
