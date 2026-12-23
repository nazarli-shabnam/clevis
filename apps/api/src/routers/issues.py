"""File a GitHub issue from a Clevis finding.

Personal-scoped (``/me/...``); token resolution goes through ``resolve_owner_token``
with ``min_role="admin"`` since this writes to GitHub. Requires ``Issues: write`` on the
installation or PAT -- a 403 surfaces as a 400 with a "needs Issues: write" hint.

A request that names the finding it files (``check_id``) is idempotent: the body carries a hidden
``<!-- clevis:finding=<check_id>:<repo> -->`` marker, and an open issue already carrying it is returned
(``existing: true``) instead of filing a duplicate (#1601).
"""

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.orm import Session

from src.core.path_params import Owner, Repo
from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rbac import audit_write_tenant
from src.repositories import audit_repo
from src.services.github_client import GitHubClient, github_error as _github_error
from src.services.token_resolution import (
    InsufficientOrgRole,
    NoGitHubTokenAvailable,
    pick_client_token,
    resolve_owner_token,
)

router = APIRouter()


# How many open items (pull requests count: the list endpoint returns both) are read looking for the marker:
# newest first, so a duplicate of something filed recently is always found; an issue buried under more open ones than this is not, and a second one is filed.
_MAX_ISSUES_SCANNED = 300
_TRUSTED_AUTHORS = {"OWNER", "MEMBER", "COLLABORATOR"}


class CreateIssueRequest(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    body: str = Field(default="", max_length=65536)
    token: SecretStr | None = None
    # The check this issue is filed for. Present: the issue gets a hidden marker and is not filed twice.
    check_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,100}$")


class CreateIssueResponse(BaseModel):
    number: int
    html_url: str
    # True when an open issue for the same finding already existed and nothing was created.
    existing: bool = False


def finding_marker(check_id: str, repo: str) -> str:
    # GitHub repository names are case-insensitive, so `API` and `api` must produce the same marker.
    return f"<!-- clevis:finding={check_id}:{repo.lower()} -->"


@router.post("/me/repos/{owner}/{repo}/issues", response_model=CreateIssueResponse, status_code=201)
def create_issue(
    owner: Owner,
    repo: Repo,
    body: CreateIssueRequest,
    response: Response,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
) -> CreateIssueResponse:
    """Create a GitHub issue in ``{owner}/{repo}``. If ``owner`` is a connected Clevis org
    the caller must be an **admin** of it; the resolved token (installation or PAT) must
    carry ``Issues: write``. With ``check_id``, an open issue already filed for that finding in this repo is
    returned (200, ``existing: true``) instead of creating another (201)."""
    try:
        token = resolve_owner_token(
            db,
            user_id=user.id,
            owner=owner,
            client_token=pick_client_token(body.token, x_github_token),
            min_role="admin",
        )
    except InsufficientOrgRole as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    tenant_id = audit_write_tenant(db, user.id, owner)
    # Audit the attempt before it reaches GitHub, so a rejected write is still recorded.
    audit_repo.write(
        db, user.email, "issues.create", f"{owner}/{repo}", {"title": body.title, "check_id": body.check_id},
        tenant_id=tenant_id,
    )

    issue_body = body.body
    github = GitHubClient(token)
    try:
        if body.check_id:
            marker = finding_marker(body.check_id, repo)
            found = _find_open_issue(github, owner, repo, marker)
            if found is not None:
                audit_repo.write(
                    db, user.email, "issues.reused", f"{owner}/{repo}",
                    {"check_id": body.check_id, "number": found["number"]}, tenant_id=tenant_id,
                )
                response.status_code = 200
                return CreateIssueResponse(number=found["number"], html_url=found["html_url"], existing=True)
            issue_body = f"{body.body}\n\n{marker}" if body.body else marker
        created = github.request(
            "POST",
            f"/repos/{owner}/{repo}/issues",
            json={"title": body.title, "body": issue_body},
        )
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc

    return CreateIssueResponse(number=created["number"], html_url=created["html_url"])


def _find_open_issue(client: GitHubClient, owner: str, repo: str, marker: str) -> dict | None:
    """The newest open issue (not a pull request) whose body carries `marker`. The list endpoint is read-your-writes
    consistent, unlike search, so a retry right after a timeout still finds the issue the first attempt created."""

    def has_marker(issue: dict) -> bool:
        # The marker is predictable, so anyone who can open an issue could plant it. Only trust our own filings: the
        # App (a bot) or a PAT of someone who belongs to the repo. In doubt, a second issue is filed.
        trusted = (issue.get("user") or {}).get("type") == "Bot" or issue.get("author_association") in _TRUSTED_AUTHORS
        return "pull_request" not in issue and trusted and marker in (issue.get("body") or "")

    issues = client.request_paginated(
        f"/repos/{owner}/{repo}/issues",
        params={"state": "open", "sort": "created", "direction": "desc"},
        max_items=_MAX_ISSUES_SCANNED,
        stop_when=lambda page: any(has_marker(i) for i in page),
    )
    return next((i for i in issues if has_marker(i)), None)
