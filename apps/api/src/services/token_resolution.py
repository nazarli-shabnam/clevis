"""Resolve a GitHub API token for a request, preferring a connected GitHub App
installation over a client-supplied personal access token.

If the target org/account has a `github_installations` row with an `installation_id`,
mint a short-lived installation token via `github_app.get_installation_token()`. Otherwise
fall back to whatever token the caller supplied (the legacy PAT path), and last to the PAT a workspace
admin saved in Settings for that login (`saved_tokens`), so the browser never has to fetch it. Raises
`NoGitHubTokenAvailable` when none is available.
"""

from __future__ import annotations

import logging
from typing import Literal

import httpx
from pydantic import SecretStr
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.db import GitHubInstallation, SavedToken, User, session_user_id
from src.core._crypto import decrypt_job_token
from src.repositories import installation_repo, org_repo, tenant_repo
from src.services import github_app, github_app_credentials

logger = logging.getLogger(__name__)

_ROLE_RANK = {"member": 0, "admin": 1}


def pick_client_token(body_token: SecretStr | None, header_token: str | None) -> str | None:
    """The GitHub token the caller supplied: the request body's field if it is set, else the
    ``X-GitHub-Token`` header. Body fields are ``SecretStr`` so the value never lands in a 422
    response or a log line; this is the one place that unwraps it."""
    return (body_token.get_secret_value() if body_token else None) or header_token


class NoGitHubTokenAvailable(RuntimeError):
    """Raised when no GitHub App installation and no client-supplied token are available."""


class InsufficientOrgRole(RuntimeError):
    """Raised when the caller is a member of the target org but below the role a
    privileged action requires (e.g. a "member" hitting a cache-clear/dispatch
    endpoint that needs "admin"). Callers must map this to 403, not fall back to a
    client-supplied token -- honoring one here would let a client-supplied PAT
    bypass the org-admin requirement (AGENTS.md: never bypass require_org_role
    ("admin") on privileged org actions)."""


def _from_installation(
    installation: GitHubInstallation | None, for_job: bool = False, for_scan: bool = False, read_only: bool = False
) -> str | None:
    if installation is None or installation.installation_id is None:
        return None
    # A scan only reads, so its token never needs more than read access; a caller whose work only reads (a
    # backfill job) asks for the same with read_only=True. Unknown granted permissions mean "do not narrow".
    narrowed = (
        github_app.read_only_permissions(installation.granted_permissions) if (read_only or for_scan) else None
    )
    # Passed only when there is something to narrow to, so every other mint is the call it always was.
    extra = {"read_only_permissions": narrowed} if narrowed else {}
    try:
        if for_job:
            return github_app.get_installation_token(
                installation.installation_id, github_app.JOB_TOKEN_MIN_TTL_SECONDS, **extra
            )
        if for_scan:
            return github_app.get_installation_token(
                installation.installation_id, github_app.SCAN_TOKEN_MIN_TTL_SECONDS, **extra
            )
        return github_app.get_installation_token(installation.installation_id, **extra)
    except github_app.GitHubAppNotConfigured:
        # Deployment-wide: the App isn't set up at all -- worth a log line since every
        # installation-backed request will hit this until an operator configures the App.
        logger.warning("GitHub App installation %s exists but the App is not configured", installation.installation_id)
        return None
    except (httpx.HTTPStatusError, httpx.RequestError):
        # The installation row is stale (App uninstalled/suspended, key rotated/revoked)
        # or GitHub's token-minting endpoint is briefly unreachable. Fall back to a
        # client-supplied token same as "no installation". `error`, not `warning`: this is
        # an active installation that just failed, degrading every request through it to
        # "paste a PAT" with only this log line as a signal.
        logger.error("Failed to mint an installation token for installation %s", installation.installation_id, exc_info=True)
        return None


def _saved_token(db: Session, account_login: str) -> str | None:
    """The PAT saved for `account_login` in Settings, but only for a workspace admin.

    Saving tokens is workspace-admin-only (`routers/tokens.py`), so the fallback keeps that
    boundary: it applies only when the request's session user (the `app.user_id` that `require_auth` set
    on this session) is a workspace admin. Anyone else, and the background sweeps, which have no session
    user, never get it. Not audited: nothing is revealed to the caller."""
    user_id = session_user_id(db)
    if user_id is None:
        return None
    if not db.query(User.is_workspace_admin).filter(User.id == user_id).scalar():
        return None
    # Exact key first (what the reveal endpoint uses); case-insensitive only if there is none.
    row = db.query(SavedToken).filter(SavedToken.org == account_login).first() or (
        db.query(SavedToken).filter(func.lower(SavedToken.org) == account_login.lower()).first()
    )
    if row is None:
        return None
    try:
        return decrypt_job_token(row.encrypted_token, settings.job_secret_key.get_secret_value())
    except Exception:
        # A token saved under a rotated JOB_SECRET_KEY: treat as absent rather than failing the request.
        logger.warning("Saved token for %s could not be decrypted", account_login)
        return None


def saved_token(db: Session, account_login: str) -> str | None:
    """Public form of _saved_token: the PAT saved for `account_login`, for a workspace-admin session user only."""
    return _saved_token(db, account_login)


def _github_app_configured() -> bool:
    return bool(github_app_credentials.app_id() and github_app_credentials.private_key())


def _caller_is_workspace_admin(db: Session) -> bool | None:
    """Whether the authenticated caller is a workspace admin; None outside an authenticated request.

    Saving a token is workspace-admin-only, and a saved token is only used for a workspace-admin caller, so
    anyone else is never told to add one.
    """
    user_id = session_user_id(db)
    if user_id is None:
        return None
    return bool(db.query(User.is_workspace_admin).filter(User.id == user_id).scalar())


# Named so callers that never use a saved token (scheduled runs) can drop it from the message.
SAVED_TOKEN_HINT = ", or add a personal access token in Settings"


def _no_token_error(
    account_login: str,
    installation_exists: bool,
    *,
    personal: bool,
    caller_is_workspace_admin: bool | None = None,
) -> NoGitHubTokenAvailable:
    if installation_exists:
        # Distinct from "never installed" -- the row is there, minting just failed (see
        # the error _from_installation already logged). "Install" would send the caller
        # down the wrong path when, per the DB, it's already installed.
        return NoGitHubTokenAvailable(
            f"A GitHub App installation exists for '{account_login}' but minting a token for it "
            "failed. The installation may need to be reinstalled, or the GitHub App may be "
            "misconfigured -- check server logs for details."
        )
    install_hint = "Install the GitHub App" if personal else "Install the GitHub App for this organization"
    if caller_is_workspace_admin is False:
        # Installing the App is not a workspace-admin action: a personal account's owner installs it themselves,
        # an organization needs one of its owners.
        remedy = (
            "Install the GitHub App for this personal account."
            if personal
            else "Ask an organization owner to install the GitHub App for this organization."
        )
        return NoGitHubTokenAvailable(
            f"No GitHub App installation found for '{account_login}' and no token was provided. {remedy}"
        )
    return NoGitHubTokenAvailable(
        f"No GitHub App installation found for '{account_login}' and no token was provided. "
        f"{install_hint}{SAVED_TOKEN_HINT}."
    )


def resolve_org_token(
    db: Session,
    *,
    org_id: int,
    account_login: str,
    client_token: str | None,
    allow_client_token: bool = True,
    for_job: bool = False,
    for_scan: bool = False,
    read_only: bool = False,
) -> str:
    """Installation token first; else the caller's own token.

    `read_only=True` is for work that only reads from GitHub (a backfill job): the installation token is
    limited to read access (see github_app.read_only_permissions). Scans get that automatically.

    `for_job=True` is for a token that will be stored in a background job payload: an installation
    token is then guaranteed enough remaining lifetime to outlast the worker's retries. `for_scan=True`
    does the same for a security scan, which uses one token for minutes (see SCAN_TOKEN_MIN_TTL_SECONDS).

    `allow_client_token=False` refuses that fallback with InsufficientOrgRole (callers map it to 403)
    instead of silently using a token the caller isn't trusted to supply: a client token is attacker-
    chosen input, so for an action whose result is stored and shown org-wide (a scan) only admins may
    supply one. An installation token is never affected by this flag."""
    installation = (
        installation_repo.get_for_org(db, org_id=org_id, account_login=account_login)
        if _github_app_configured()
        else None
    )
    token = _from_installation(installation, for_job, for_scan, read_only)
    if token:
        return token
    if client_token:
        if not allow_client_token:
            raise InsufficientOrgRole(
                f"Only admins of '{account_login}' can supply their own GitHub token for this action. "
                "Connect the GitHub App for the organization, or ask an admin."
            )
        return client_token
    # Same trust as a pasted token: refuse it where a client token is refused.
    if allow_client_token and (saved := _saved_token(db, account_login)):
        return saved
    raise _no_token_error(
        account_login,
        installation is not None,
        personal=False,
        caller_is_workspace_admin=_caller_is_workspace_admin(db),
    )


def resolve_personal_token(
    db: Session,
    *,
    owner_user_id: int,
    account_login: str,
    client_token: str | None,
    for_job: bool = False,
    for_scan: bool = False,
    read_only: bool = False,
) -> str:
    installation = (
        installation_repo.get_for_user(db, owner_user_id=owner_user_id, account_login=account_login)
        if _github_app_configured()
        else None
    )
    token = _from_installation(installation, for_job, for_scan, read_only)
    if token:
        return token
    if client_token:
        return client_token
    if saved := _saved_token(db, account_login):
        return saved
    raise _no_token_error(
        account_login,
        installation is not None,
        personal=True,
        caller_is_workspace_admin=_caller_is_workspace_admin(db),
    )


def check_owner_role(db: Session, *, user_id: int, owner: str, min_role: Literal["member", "admin"]) -> None:
    """Raise InsufficientOrgRole if `owner` is a Clevis org the caller has a membership
    row in with a role below `min_role`. No-op otherwise -- `owner` isn't a Clevis org,
    or the caller has sufficient role, or the caller has no membership row at all
    (bring-your-own-token territory, same as resolve_owner_token's fallthrough).

    Split out of resolve_owner_token so a caller that needs the role gate enforced but
    doesn't need a token yet (e.g. a dry-run action that makes no GitHub call) doesn't
    have to also satisfy token resolution just to pass the check.
    """
    org = org_repo.get_by_login_ci(db, owner)
    if org is None:
        return
    org = org_repo.ensure_tenant_linked(db, org)
    membership = tenant_repo.get_membership(db, org.tenant_id, user_id)
    if membership is not None and _ROLE_RANK.get(membership.role, -1) < _ROLE_RANK[min_role]:
        raise InsufficientOrgRole(f"'{min_role}' access to '{owner}' is required for this action.")


def resolve_owner_token(
    db: Session,
    *,
    user_id: int,
    owner: str,
    client_token: str | None,
    min_role: Literal["member", "admin"] = "member",
    client_token_min_role: Literal["member", "admin"] = "member",
    for_scan: bool = False,
) -> str:
    """Resolve a token for the "/me/*" endpoints, which accept an arbitrary `owner` (not
    necessarily the caller's own account). If `owner` is a Clevis org the caller has at
    least `min_role` in, prefer that org's installation over a personal-account one, since
    resolve_personal_token's owner_user_id-scoped lookup can never match an org install.

    Role-gated, not just "org exists": without this, any authenticated user could pull
    another org's GitHub data through a /me/* endpoint merely by typing its login,
    bypassing the require_org_role check its /orgs/{org_login}/... equivalent enforces.
    `min_role` defaults to "member"; privileged actions must pass "admin".

    If the caller has no membership row for `owner`, this falls through to
    resolve_personal_token (bring-your-own-token, no Clevis org relationship to bypass).
    But if a membership row exists below `min_role`, this raises InsufficientOrgRole
    rather than falling through -- honoring a client token there would let a "member"
    trigger an admin-only action just by pasting their own PAT.

    `client_token_min_role` is the role a caller needs to have their own token honored for a Clevis org
    they belong to (when no installation covers it); below it InsufficientOrgRole is raised. It does not
    restrict the action itself, only which token backs it.
    """
    check_owner_role(db, user_id=user_id, owner=owner, min_role=min_role)
    org = org_repo.get_by_login_ci(db, owner)
    if org is not None:
        org = org_repo.ensure_tenant_linked(db, org)
        membership = tenant_repo.get_membership(db, org.tenant_id, user_id)
        if membership is not None:
            return resolve_org_token(
                db,
                org_id=org.id,
                account_login=owner,
                client_token=client_token,
                allow_client_token=_ROLE_RANK.get(membership.role, -1) >= _ROLE_RANK[client_token_min_role],
                for_scan=for_scan,
            )
    return resolve_personal_token(
        db, owner_user_id=user_id, account_login=owner, client_token=client_token, for_scan=for_scan
    )
