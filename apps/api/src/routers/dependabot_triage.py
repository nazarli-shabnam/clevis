"""Dependabot auto-triage endpoints: per-repo opt-in/mode (PUT) and sweep run (POST,
org-admin only, dry_run makes no GitHub writes). Every decision is audit-logged.
Approving needs ``pull_requests: write``; merging needs ``contents: write``. With ``?async=1`` the sweep
runs as a tracked job (``202 {"job_id"}``, result via ``GET /jobs/{id}``).
"""

from typing import Annotated, NamedTuple

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr, StringConstraints, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.path_params import OWNER_RE, REPO_NAME_RE, Owner, Repo
from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.rbac import OrgContext, assert_owner_matches_org, require_org_role
from src.repositories import audit_repo, automation_settings_repo
from src.services import api_job_runner, dependabot_triage
from src.services.github_client import GitHubClient
from src.services.token_resolution import NoGitHubTokenAvailable, pick_client_token, resolve_org_token

router = APIRouter()

_FEATURE = "dependabot_triage"
_PERMISSION_HINT = (
    "GitHub returned 403. Auto-triage needs Clevis's GitHub App (or token) to have the "
    "repository 'Pull requests' permission at Read and write (to approve) and, for "
    "approve-and-merge mode, 'Contents' at Read and write (to merge), plus 'Checks' and "
    "'Commit statuses' at Read-only (to verify CI is green). See docs/self-hosting.md."
)
_MERGE_METHODS = ("merge", "squash", "rebase")


class SettingRequest(BaseModel):
    enabled: bool
    # Omitted = keep what is saved (approve-only / squash for a repository with nothing saved), so a caller
    # that only switches `enabled` cannot overwrite a mode or merge method saved meanwhile.
    mode: str | None = None
    merge_method: str | None = None
    # Package names or globs that are never auto-approved, and whether minor bumps of development dependencies are.
    blocked_packages: list[Annotated[str, StringConstraints(pattern=r"^[@A-Za-z0-9._/:*?-]{1,214}$")]] | None = Field(
        default=None, max_length=100
    )
    allow_dev_minor: bool | None = None


# Each entry is triaged (one GitHub sweep) and audited, so the list is bounded.
_MAX_TRIAGE_REPOS = 200


class TriageRequest(BaseModel):
    token: SecretStr | None = None
    # "name" (in the org) or "owner/name"; the owner must be the org (checked in the handler).
    repos: list[str] | None = Field(default=None, max_length=_MAX_TRIAGE_REPOS)
    dry_run: bool = False

    @field_validator("repos")
    @classmethod
    def _repos_are_repo_names(cls, v: list[str] | None) -> list[str] | None:
        for entry in v or []:
            owner, sep, name = entry.rpartition("/")
            if not REPO_NAME_RE.match(name) or (sep and not OWNER_RE.match(owner)):
                raise ValueError(f"not a repository name: {entry[:120]!r}")
        return v


class DecisionOut(BaseModel):
    repo: str
    number: int | None
    title: str
    action: str
    reason: str = ""


class TriageResponse(BaseModel):
    decisions: list[DecisionOut]


class _TriageSetting(NamedTuple):
    repo: str
    enabled: bool
    mode: str | None
    merge_method: str
    policy: dependabot_triage.Policy


def _policy_fields(policy: dependabot_triage.Policy) -> dict:
    return {"blocked_packages": list(policy.blocked_packages), "allow_dev_minor": policy.allow_dev_minor}


@router.get("/orgs/{org_login}/repos/{owner}/{repo}/automation/dependabot-triage")
def get_triage_setting(
    org_login: str,
    owner: Owner,
    repo: Repo,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    assert_owner_matches_org(owner, ctx)
    row = automation_settings_repo.get(db, ctx.org.tenant_id, f"{owner}/{repo}", _FEATURE)
    return {
        "enabled": bool(row and row.enabled),
        "mode": (row.mode if row and row.mode else dependabot_triage.MODE_APPROVE_ONLY),
        "merge_method": (row.extra or {}).get("merge_method", "squash") if row else "squash",
        **_policy_fields(dependabot_triage.Policy.from_extra(row.extra if row else None)),
    }


@router.put("/orgs/{org_login}/repos/{owner}/{repo}/automation/dependabot-triage")
def set_triage_setting(
    org_login: str,
    owner: Owner,
    repo: Repo,
    body: SettingRequest,
    user: UserOut = Depends(require_auth),
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    assert_owner_matches_org(owner, ctx)
    # Omitted fields are copied from the saved row, so saves of one repository must not interleave. An advisory
    # lock, not FOR UPDATE: the first save has no row to lock. Held until the commit below.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"{_FEATURE}:{ctx.org.tenant_id}:{owner}/{repo}".lower()},
    )
    saved = automation_settings_repo.get(db, ctx.org.tenant_id, f"{owner}/{repo}", _FEATURE)
    mode = body.mode or (saved.mode if saved and saved.mode else dependabot_triage.MODE_APPROVE_ONLY)
    merge_method = body.merge_method or ((saved.extra or {}).get("merge_method", "squash") if saved else "squash")
    if mode not in dependabot_triage.MODES:
        raise HTTPException(status_code=422, detail=f"mode must be one of: {', '.join(dependabot_triage.MODES)}")
    if merge_method not in _MERGE_METHODS:
        raise HTTPException(status_code=422, detail=f"merge_method must be one of: {', '.join(_MERGE_METHODS)}")
    previous = dependabot_triage.Policy.from_extra(saved.extra if saved else None)
    policy = dependabot_triage.Policy(
        previous.blocked_packages if body.blocked_packages is None
        else tuple(sorted({p.lower() for p in body.blocked_packages})),
        previous.allow_dev_minor if body.allow_dev_minor is None else body.allow_dev_minor,
    )
    automation_settings_repo.upsert(
        db,
        ctx.org.tenant_id,
        f"{owner}/{repo}",
        _FEATURE,
        enabled=body.enabled,
        mode=mode,
        extra={"merge_method": merge_method, **_policy_fields(policy)},
    )
    audit_repo.write(
        db, user.email, "dependabot_triage.setting_saved", f"{owner}/{repo}",
        {"enabled": body.enabled, "mode": mode, "merge_method": merge_method, **_policy_fields(policy)},
        tenant_id=ctx.org.tenant_id, commit=False,
    )
    db.commit()
    return {"enabled": body.enabled, "mode": mode, "merge_method": merge_method, **_policy_fields(policy)}


@router.post("/orgs/{org_login}/dependabot-triage", response_model=TriageResponse)
def run_triage(
    org_login: str,
    body: TriageRequest,
    user: UserOut = Depends(require_auth),
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
    run_async: bool = Query(False, alias="async"),
):
    owner = ctx.org.github_login
    org_id = ctx.org.id
    tenant_id = ctx.org.tenant_id
    client_token = pick_client_token(body.token, x_github_token)

    def resolve_token(session: Session) -> str:
        # The sweep can take minutes over many repos, and an async run may also wait for a pool slot:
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

    # GitHub repo names are case-insensitive; key and look up lowercased so "Acme/API" and
    # "acme/api" resolve to the same saved setting (and the same repo isn't run twice).
    # Plain snapshots, not ORM rows: an async run outlives this request's session.
    settings = {
        s.repo.lower(): _TriageSetting(
            s.repo, bool(s.enabled), s.mode, (s.extra or {}).get("merge_method", "squash"),
            dependabot_triage.Policy.from_extra(s.extra),
        )
        for s in automation_settings_repo.list_for_feature(db, ctx.org.tenant_id, _FEATURE)
        # Name patterns are for the scheduled run; a manual run acts on named repositories.
        if not automation_settings_repo.is_pattern(s.repo)
    }
    # `repos: null` (omitted) means "every configured repo"; an explicit `repos: []`
    # means "none" and must not expand to all.
    if body.repos is None:
        target = [s.repo for s in settings.values()]
    else:
        foreign = [r for r in body.repos if "/" in r and r.split("/", 1)[0].lower() != ctx.org.github_login.lower()]
        if foreign:
            # The org's token and the org's audit log are for the org's own repositories only.
            raise HTTPException(status_code=422, detail=f"repos must belong to {ctx.org.github_login}: {foreign[0]}")
        seen: set[str] = set()
        target = [r for r in body.repos if not (r.lower() in seen or seen.add(r.lower()))]
    # A dry run touches nothing on GitHub, so it must not count as a run (the onboarding step reads this action).
    audit_repo.write(
        db, user.email, "dependabot_triage.dryrun" if body.dry_run else "dependabot_triage.run", owner,
        {"repos": target, "dry_run": body.dry_run}, tenant_id=tenant_id,
    )

    def work(session: Session) -> TriageResponse:
        try:
            job_token = token or resolve_token(session)
        except NoGitHubTokenAvailable as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        client = GitHubClient(job_token)
        out: list[DecisionOut] = []
        forbidden_repos = 0
        for done, full_repo in enumerate(target):
            api_job_runner.report_progress(done, len(target))
            owner_r, _, name_r = full_repo.partition("/")
            if not name_r:
                owner_r, name_r = owner, full_repo
            setting = settings.get(full_repo.lower()) or settings.get(f"{owner_r}/{name_r}".lower())
            try:
                decisions = dependabot_triage.triage(
                    client,
                    owner_r,
                    name_r,
                    enabled=bool(setting and setting.enabled),
                    mode=(setting.mode if setting else dependabot_triage.MODE_APPROVE_ONLY),
                    merge_method=(setting.merge_method if setting else "squash"),
                    dry_run=body.dry_run,
                    policy=(setting.policy if setting else dependabot_triage.Policy()),
                )
            except httpx.HTTPStatusError as exc:
                # 403 is almost always a missing scope. Record it against this repo so earlier
                # repos' results (already acted on GitHub) are still returned; only if every repo
                # was forbidden does the whole call fail with the hint.
                if exc.response.status_code == 403:
                    forbidden_repos += 1
                    decisions = [dependabot_triage.Decision(None, "", "error", _PERMISSION_HINT)]
                else:
                    decisions = [dependabot_triage.Decision(None, "", "error", f"GitHub API error: {exc.response.status_code}")]
            except httpx.RequestError:
                decisions = [dependabot_triage.Decision(None, "", "error", "GitHub API unreachable")]

            if not decisions and not (setting and setting.enabled):
                decisions = [dependabot_triage.Decision(None, "", "skipped", "not enabled for this repo")]

            out.extend(
                DecisionOut(repo=full_repo, number=d.number, title=d.title, action=d.action, reason=d.reason)
                for d in decisions
            )
            dependabot_triage.audit_decisions(session, user.email, full_repo, decisions, tenant_id)
        if target and forbidden_repos == len(target):
            raise HTTPException(status_code=400, detail=_PERMISSION_HINT)
        return TriageResponse(decisions=out)

    if run_async:
        return api_job_runner.accepted(
            api_job_runner.submit(
                db, api_job_runner.JOB_TYPE_DEPENDABOT_TRIAGE,
                tenant_id=tenant_id, user_id=user.id, actor=user.email, work=work,
            )
        )
    return work(db)
