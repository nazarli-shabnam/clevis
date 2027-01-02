"""Create the GitHub App from Clevis with GitHub's manifest flow (workspace admin only).

``GET  /github-app``                    where the App's credentials come from, and what an App needs
``POST /github-app/manifest``           the manifest and where to POST it (the browser submits it to GitHub)
``POST /github-app/manifest/preview``   exchange GitHub's one-time ``code`` and show which App it is
``POST /github-app/manifest/confirm``   store that App's credentials

Environment variables (``GITHUB_APP_*``) keep working and take precedence, so an instance that already has them is
told to remove them instead of silently ignoring the new App."""

import json
import logging
import secrets

import httpx
import jwt
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core._crypto import decrypt_job_token, encrypt_job_token
from src.core.auth import UserOut, require_workspace_admin
from src.core.config import settings
from src.core.db import GitHubAppCredentials, User, get_db
from src.repositories import audit_repo, tenant_repo
from src.routers.webhooks import SUBSCRIBED_EVENT_TYPES
from src.services import app_permissions, github_app, github_app_credentials, github_app_manifest, installation_health
from src.services.github_app_manifest import ManifestError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/github-app", tags=["github-app"])
_CREDENTIAL_KEYS = ("id", "slug", "client_id", "client_secret", "webhook_secret", "pem")


class AppStatus(BaseModel):
    source: str  # "env" | "database" | "none"
    configured: bool
    app_id: str | None = None
    slug: str | None = None
    # What an App needs, generated from the code: for an App registered by hand, set exactly these.
    permissions: dict[str, str]
    read_only_permissions: dict[str, str]
    events: list[str]
    # What the registered App itself lacks (None: not checked, see app_check_error). GitHub only offers an org
    # owner "Accept new permissions" for permissions the App requests, so the App's owner must add these first.
    app_missing_permissions: dict[str, str] | None = None
    app_owner_login: str | None = None
    app_owner_type: str | None = None
    app_check_error: str | None = None


class ManifestRequest(BaseModel):
    ui_origin: str = Field(min_length=1, max_length=300)
    organization: str | None = Field(default=None, max_length=39)
    read_only: bool = False
    name: str | None = Field(default=None, max_length=34)  # GitHub's App name limit
    replace: bool = False


class ManifestResponse(BaseModel):
    post_url: str
    manifest: dict
    state: str


class ConvertRequest(BaseModel):
    code: str = Field(min_length=1, max_length=200)
    state: str = Field(min_length=1, max_length=2000)


class ConvertResponse(BaseModel):
    """What the admin is asked to confirm. ``pending`` is the App's credentials encrypted with JOB_SECRET_KEY, so
    the browser can hand them back without being able to read them."""

    slug: str
    name: str | None = None
    owner_login: str | None = None
    # GitHub's "User" or "Organization": a private App can be installed only by its owner, so the success screen
    # must not tell someone who left the org field empty to install it on an organization (#2288).
    owner_type: str | None = None
    pending: str


class ConfirmRequest(BaseModel):
    pending: str = Field(min_length=1, max_length=20000)


class ConfirmResponse(BaseModel):
    slug: str
    app_id: str


def _refuse_if_env_supplies_the_app() -> None:
    if github_app_credentials.env_credentials_set():
        raise HTTPException(
            status_code=409,
            detail="The GitHub App's id or key is set through environment variables, which take precedence. "
            "Remove GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY first to use an App created from Settings.",
        )


@router.get("", response_model=AppStatus)
def app_status(_user: UserOut = Depends(require_workspace_admin)) -> AppStatus:
    status = AppStatus(
        source=github_app_credentials.source(),
        configured=github_app.credentials_configured(),
        app_id=github_app_credentials.app_id(),
        slug=github_app_credentials.slug(),
        permissions=app_permissions.manifest_permissions(False),
        read_only_permissions=app_permissions.manifest_permissions(True),
        events=sorted(SUBSCRIBED_EVENT_TYPES),
    )
    if status.configured:
        try:
            app = github_app.get_app()
        # TypeError: an encrypted PEM (jwt loads the key without a password).
        except (httpx.HTTPError, ValueError, TypeError, jwt.PyJWTError, github_app.GitHubAppNotConfigured) as exc:
            logger.warning("could not read the GitHub App's permissions from GitHub", exc_info=True)
            status.app_check_error = "Could not read the App's permissions from GitHub."
            if github_app.is_rejection(exc):
                github_app.mark_rejected()
                fix = (
                    "Replace or blank the GITHUB_APP_* environment variables and restart."
                    if status.source == "env"
                    else "Tick Replace the existing App below and create a new one."
                )
                status.app_check_error = f"GitHub rejected this App: it was deleted or its key was revoked. {fix}"
        else:
            granted = app.get("permissions")
            if isinstance(granted, dict):
                status.app_missing_permissions = app_permissions.app_permission_gaps(granted)
                status.slug = app.get("slug") or status.slug
                owner = app.get("owner") or {}
                status.app_owner_login = owner.get("login")
                status.app_owner_type = owner.get("type")
            else:
                status.app_check_error = "GitHub did not return the App's permissions."
    return status


class InstallationHealthOut(BaseModel):
    installation_id: int
    account_login: str
    account_type: str | None
    state: str  # ok | suspended | not_connected | gone_on_github
    suspended_at: str | None = None


@router.get("/installations", response_model=list[InstallationHealthOut])
def installations_health(
    db: Session = Depends(get_db), _user: UserOut = Depends(require_workspace_admin)
) -> list[InstallationHealthOut]:
    """The App's installations on GitHub next to the ones Clevis has stored, differences first: suspended by
    GitHub, installed but never connected in Clevis, and stored but no longer on GitHub (a missed uninstall)."""
    try:
        listed = github_app.list_installations()
    except github_app.GitHubAppNotConfigured:
        raise HTTPException(status_code=409, detail="The GitHub App is not configured.")
    except (httpx.HTTPError, ValueError, TypeError, jwt.PyJWTError):
        logger.warning("could not list the GitHub App's installations", exc_info=True)
        raise HTTPException(status_code=502, detail="Could not read the App's installations from GitHub.")
    return [InstallationHealthOut(**vars(h)) for h in installation_health.compare(listed, installation_health.stored_installations(db))]


@router.post("/manifest", response_model=ManifestResponse)
def create_manifest(
    body: ManifestRequest,
    response: Response,
    request: Request,
    user: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
) -> ManifestResponse:
    _refuse_if_env_supplies_the_app()
    if github_app_credentials.stored() is not None and not body.replace:
        raise HTTPException(
            status_code=409,
            detail="An App was already created from Settings. Creating another replaces it, and installations "
            "of the old App stop working. Confirm to replace it.",
        )
    try:
        ui_origin = github_app_manifest.check_ui_origin(body.ui_origin)
        api_base = str(request.base_url).rstrip("/")
        name = (body.name or "").strip() or f"Clevis {ui_origin.split('//', 1)[-1]}"[:34]
        manifest = github_app_manifest.build_manifest(
            ui_origin=ui_origin, api_base=api_base, name=name, read_only=body.read_only
        )
        db_user = db.get(User, user.id)
        state = github_app_manifest.sign_state(
            user_id=user.id, token_version=db_user.token_version if db_user else 0, replace=body.replace
        )
        post_url = github_app_manifest.post_url(body.organization or None, state)
        nonce = github_app_manifest.verify_state(
            state, user_id=user.id, token_version=db_user.token_version if db_user else 0
        )["nonce"]
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    response.set_cookie(
        key=_STATE_COOKIE, value=nonce, max_age=github_app_manifest.STATE_TTL_SECONDS, httponly=True,
        secure=settings.session_cookie_secure, samesite=settings.session_cookie_samesite, domain=settings.session_cookie_domain, path="/",
    )
    return ManifestResponse(post_url=post_url, manifest=manifest, state=state)


# Binds the setup ``state`` to the browser that started it, like the OAuth flow's nonce cookie.
_STATE_COOKIE = "clevis_app_setup"


def _check_state(db: Session, state: str, user: UserOut, browser_nonce: str | None) -> dict:
    db_user = db.get(User, user.id)
    claims = github_app_manifest.verify_state(
        state, user_id=user.id, token_version=db_user.token_version if db_user else 0
    )
    if not browser_nonce or not secrets.compare_digest(browser_nonce, claims["nonce"]):
        raise ManifestError("This setup was started in a different browser. Start again from Settings.")
    # Read from the table, not the few-seconds-old credentials cache.
    stored_at = db.query(GitHubAppCredentials.created_at).filter(GitHubAppCredentials.id == 1).scalar()
    if stored_at is not None:
        if stored_at.timestamp() > claims.get("at", claims["iat"]):
            raise ManifestError("An App was stored after this setup link was made. Start again from Settings.")
        if not claims.get("rep"):
            raise ManifestError("An App was already created from Settings; start again and confirm replacing it.")
    return claims


@router.post("/manifest/preview", response_model=ConvertResponse)
def convert_manifest(
    body: ConvertRequest,
    request: Request,
    user: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
) -> ConvertResponse:
    """Exchange GitHub's code. Stores nothing: the admin confirms the App shown first (``/manifest/confirm``)."""
    _refuse_if_env_supplies_the_app()
    try:
        _check_state(db, body.state, user, request.cookies.get(_STATE_COOKIE))
        data = github_app_manifest.convert_code(body.code)
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    owner = data.get("owner")
    pending = encrypt_job_token(
        json.dumps({"state": body.state, "app": {k: str(data[k]) for k in _CREDENTIAL_KEYS}}),
        settings.job_secret_key.get_secret_value(),
    )
    return ConvertResponse(
        slug=str(data["slug"]),
        name=data.get("name"),
        owner_login=owner.get("login") if isinstance(owner, dict) else None,
        owner_type=owner.get("type") if isinstance(owner, dict) else None,
        pending=pending,
    )


@router.post("/manifest/confirm", response_model=ConfirmResponse)
def confirm_manifest(
    body: ConfirmRequest,
    request: Request,
    response: Response,
    user: UserOut = Depends(require_workspace_admin),
    db: Session = Depends(get_db),
) -> ConfirmResponse:
    _refuse_if_env_supplies_the_app()
    try:
        held = json.loads(decrypt_job_token(body.pending, settings.job_secret_key.get_secret_value()))
        state, data = held["state"], held["app"]
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise HTTPException(status_code=422, detail="This setup has expired or is invalid. Start again from Settings.")
    try:
        # One conversion at a time, from this check through the commit below: otherwise two overlapping "first App"
        # confirmations both see no App, and the slower one silently overwrites the credentials of the first. A
        # transaction-level advisory lock (a row lock cannot cover a row that does not exist yet) is released by
        # that commit or by the rollback.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('github_app_credentials'))"))
        claims = _check_state(db, state, user, request.cookies.get(_STATE_COOKIE))
    except ManifestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        github_app_credentials.save(
            db,
            app_id=data["id"],
            slug=data["slug"],
            client_id=data["client_id"],
            client_secret=data["client_secret"],
            webhook_secret=data["webhook_secret"],
            private_key=data["pem"],
            created_by_user_id=user.id,
        )
        audit_repo.write(
            db,
            user.email,
            "github_app.created",
            data["slug"],
            {"app_id": data["id"], "replaced": bool(claims.get("rep"))},
            tenant_id=tenant_repo.ensure_personal_tenant(db, user.id, commit=False).id,
            commit=False,
        )
        db.commit()
    except Exception:
        db.rollback()
        github_app_credentials.clear_cache()
        logger.exception("could not store the GitHub App credentials")
        raise HTTPException(status_code=500, detail="GitHub created the App but its credentials could not be stored (GitHub shows them only once). "
            "Delete the App on GitHub and start again.",
        )
    github_app_credentials.clear_cache()
    github_app.clear_cache()
    response.delete_cookie(key=_STATE_COOKIE, domain=settings.session_cookie_domain, path="/")
    return ConfirmResponse(slug=data["slug"], app_id=data["id"])
