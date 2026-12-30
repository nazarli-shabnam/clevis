"""Bulk default-branch protection apply across an org's repos.

Org-admin only. dry_run=true returns a per-repo diff; dry_run=false applies it,
capturing per-repo failures so one inaccessible repo doesn't abort the rest. Requires
GitHub's ``Administration: Read and write`` permission. With ``?async=1`` the per-repo loop runs as a tracked
job (``202 {"job_id"}``, result via ``GET /jobs/{id}``); a whole-batch 403 then fails the job with the hint.
"""

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rbac import OrgContext, require_org_role
from src.repositories import audit_repo, automation_settings_repo
from src.services import api_job_runner, branch_protection_bulk
from src.services.github_client import GitHubClient
from src.services.token_resolution import NoGitHubTokenAvailable, pick_client_token, resolve_org_token

router = APIRouter()

_FEATURE = "branch_protection"
_PERMISSION_HINT = (
    "GitHub returned 403 for every repo. The most likely cause is a missing scope — "
    "reading and writing branch protection needs the repository 'Administration' "
    "permission at Read and write on Clevis's GitHub App (or the pasted token). If the "
    "App already has it, re-approve the installation. See docs/self-hosting.md."
)


class BulkRequest(BaseModel):
    repos: list[str] = Field(min_length=1, max_length=500)
    preset: dict | None = None
    dry_run: bool = True
    save_preset: bool = False
    token: SecretStr | None = None


class RepoDiffOut(BaseModel):
    repo: str
    branch: str
    currently_protected: bool
    would_change: bool
    changes: dict
    error: str | None = None


class RepoResultOut(BaseModel):
    repo: str
    applied: bool
    unchanged: bool = False
    error: str | None = None


class BulkDryRunResponse(BaseModel):
    dry_run: bool = True
    diffs: list[RepoDiffOut]


class BulkApplyResponse(BaseModel):
    dry_run: bool = False
    results: list[RepoResultOut]


def _all_forbidden(errors: list[str | None]) -> bool:
    # More than one repo, as in remediation_bulk: a single 403 is as likely an archived or ungranted repo as a
    # missing App permission, and the per-repo result is more useful than the "re-approve" hint.
    # Archived repos are refused before any write, so they say nothing about the App's permissions.
    errors = [e for e in errors if e != str(branch_protection_bulk.RepositoryArchived())]
    real = [e for e in errors if e]
    return len(errors) > 1 and len(real) == len(errors) and all("403" in e for e in real)


@router.get("/orgs/{org_login}/branch-protection/preset")
def get_saved_preset(
    org_login: str,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
) -> dict:
    """The most recently saved preset for this org (flattened knobs), or ``{"preset": null}``.
    Lets the Automation card start from what was last applied instead of hard-coded defaults."""
    rows = automation_settings_repo.list_for_feature(db, ctx.org.tenant_id, _FEATURE)
    latest = max((r for r in rows if r.extra), key=lambda r: r.updated_at, default=None)
    return {"preset": latest.extra if latest else None}


@router.post("/orgs/{org_login}/branch-protection/bulk")
def bulk_branch_protection(
    org_login: str,
    body: BulkRequest,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
    run_async: bool = Query(False, alias="async"),
):
    # require_org_role already ran set_tenant_session_context for this org's tenant.
    owner = ctx.org.github_login
    org_id = ctx.org.id
    tenant_id = ctx.org.tenant_id
    client_token = pick_client_token(body.token, x_github_token)

    def resolve_token(session: Session) -> str:
        # The batch can take minutes over up to 100 repos, and an async run may also wait for a pool slot:
        # a token minted with the 60 s request margin expired mid-run (#2516).
        return resolve_org_token(
            session,
            org_id=org_id,
            account_login=owner,
            client_token=client_token,
            for_job=True,
        )

    # An async run mints its token inside work(), so queue time does not spend the token's lifetime.
    token: str | None = None
    if not run_async:
        try:
            token = resolve_token(db)
        except NoGitHubTokenAvailable as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        preset = branch_protection_bulk.normalize_preset(body.preset)
    except branch_protection_bulk.PresetValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    action = "branch_protection.bulk_dryrun" if body.dry_run else "branch_protection.bulk_apply"
    audit_repo.write(
        db, user.email, action, owner,
        {
            "repos": body.repos,
            "dry_run": body.dry_run,
            "preset": preset,
            "save_preset": body.save_preset,
        },
        tenant_id=ctx.org.tenant_id,
    )

    def work(session: Session) -> BulkDryRunResponse | BulkApplyResponse:
        try:
            job_token = token or resolve_token(session)
        except NoGitHubTokenAvailable as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # plan_bulk / apply_bulk capture every httpx error per repo -- a whole-batch failure
        # surfaces as every result carrying an error, which _all_forbidden turns into the hint.
        client = GitHubClient(job_token)
        if body.dry_run:
            diffs = branch_protection_bulk.plan_bulk(client, owner, body.repos, body.preset)
            if _all_forbidden([d.error for d in diffs]):
                raise HTTPException(status_code=400, detail=_PERMISSION_HINT)
            return BulkDryRunResponse(
                diffs=[
                    RepoDiffOut(
                        repo=d.repo, branch=d.branch, currently_protected=d.currently_protected,
                        would_change=d.would_change, changes=d.changes, error=d.error,
                    )
                    for d in diffs
                ]
            )

        results = branch_protection_bulk.apply_bulk(client, owner, body.repos, body.preset)
        if _all_forbidden([r.error for r in results]):
            raise HTTPException(status_code=400, detail=_PERMISSION_HINT)

        # The row written before the run only says what was asked for (and an async run's outcome lives only
        # in a job row retention purges); this one records which repos were actually rewritten.
        audit_repo.write(
            session, user.email, "branch_protection.bulk_result", owner,
            {
                "applied": [r.repo for r in results if r.applied],
                "failed": {r.repo: r.error for r in results if r.error},
                "preset": preset,
                "save_preset": body.save_preset,
            },
            tenant_id=tenant_id,
        )

        if body.save_preset:
            for r in results:
                # A repo that already matched the preset is in scope and compliant: it keeps the preset too.
                if r.applied or r.unchanged:
                    automation_settings_repo.upsert(
                        session, tenant_id, f"{owner}/{r.repo}", _FEATURE,
                        enabled=True, extra=preset,
                    )
            session.commit()

        return BulkApplyResponse(
            results=[RepoResultOut(repo=r.repo, applied=r.applied, unchanged=r.unchanged, error=r.error) for r in results]
        )

    if run_async:
        return api_job_runner.accepted(
            api_job_runner.submit(
                db, api_job_runner.JOB_TYPE_BRANCH_PROTECTION,
                tenant_id=tenant_id, user_id=user.id, actor=user.email, work=work,
            )
        )
    return work(db)
