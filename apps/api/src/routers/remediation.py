"""Apply the fix for a failing security check ("Fix this").

Personal-scoped (``/me/...``); token resolution goes through
``resolve_owner_token(min_role="admin")`` since this writes to GitHub. Requires write
scopes Clevis doesn't request by default (``administration:write``,
``dependabot_alerts:write``) -- a 403 is surfaced as a 400 with a grant hint.
"""

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, SecretStr
from sqlalchemy.orm import Session

from src.core.path_params import Owner, Repo
from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rbac import audit_write_tenant
from src.repositories import audit_repo
from src.services import check_remediation, check_remediation_bulk
from src.services.github_client import GitHubClient
from src.services.token_resolution import (
    InsufficientOrgRole,
    NoGitHubTokenAvailable,
    pick_client_token,
    resolve_owner_token,
)

router = APIRouter()


class RemediateRequest(BaseModel):
    token: SecretStr | None = None


class RemediateResponse(BaseModel):
    check_id: str
    repo: str
    remediated: bool = True
    # Why nothing was written, when the repository already complies with the check.
    detail: str = ""


@router.post(
    "/me/repos/{owner}/{repo}/security/checks/{check_id}/remediate",
    response_model=RemediateResponse,
)
def remediate_check(
    owner: Owner,
    repo: Repo,
    check_id: str,
    body: RemediateRequest,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
) -> RemediateResponse:
    if check_id not in check_remediation.supported_check_ids():
        raise HTTPException(status_code=404, detail=f"No automated fix for check {check_id!r}")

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
    # Record the attempt before it reaches GitHub, so a rejected write is still audited.
    audit_repo.write(
        db,
        user.email,
        "security.remediate",
        f"{owner}/{repo}",
        {"check_id": check_id},
        tenant_id=tenant_id,
    )

    client = GitHubClient(token)
    try:
        # The same decision the bulk preview makes: a scan can be older than a change made on GitHub, so a
        # repo that already complies must not get its branch protection rewritten (or a 409 about rules the
        # fix would not touch).
        needed, detail = check_remediation_bulk.needs_change(client, check_id, owner, repo)
        if not needed:
            return RemediateResponse(check_id=check_id, repo=repo, remediated=False, detail=detail)
        check_remediation.remediate(client, check_id, owner, repo)
    except check_remediation.RemediationNotSupported:
        raise HTTPException(status_code=404, detail=f"No automated fix for check {check_id!r}")
    except check_remediation.RemediationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            raise HTTPException(
                status_code=400,
                detail=(
                    "GitHub rejected the change (403). The connected GitHub App (or token) "
                    "needs write access for this fix — grant it the 'Administration' and "
                    "'Dependabot alerts' permissions and re-approve. See docs/self-hosting.md."
                ),
            ) from exc
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail="GitHub API unreachable") from exc

    return RemediateResponse(check_id=check_id, repo=repo)
