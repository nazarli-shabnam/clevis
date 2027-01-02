"""Stale-PR / stale-review nudge endpoints, personal- and org-scoped. POST (writes to
GitHub); token resolved via resolve_owner_token/resolve_org_token, audit row written
before the GitHub call. Requires ``pull_requests: write`` on the App / PAT.
"""

import logging

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, SecretStr
from sqlalchemy.orm import Session

from src.core.path_params import Owner, Repo
from src.core.app_config import get_config
from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rbac import (
    OrgContext,
    assert_owner_matches_org,
    audit_write_tenant,
    require_org_role,
)
from src.repositories import audit_repo
from src.services import notifications, pr_nudge
from src.services.github_client import GitHubClient, github_error as _github_error, rate_limit_message
from src.services.token_resolution import (
    InsufficientOrgRole,
    NoGitHubTokenAvailable,
    pick_client_token,
    resolve_org_token,
    resolve_owner_token,
)

router = APIRouter()


class NudgeRequest(BaseModel):
    token: SecretStr | None = None
    # Preview: report the PRs a real run would act on without posting or notifying anyone.
    dry_run: bool = False
    # Real run only: act on just these PR numbers (the ones a preview listed), never on others.
    only_prs: list[int] | None = None


class NudgeItem(BaseModel):
    number: int
    title: str
    action: str


class NudgeResponse(BaseModel):
    mode: str
    stale_days: int
    dry_run: bool = False
    results: list[NudgeItem]


def _settings() -> tuple[int, str]:
    mode = get_config(pr_nudge.MODE_KEY, pr_nudge.DEFAULT_MODE)
    if mode not in pr_nudge.MODES:
        mode = pr_nudge.DEFAULT_MODE
    return pr_nudge.configured_stale_days(), mode


def _run(
    client: GitHubClient, owner: str, repo: str, dry_run: bool = False, only_prs: list[int] | None = None
) -> NudgeResponse:
    stale_days, mode = _settings()
    try:
        results = pr_nudge.run_nudge_sweep(
            client, owner, repo, stale_days=stale_days, mode=mode, dry_run=dry_run,
            only_prs=None if only_prs is None else frozenset(only_prs),
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            raise HTTPException(
                status_code=400,
                detail=rate_limit_message(exc.response) or (
                    "GitHub rejected the nudge (403). Clevis's GitHub App (or token) needs "
                    "the 'Pull requests' permission at Read and write. See docs/self-hosting.md."
                ),
            ) from exc
        raise _github_error(exc) from exc
    except httpx.RequestError as exc:
        raise _github_error(exc) from exc

    return NudgeResponse(
        mode=mode,
        stale_days=stale_days,
        dry_run=dry_run,
        results=[NudgeItem(number=r.number, title=r.title, action=r.action) for r in results],
    )


def _run_audited(
    db: Session, user: UserOut, client: GitHubClient, owner: str, repo: str, tenant_id: int, dry_run: bool = False,
    only_prs: list[int] | None = None,
) -> NudgeResponse:
    """Run the sweep and write one audit row afterwards: what was actually posted on GitHub,
    or -- when the sweep failed before posting anything -- the attempt and its error. A dry run is
    audited as ``pr_nudge.preview`` (what it found) and never sends the stale-PR summary alert."""
    action = "pr_nudge.preview" if dry_run else "pr_nudge.sweep"
    try:
        resp = _run(client, owner, repo, dry_run, only_prs)
    except HTTPException as exc:
        stale_days, mode = _settings()
        payload = {"mode": mode, "stale_days": stale_days, "error": exc.detail}
        audit_repo.write(db, user.email, action, f"{owner}/{repo}", payload, tenant_id=tenant_id)
        raise
    acted = [
        r.model_dump() for r in resp.results if r.action in ("commented", "labeled", "error", "would-comment", "would-label")
    ]
    audit_repo.write(
        db, user.email, action, f"{owner}/{repo}",
        {"mode": resp.mode, "stale_days": resp.stale_days, "results": acted}, tenant_id=tenant_id,
    )
    if dry_run:
        return resp
    nudged = [r for r in acted if r["action"] in ("commented", "labeled")]
    try:
        notifications.notify_stale_prs(db, tenant_id, owner, repo, nudged, actor=user.email)
    except Exception:
        # Best-effort by contract: the nudges already happened and are audited.
        logging.getLogger(__name__).exception("stale PR summary alert failed for %s/%s", owner, repo)
    return resp


@router.post("/me/repos/{owner}/{repo}/pr-nudges", response_model=NudgeResponse)
def nudge_stale_prs(
    owner: Owner,
    repo: Repo,
    body: NudgeRequest,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
) -> NudgeResponse:
    try:
        token = resolve_owner_token(
            db, user_id=user.id, owner=owner,
            client_token=pick_client_token(body.token, x_github_token), min_role="admin",
        )
    except InsufficientOrgRole as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _run_audited(db, user, GitHubClient(token), owner, repo, audit_write_tenant(db, user.id, owner), body.dry_run, body.only_prs)


@router.post(
    "/orgs/{org_login}/repos/{owner}/{repo}/pr-nudges", response_model=NudgeResponse
)
def nudge_stale_prs_for_org(
    org_login: str,
    owner: Owner,
    repo: Repo,
    body: NudgeRequest,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
) -> NudgeResponse:
    assert_owner_matches_org(owner, ctx)
    try:
        token = resolve_org_token(
            db, org_id=ctx.org.id, account_login=owner,
            client_token=pick_client_token(body.token, x_github_token),
        )
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _run_audited(db, user, GitHubClient(token), owner, repo, ctx.org.tenant_id, body.dry_run, body.only_prs)
