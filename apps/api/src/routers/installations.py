"""GitHub App installation router: connect/list/disconnect installations for orgs
(``/orgs/{org_login}/installations*``) and personal accounts (``/me/installations*``).

``sync`` bootstraps Org/OrgMembership rows via a live GitHub role check when the caller
isn't yet a known admin. ``DELETE`` uninstalls the App on GitHub's side, not just the
local row.
"""

import logging
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import Org, User, get_db
from src.core.path_params import RowId
from src.core.rate_limit import check_account_rate_limit
from src.core.rbac import OrgContext, require_org_role, resolve_org_role, set_tenant_session_context
from src.repositories import (
    audit_repo,
    installation_repo,
    org_membership_repo,
    org_repo,
    pending_installation_repo,
    tenant_repo,
)
from src.core.redis_client import get_redis_client
from src.routers.webhooks import _announce_access, disconnecting_key
from src.schemas.installation import (
    AutomationPermissionOut,
    BlockedFeatureOut,
    InstallationLookupOut,
    InstallationOut,
    PendingInstallationOut,
    SyncInstallationsInput,
    SyncInstallationsResponse,
)
from src.services import app_permissions, backfill_service, github_app
from src.services.token_resolution import NoGitHubTokenAvailable, resolve_org_token, resolve_personal_token

logger = logging.getLogger(__name__)

router = APIRouter()

# The install callback page makes one lookup per redirect; this leaves room for retries.
_LOOKUP_LIMIT_PER_MINUTE = 20


def _fetch_installation(installation_id: int) -> dict:
    """Look up an installation_id via the GitHub App's own credentials, mapping
    GitHub/transport errors to the HTTPException shape callers expect."""
    try:
        return github_app.get_installation(installation_id)
    except github_app.GitHubAppNotConfigured:
        raise HTTPException(
            status_code=503,
            detail="GitHub App is not configured; cannot verify installation_id",
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=422, detail=f"installation_id {installation_id} does not exist")
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="GitHub API unreachable")


_OTHER_ORG_LOGIN = (
    "This organization login is already connected to a different GitHub organization. The instance operator can "
    "free it with: python -m src.cli.release_org_login (see docs/self-hosting.md)."
)


def _verify_installation(installation_id: int | None, account_login: str, account_type: str) -> dict | None:
    """Confirm a client-supplied installation_id genuinely belongs to the claimed
    account before it's persisted as trusted data. Returns the GitHub installation
    object (so the caller can persist its `permissions` dict) or None if installation_id
    wasn't supplied — there's nothing to verify in that case."""
    if installation_id is None:
        return None
    installation = _fetch_installation(installation_id)

    account = installation.get("account") or {}
    actual_login = account.get("login", "")
    actual_type = account.get("type", "")
    if actual_login.lower() != account_login.lower() or actual_type != account_type:
        raise HTTPException(
            status_code=422,
            detail=(
                f"installation_id {installation_id} belongs to {actual_type} "
                f"'{actual_login}', not {account_type} '{account_login}'"
            ),
        )
    return installation


def _sync_suspension(db: Session, installation_id: int, installation: dict, actor: str) -> None:
    """Correct the recorded suspension from GitHub's own answer, so a missed webhook does not leave it wrong."""
    if "suspended_at" in installation:
        since = installation["suspended_at"]
        tenant_id = installation_repo.set_suspended(
            db, installation_id, datetime.fromisoformat(since) if since else None, actor=actor
        )
        # The webhook that follows will see no change, so announce it here or nobody does.
        if tenant_id is not None and since:
            by = (installation.get("suspended_by") or {}).get("login") or "someone on GitHub"
            _announce_access(tenant_id, "suspended", by)


def _capture_permissions_best_effort(db: Session, installation_id: int | None, installation: dict | None) -> None:
    """Opportunistically persist GitHub's `permissions` dict for a just-synced install.
    Best-effort: the install already succeeded and this is enrichment, so a failure here
    must not fail the response."""
    if installation_id is None or not isinstance(installation, dict):
        return
    permissions = installation.get("permissions")
    if not isinstance(permissions, dict):
        return
    try:
        _, changed = installation_repo.update_permissions(db, installation_id=installation_id, permissions=permissions)
        if changed:
            github_app.forget_installation_tokens(installation_id)
        _sync_suspension(db, installation_id, installation, "system:installation_sync")
    except Exception:
        db.rollback()
        logger.exception("failed to capture permissions for installation %s", installation_id)


def _enqueue_backfill_best_effort(db: Session, *, tenant_id: int, account_login: str, account_type: str, resolve_token) -> None:
    """Best-effort install-time activity backfill. Must never fail the install response
    itself -- the install already succeeded, and backfill is enrichment, not a
    precondition. `resolve_token` is a zero-arg callable so org/personal callers can each
    pass their own resolve_*_token call."""
    try:
        token = resolve_token()
        backfill_service.enqueue(db, tenant_id=tenant_id, account_login=account_login, account_type=account_type, token=token)
    except NoGitHubTokenAvailable as exc:
        logger.warning("skipping activity backfill for %s: %s", account_login, exc)
    except Exception:
        # A DB-level error here leaves the shared Session's transaction aborted -- roll it
        # back so the response this handler still has to build doesn't 500 on a poisoned session.
        db.rollback()
        logger.exception("failed to enqueue activity backfill for %s", account_login)


def _repository_selection(installation_id: int | None) -> str | None:
    """GitHub's ``repository_selection`` (``all``/``selected``) for one installation, or None when it
    cannot be read: the list must still load, and only callers that asked pay for the extra App call."""
    if installation_id is None:
        return None
    try:
        selection = _fetch_installation(installation_id).get("repository_selection")
    except (HTTPException, ValueError):
        return None
    return selection if selection in ("all", "selected") else None


def _to_installation_out(row, *, selection: str | None = None) -> InstallationOut:
    """Map a GitHubInstallation row to the API shape, computing which optional write
    automations are currently blocked by a missing permission."""
    # Only report blocked features once permissions have actually been observed -- a
    # never-checked row would otherwise show everything blocked; the UI shows "not yet
    # checked" off permissions_synced_at instead.
    blocked = (
        app_permissions.blocked_features(row.granted_permissions)
        if row.permissions_synced_at is not None
        else []
    )
    synced = row.permissions_synced_at is not None
    automations = [
        AutomationPermissionOut(
            feature=feature_id,
            label=spec.label,
            required=spec.permissions,
            description=spec.description,
            missing=app_permissions.missing_permissions(row.granted_permissions, spec.permissions) if synced else {},
        )
        for feature_id, spec in app_permissions.FEATURE_PERMISSIONS.items()
    ]
    return InstallationOut(
        id=row.id,
        account_login=row.account_login,
        account_type=row.account_type,
        installation_id=row.installation_id,
        created_at=row.created_at,
        permissions_synced_at=row.permissions_synced_at,
        suspended_at=row.suspended_at,
        repository_selection=selection,
        blocked_features=[
            BlockedFeatureOut(feature=b.feature, label=b.label, missing=b.missing) for b in blocked
        ],
        automations=automations,
    )


def _refresh_permissions(db: Session, installation_id: int):
    """Re-read the installation's permissions from GitHub and persist them. The caller has
    already confirmed the row belongs to the requester; returns the updated row."""
    installation = _fetch_installation(installation_id)
    _sync_suspension(db, installation_id, installation, "system:installation_sync")
    permissions = installation.get("permissions")
    if not isinstance(permissions, dict):
        raise HTTPException(status_code=502, detail="GitHub did not return installation permissions")
    _, changed = installation_repo.update_permissions(db, installation_id=installation_id, permissions=permissions)
    if changed:
        github_app.forget_installation_tokens(installation_id)


@router.get("/me/installations/lookup/{installation_id}", response_model=InstallationLookupOut)
def lookup_installation(
    installation_id: RowId,
    request: Request,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    # Any id is forwarded to GitHub with the App's own credentials, so cap how fast one user (or one
    # address, across accounts) can walk ids. Keys deliberately omit the id: the path-keyed
    # rate_limit() dependency would give every id its own bucket.
    check_account_rate_limit(f"installation-lookup:user:{user.id}", max_requests=_LOOKUP_LIMIT_PER_MINUTE)
    ip = request.client.host if request.client else "unknown"
    check_account_rate_limit(f"installation-lookup:ip:{ip}", max_requests=_LOOKUP_LIMIT_PER_MINUTE)
    db_user = db.query(User).filter(User.id == user.id).first()
    if not db_user or not db_user.github_login:
        # Both sync endpoints need a linked GitHub account, so there is nothing to look up without one.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Connecting an installation needs a GitHub account linked to yours. Link one in Settings > Profile.",
        )
    installation = _fetch_installation(installation_id)
    account = installation.get("account") or {}
    if not _caller_can_see_installation(db_user, installation_id, account):
        # The same answer as an id GitHub doesn't know, so the endpoint can't be used to learn which
        # account an arbitrary installation id belongs to.
        raise HTTPException(status_code=422, detail=f"installation_id {installation_id} does not exist")
    return {
        "account_login": account.get("login", ""),
        "account_type": account.get("type", ""),
    }


def _caller_can_see_installation(db_user: User, installation_id: int, account: dict) -> bool:
    """Whether the installation is on the caller's own GitHub account, or on an org the caller is a
    member of per GitHub (asked with the installation's own token, as sync's admin check is)."""
    if account.get("type") == "User":
        return db_user.github_user_id is not None and account.get("id") == db_user.github_user_id
    login = account.get("login")
    if account.get("type") != "Organization" or not isinstance(login, str) or not login:
        return False
    return _live_org_role(login, installation_id, db_user) is not None


@router.post(
    "/orgs/{org_login}/installations/{installation_id}/refresh-permissions", response_model=InstallationOut
)
def refresh_org_installation_permissions(
    installation_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    row = installation_repo.get_by_installation_id_for_org(db, org_id=ctx.org.id, installation_id=installation_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Installation not found for this organization")
    _refresh_permissions(db, installation_id)
    audit_repo.write(
        db,
        actor=user.email,
        action="installation.permissions_refreshed",
        target=ctx.org.github_login,
        payload={"installation_id": installation_id},
        tenant_id=ctx.org.tenant_id,
    )
    db.refresh(row)
    return _to_installation_out(row)


@router.get("/orgs/{org_login}/installations", response_model=list[InstallationOut])
def list_org_installations(
    # One live App call per installation, so only a caller that needs the coverage mode pays for it.
    selection: bool = Query(False),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
):
    rows = installation_repo.list_for_org(db, org_id=ctx.org.id)
    modes = [_repository_selection(r.installation_id) for r in rows] if selection else [None] * len(rows)
    return [_to_installation_out(r, selection=m) for r, m in zip(rows, modes)]


def _uninstall_on_github(installation_id: int) -> None:
    """Shared by both disconnect endpoints. Raises HTTPException on any failure that means
    the local row must NOT be deleted (GitHub App not configured, or a real GitHub API error
    other than 404) -- callers only proceed to delete the local row once this returns cleanly."""
    try:
        github_app.delete_installation(installation_id)
    except github_app.GitHubAppNotConfigured:
        raise HTTPException(status_code=503, detail="GitHub App is not configured; cannot disconnect")
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="GitHub API unreachable")


@router.delete("/orgs/{org_login}/installations/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_org_installation(
    installation_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    installation = installation_repo.get_by_installation_id_for_org(db, org_id=ctx.org.id, installation_id=installation_id)
    if installation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Installation not found for this organization")

    _mark_disconnecting(installation_id)
    try:
        _uninstall_on_github(installation_id)
    except HTTPException as exc:
        if exc.status_code != 502:  # GitHub said no: the App stays, so a later uninstall is news again
            _unmark_disconnecting(installation_id)
        raise

    # require_org_role already set tenant session context above -- delete_by_installation_id's
    # own resolve-then-set is for its other caller (the unauthenticated webhook receiver).
    count, tenant_id = installation_repo.delete_by_installation_id(db, installation_id)
    audit_repo.write(
        db,
        actor=user.email,
        action="installation.disconnected",
        target=ctx.org.github_login,
        payload={"installation_id": installation_id, "rows_deleted": count},
        tenant_id=tenant_id or ctx.org.tenant_id,  # None when the uninstall webhook removed the row first
    )


def _unmark_disconnecting(installation_id: int) -> None:
    try:
        get_redis_client().delete(disconnecting_key(installation_id))
    except Exception:
        logger.warning("could not clear the disconnect mark; it expires on its own", exc_info=True)


def _mark_disconnecting(installation_id: int) -> None:
    try:
        get_redis_client().set(disconnecting_key(installation_id), "1", ex=60)
    except Exception:
        logger.warning("could not mark the disconnect; the uninstall may be announced", exc_info=True)


def _live_org_role(org_login: str, installation_id: int, db_user: User) -> str | None:
    """The caller's current role in the org per GitHub, read with the installation's own token.
    The caller is identified by their immutable GitHub id: the stored login can be stale (renamed
    account) and the old name may now belong to someone else, so the name GitHub currently gives
    that id is what gets looked up. Only a user row without an id (never produced by GitHub sign-in)
    falls back to the stored login. Raises HTTPException when GitHub can't be asked."""
    try:
        installation_token = github_app.get_installation_token(installation_id)
        login = db_user.github_login
        if db_user.github_user_id is not None:
            login = github_app.get_user_login_by_id(installation_token, db_user.github_user_id)
        if not login:
            return None
        return github_app.get_org_membership_role(installation_token, org_login, login)
    except github_app.GitHubAppNotConfigured:
        raise HTTPException(status_code=503, detail="GitHub App is not configured")
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="GitHub API unreachable")


def _bootstrap_org_admin_from_installation(
    db: Session, db_user: User, org_login: str, installation_id: int, github_org_id: int
) -> Org:
    """No Clevis Org exists for org_login yet, or the caller isn't a known admin of it --
    live-verify the caller is actually a GitHub admin of this org right now, using the
    just-installed App's own installation token, then get-or-create the Org/OrgMembership
    rows. Raises HTTPException on any verification failure.

    Serialized per lower-cased org_login (logins are case-insensitive) via pg_advisory_xact_lock -- without it, two concurrent syncs
    for the same org_login could both pass the live-admin check before either commits, then
    race to attach to (or duplicate) the same Org row."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:org_login))"), {"org_login": org_login.lower()})
    role = _live_org_role(org_login, installation_id, db_user)
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You must be an admin of this GitHub organization to connect it",
        )
    try:
        org = org_repo.get_or_create(db, github_login=org_login, github_org_id=github_org_id)
    except org_repo.OrgIdentityMismatch:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_OTHER_ORG_LOGIN,
        )
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=db_user.id, role="admin")
    return org


@router.post("/orgs/{org_login}/installations/sync", response_model=SyncInstallationsResponse)
def sync_org_installation(
    org_login: str,
    payload: SyncInstallationsInput,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    if payload.account_login.lower() != org_login.lower():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="owner must match the org in the URL")

    # Reuses rbac.resolve_org_role -- the same non-raising resolution logic
    # require_org_role's dependency calls -- so this fast-path check can't drift from
    # what require_org_role considers a valid org admin.
    ctx: OrgContext | None = resolve_org_role(db, org_login, user.id, "admin")
    is_known_admin = ctx is not None
    org: Org | None = ctx.org if ctx is not None else org_repo.get_by_login_ci(db, org_login)

    # Only a caller who ISN'T already a confirmed local admin needs the extra checks below
    # -- resolved before any GitHub call so an unauthorized request fails fast.
    db_user: User | None = None
    if not is_known_admin:
        db_user = db.query(User).filter(User.id == user.id).first()
        if not db_user or not db_user.github_login:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Connecting an organization needs a GitHub account linked to yours. Link one in Settings > Profile "
                    "(\"Link GitHub account\"), or ask an admin of the organization to invite you instead."
                ),
            )
        if payload.installation_id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Org not found")

    installation = _verify_installation(payload.installation_id, payload.account_login, payload.account_type)

    reported_id = ((installation or {}).get("account") or {}).get("id")
    github_org_id = reported_id if isinstance(reported_id, int) and not isinstance(reported_id, bool) else None
    if installation is not None and github_org_id is None:
        # Without GitHub's id for the account the installation can't be tied to this org's identity.
        raise HTTPException(status_code=502, detail="GitHub did not report an id for this organization")
    if not is_known_admin:
        org = _bootstrap_org_admin_from_installation(db, db_user, org_login, payload.installation_id, github_org_id)
    elif github_org_id is not None and org.github_org_id is not None and org.github_org_id != github_org_id:
        # A known admin of the old tenant must not attach the installation of whoever holds this
        # login now; the bootstrap path enforces the same identity inside get_or_create.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_OTHER_ORG_LOGIN,
        )
    elif github_org_id is not None and org.github_org_id is None:
        # Legacy row from before ids were recorded. Bind the id GitHub verified for this login only when
        # the caller is live-verified as a GitHub admin of it; a stale local admin can still sync (as
        # before) but leaves the row unbound for the bootstrap path to claim.
        holder = org_repo.get_by_org_id(db, github_org_id)
        if holder is not None and holder.id != org.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This GitHub organization is already connected under a different login",
            )
        caller = db.query(User).filter(User.id == user.id).first()
        try:
            role = _live_org_role(org_login, payload.installation_id, caller) if caller else None
        except HTTPException:
            role = None
        if role == "admin":
            org.github_org_id = github_org_id

    # github_installations' org-scoped rows have no per-row user column, so the RLS
    # self-access clause (owner_user_id match) can't cover this write like it does for
    # personal installations -- set the real tenant context explicitly instead.
    set_tenant_session_context(db, org.tenant_id, user.id)
    row = installation_repo.create(
        db,
        account_login=org.github_login,  # the org's canonical login, not whatever casing the caller typed
        account_type=payload.account_type,
        auth_mode=payload.auth_mode,
        installation_id=payload.installation_id,
        org_id=org.id,
    )
    audit_repo.write(
        db,
        actor=user.email,
        action="installation.connected",
        target=org_login,
        payload={"account_type": payload.account_type, "installation_id": payload.installation_id},
        tenant_id=org.tenant_id,
    )
    _capture_permissions_best_effort(db, payload.installation_id, installation)
    _enqueue_backfill_best_effort(
        db,
        tenant_id=org.tenant_id,
        account_login=payload.account_login,
        account_type=payload.account_type,
        resolve_token=lambda: resolve_org_token(db, org_id=org.id, account_login=payload.account_login, client_token=None, for_job=True, read_only=True),
    )
    if payload.installation_id is not None:
        # Connected, so the notice (if any) is done. Best-effort: a stale notice is also filtered out on read.
        try:
            pending_installation_repo.delete_by_installation_id(db, payload.installation_id)
        except Exception:
            db.rollback()
            logger.warning("Could not clear the pending installation notice for %s", payload.installation_id, exc_info=True)
    return {"synced": True, "token_ref": row.token_ref}


@router.get("/me/pending-installations", response_model=list[PendingInstallationOut])
def list_pending_installations(user: UserOut = Depends(require_auth), db: Session = Depends(get_db)):
    """Organization installations GitHub announced that nobody has connected yet, where the caller is the person
    who approved it (and can connect it from Settings) or who asked for it. Only a notice: connecting still goes
    through ``POST /orgs/{org}/installations/sync``, which checks that the caller is a live GitHub admin of the
    org. Without a linked GitHub account there is nothing to match, so the list is empty."""
    me = db.query(User).filter(User.id == user.id).first()
    if me is None or me.github_user_id is None:
        return []
    out: list[PendingInstallationOut] = []
    for row in pending_installation_repo.list_for_github_user(db, me.github_user_id):
        # Connected since (by anyone): no longer pending, even if the row was not cleaned up.
        connected = db.execute(
            text("SELECT resolve_installation_tenant_id(:installation_id)"), {"installation_id": row.installation_id}
        ).scalar()
        if connected is not None:
            continue
        out.append(
            PendingInstallationOut(
                installation_id=row.installation_id,
                account_login=row.account_login,
                created_at=row.created_at,
                role="approver" if row.sender_github_id == me.github_user_id else "requester",
            )
        )
    return out


@router.get("/me/installations", response_model=list[InstallationOut])
def list_personal_installations(
    selection: bool = Query(False),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    rows = installation_repo.list_for_user(db, owner_user_id=user.id)
    modes = [_repository_selection(r.installation_id) for r in rows] if selection else [None] * len(rows)
    return [_to_installation_out(r, selection=m) for r, m in zip(rows, modes)]


@router.delete("/me/installations/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_personal_installation(
    installation_id: RowId,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    installation = installation_repo.get_by_installation_id_for_user(db, owner_user_id=user.id, installation_id=installation_id)
    if installation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Installation not found")

    _uninstall_on_github(installation_id)

    personal_tenant = tenant_repo.ensure_personal_tenant(db, user.id)
    set_tenant_session_context(db, personal_tenant.id, user.id)
    count, tenant_id = installation_repo.delete_by_installation_id(db, installation_id)
    audit_repo.write(
        db,
        actor=user.email,
        action="installation.disconnected.personal",
        target=installation.account_login,
        payload={"installation_id": installation_id, "rows_deleted": count},
        tenant_id=tenant_id,
    )


@router.post("/me/installations/{installation_id}/refresh-permissions", response_model=InstallationOut)
def refresh_personal_installation_permissions(
    installation_id: RowId,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    row = installation_repo.get_by_installation_id_for_user(db, owner_user_id=user.id, installation_id=installation_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Installation not found")
    personal_tenant = tenant_repo.ensure_personal_tenant(db, user.id)
    set_tenant_session_context(db, personal_tenant.id, user.id)
    _refresh_permissions(db, installation_id)
    audit_repo.write(
        db,
        actor=user.email,
        action="installation.permissions_refreshed.personal",
        target=row.account_login,
        payload={"installation_id": installation_id},
        tenant_id=personal_tenant.id,
    )
    db.refresh(row)
    return _to_installation_out(row)


@router.post("/me/installations/sync", response_model=SyncInstallationsResponse)
def sync_personal_installation(
    payload: SyncInstallationsInput,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    if payload.account_type != "User":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Personal installation sync only supports account_type User; use org sync for organizations",
        )
    db_user = db.query(User).filter(User.id == user.id).first()
    if not db_user or not db_user.github_login:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "A personal installation needs a GitHub account linked to yours. "
                "Link one in Settings > Profile (\"Link GitHub account\")."
            ),
        )
    installation = _verify_installation(payload.installation_id, payload.account_login, payload.account_type)
    if installation is not None:
        # Identity is the immutable GitHub id, not the login string: users.github_login is only
        # refreshed at sign-in, so a stale one could match whoever holds that name now.
        account_id = (installation.get("account") or {}).get("id")
        if db_user.github_user_id is None or account_id != db_user.github_user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This installation does not belong to your own GitHub account",
            )
    elif payload.account_login.lower() != db_user.github_login.lower():
        # Nothing was verified against GitHub, so the stored login is all there is to compare.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="account_login must match your own GitHub account",
        )
    # GitHub's canonical login from the verified installation, else the linked account's login.
    login = ((installation or {}).get("account") or {}).get("login") or db_user.github_login
    if installation is not None:
        # A re-sync after the account was renamed updates the row of this installation instead of adding one.
        installation_repo.rename_personal_account(db, user.id, login, installation_id=payload.installation_id)
    row = installation_repo.create(
        db,
        account_login=login,
        account_type=payload.account_type,
        auth_mode=payload.auth_mode,
        installation_id=payload.installation_id,
        owner_user_id=user.id,
    )
    personal_tenant = tenant_repo.ensure_personal_tenant(db, user.id)
    audit_repo.write(
        db,
        actor=user.email,
        action="installation.connected.personal",
        target=payload.account_login,
        payload={"account_type": payload.account_type, "installation_id": payload.installation_id},
        tenant_id=personal_tenant.id,
    )
    _capture_permissions_best_effort(db, payload.installation_id, installation)
    _enqueue_backfill_best_effort(
        db,
        tenant_id=personal_tenant.id,
        account_login=payload.account_login,
        account_type=payload.account_type,
        resolve_token=lambda: resolve_personal_token(
            db, owner_user_id=user.id, account_login=payload.account_login, client_token=None, for_job=True, read_only=True
        ),
    )
    return {"synced": True, "token_ref": row.token_ref}
