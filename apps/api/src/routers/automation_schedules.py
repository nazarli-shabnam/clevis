"""An org's controls for unattended automations: whether stale-PR nudges and Dependabot auto-triage run on a
schedule (overriding the instance cadence), and which repositories have stale-PR nudges enabled. The
scheduled runs themselves are services/automation_sweep.py."""

from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from src.core.auth import UserOut, require_auth
from src.core.db import get_db
from src.core.path_params import Owner, Repo
from src.core.rate_limit import rate_limit
from src.core.rbac import OrgContext, assert_owner_matches_org, require_org_role
from src.repositories import audit_repo, automation_settings_repo, installation_repo
from src.services import app_permissions, automation_sweep, stale_cache_clear
from src.services.github_client import GitHubClient, github_error
from src.services.token_resolution import SAVED_TOKEN_HINT, NoGitHubTokenAvailable, resolve_org_token

router = APIRouter()

PR_NUDGE_FEATURE = "pr_nudge"
TRIAGE_FEATURE = "dependabot_triage"
STALE_CACHE_FEATURE = "stale_cache_clear"
Cadence = Literal["daily", "weekly"]


class ScheduleSetting(BaseModel):
    enabled: bool | None  # the org's override; None = follows the instance
    effective: bool  # whether it runs on a schedule for this org
    cadence: Cadence | None
    instance_cadence: Literal["off", "daily", "weekly"]


class AutomationSchedules(BaseModel):
    pr_nudges: ScheduleSetting
    dependabot_triage: ScheduleSetting
    stale_cache_clear: ScheduleSetting
    # Repositories the scheduled runs act on (admin-enabled per repo), lower-cased owner/name.
    pr_nudge_repos: list[str]
    triage_repos: list[str]
    # Repositories whose idle Actions caches are cleared on the schedule, with each one's idle-days threshold.
    stale_cache_repos: dict[str, int]
    # Name patterns (``owner/glob``) that opt matching repositories in, and the per-repo opt-outs that win over
    # them, each keyed by automation. ``stale_cache_patterns`` gives the idle threshold of those patterns.
    patterns: dict[str, list[str]]
    excluded_repos: dict[str, list[str]]
    stale_cache_patterns: dict[str, int]


class AutomationPattern(BaseModel):
    automation: Literal["pr_nudges", "dependabot_triage", "stale_cache_clear"]
    # A repository name glob without the owner, e.g. "svc-*".
    pattern: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._*?-]*[*?][A-Za-z0-9._*?-]*$")
    enabled: bool
    idle_days: int = Field(default=stale_cache_clear.DEFAULT_IDLE_DAYS, ge=1, le=stale_cache_clear.MAX_IDLE_DAYS)


class AutomationSchedulesUpdate(BaseModel):
    """Only the fields sent change; null follows the instance setting again."""

    pr_nudges: bool | None = None
    dependabot_triage: bool | None = None
    stale_cache_clear: bool | None = None


class PrNudgeRepoSetting(BaseModel):
    enabled: bool


# Each prefix spares a class of caches (e.g. "node-modules-"), so the list is bounded like the repo lists.
_MAX_KEEP_PREFIXES = 20


class StaleCacheRepoSetting(BaseModel):
    enabled: bool
    idle_days: int = Field(default=stale_cache_clear.DEFAULT_IDLE_DAYS, ge=1, le=stale_cache_clear.MAX_IDLE_DAYS)
    # Caches that are never deleted, whatever their idle time: those of the default branch, and those whose key
    # starts with one of the prefixes. Omitted (null) keeps whatever is saved, so an older client cannot reset it.
    keep_default_branch: bool | None = None
    keep_key_prefixes: list[str] | None = Field(default=None, max_length=_MAX_KEEP_PREFIXES)

    @field_validator("keep_key_prefixes")
    @classmethod
    def _clean_prefixes(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        cleaned: list[str] = []
        for raw in v:
            prefix = raw.strip()
            if not prefix or len(prefix) > 100:
                raise ValueError(f"a key prefix must be 1-100 characters: {raw.strip()[:120]!r}")
            if prefix not in cleaned:
                cleaned.append(prefix)
        return cleaned


class StaleCachePreview(BaseModel):
    count: int
    bytes: int
    # One run stops at this many; the rest goes on later runs.
    capped: bool
    # False when the installation is known to lack actions:write, so the scheduled run could list but not delete.
    can_delete: bool


_BY_FIELD = {
    "pr_nudges": ("pr_nudge", "pr_nudge_schedule"),
    "dependabot_triage": ("dependabot_triage", "dependabot_triage_schedule"),
    "stale_cache_clear": ("stale_cache_clear", "stale_cache_clear_schedule"),
}


def _setting(org, name: str) -> ScheduleSetting:
    auto = next(a for a in automation_sweep.AUTOMATIONS if a.name == name)
    override = getattr(org, auto.override_column)
    instance = automation_sweep.instance_cadence(auto.config_key)
    cadence = automation_sweep.effective_cadence(override, instance)
    return ScheduleSetting(enabled=override, effective=cadence is not None, cadence=cadence, instance_cadence=instance)


def _rows(db: Session, tenant_id: int, feature: str, *, pattern: bool, enabled: bool) -> list:
    return [
        s
        for s in automation_settings_repo.list_for_feature(db, tenant_id, feature)
        if s.enabled == enabled and automation_settings_repo.is_pattern(s.repo) == pattern
    ]


def _enabled_repo_names(db: Session, tenant_id: int, feature: str) -> list[str]:
    return sorted(s.repo for s in _rows(db, tenant_id, feature, pattern=False, enabled=True))


def _idle_days(rows: list) -> dict[str, int]:
    return {s.repo: int((s.extra or {}).get("idle_days", stale_cache_clear.DEFAULT_IDLE_DAYS)) for s in rows}


def _snapshot(db: Session, org) -> AutomationSchedules:
    return AutomationSchedules(
        pr_nudges=_setting(org, "pr_nudge"),
        dependabot_triage=_setting(org, "dependabot_triage"),
        stale_cache_clear=_setting(org, "stale_cache_clear"),
        pr_nudge_repos=_enabled_repo_names(db, org.tenant_id, PR_NUDGE_FEATURE),
        triage_repos=_enabled_repo_names(db, org.tenant_id, TRIAGE_FEATURE),
        stale_cache_repos=_idle_days(_rows(db, org.tenant_id, STALE_CACHE_FEATURE, pattern=False, enabled=True)),
        patterns={
            name: sorted(s.repo for s in _rows(db, org.tenant_id, feature, pattern=True, enabled=True))
            for name, (feature, _) in _BY_FIELD.items()
        },
        excluded_repos={
            name: sorted(s.repo for s in _rows(db, org.tenant_id, feature, pattern=False, enabled=False))
            for name, (feature, _) in _BY_FIELD.items()
        },
        stale_cache_patterns=_idle_days(_rows(db, org.tenant_id, STALE_CACHE_FEATURE, pattern=True, enabled=True)),
    )


@router.get("/orgs/{org_login}/automation-schedules", response_model=AutomationSchedules)
def get_automation_schedules(
    ctx: OrgContext = Depends(require_org_role(min_role="admin")), db: Session = Depends(get_db)
):
    return _snapshot(db, ctx.org)


@router.put("/orgs/{org_login}/automation-schedules", response_model=AutomationSchedules)
def set_automation_schedules(
    body: AutomationSchedulesUpdate,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    org = ctx.org
    for field in body.model_fields_set:
        name, column = _BY_FIELD[field]
        new, previous = getattr(body, field), getattr(org, column)
        if new == previous:
            continue
        setattr(org, column, new)
        audit_repo.write(
            db, actor=user.email, action=f"{name}_schedule.updated", target=org.github_login,
            payload={"enabled": new, "previous": previous}, tenant_id=org.tenant_id, commit=False,
        )
    db.commit()
    return _snapshot(db, org)


@router.put("/orgs/{org_login}/automation-patterns", response_model=AutomationSchedules)
def set_automation_pattern(
    body: AutomationPattern,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Add or remove a name pattern that opts matching repositories, current and future, into an automation."""
    org = ctx.org
    name = _BY_FIELD[body.automation][0]
    key = f"{org.github_login}/{body.pattern}".lower()
    extra = {"idle_days": body.idle_days} if name == STALE_CACHE_FEATURE else None
    automation_settings_repo.upsert(db, org.tenant_id, key, name, enabled=body.enabled, extra=extra)
    audit_repo.write(
        db, actor=user.email, action=f"{name}.pattern_saved", target=key,
        payload={"enabled": body.enabled, **(extra or {})}, tenant_id=org.tenant_id,
    )
    return _snapshot(db, org)


@router.delete(
    "/orgs/{org_login}/repos/{owner}/{repo}/automation/{automation}/exclusion", response_model=AutomationSchedules
)
def delete_automation_exclusion(
    owner: Owner,
    repo: Repo,
    automation: Literal["pr_nudges", "dependabot_triage", "stale_cache_clear"],
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Stop excluding a repository: without its own row it follows the name patterns again."""
    assert_owner_matches_org(owner, ctx)
    name = _BY_FIELD[automation][0]
    key = f"{owner}/{repo}".lower()
    if automation_settings_repo.delete_exclusion(db, ctx.org.tenant_id, key, name):
        audit_repo.write(
            db, actor=user.email, action=f"{name}.exclusion_removed", target=key, payload={}, tenant_id=ctx.org.tenant_id,
        )
    return _snapshot(db, ctx.org)


@router.put("/orgs/{org_login}/repos/{owner}/{repo}/automation/pr-nudge", response_model=PrNudgeRepoSetting)
def set_pr_nudge_repo(
    owner: Owner,
    repo: Repo,
    body: PrNudgeRepoSetting,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Opt one repository in or out of scheduled stale-PR nudges (a manual nudge needs no opt-in)."""
    assert_owner_matches_org(owner, ctx)
    automation_settings_repo.upsert(db, ctx.org.tenant_id, f"{owner}/{repo}", PR_NUDGE_FEATURE, enabled=body.enabled)
    audit_repo.write(
        db, actor=user.email, action="pr_nudge.setting_saved", target=f"{owner}/{repo}",
        payload={"enabled": body.enabled}, tenant_id=ctx.org.tenant_id,
    )
    return body


@router.put("/orgs/{org_login}/repos/{owner}/{repo}/automation/stale-cache-clear", response_model=StaleCacheRepoSetting)
def set_stale_cache_repo(
    owner: Owner,
    repo: Repo,
    body: StaleCacheRepoSetting,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Opt one repository in or out of the scheduled clear of Actions caches idle for `idle_days` or more, and set
    which caches are never deleted."""
    assert_owner_matches_org(owner, ctx)
    key = f"{owner}/{repo}"
    saved = automation_settings_repo.get(db, ctx.org.tenant_id, key, STALE_CACHE_FEATURE)
    extra = dict(saved.extra or {}) if saved is not None else {}
    extra["idle_days"] = body.idle_days
    for name in ("keep_default_branch", "keep_key_prefixes"):
        value = getattr(body, name)
        if value is not None:  # null leaves the saved value alone, so an older client cannot reset it
            extra[name] = value
    automation_settings_repo.upsert(db, ctx.org.tenant_id, key, STALE_CACHE_FEATURE, enabled=body.enabled, extra=extra)
    audit_repo.write(
        db, actor=user.email, action="stale_cache_clear.setting_saved", target=key,
        payload={"enabled": body.enabled, **extra}, tenant_id=ctx.org.tenant_id,
    )
    return StaleCacheRepoSetting(
        enabled=body.enabled,
        idle_days=body.idle_days,
        keep_default_branch=extra.get("keep_default_branch") is True,
        keep_key_prefixes=extra.get("keep_key_prefixes") or [],
    )


@router.get(
    "/orgs/{org_login}/repos/{owner}/{repo}/automation/stale-cache-clear/preview",
    response_model=StaleCachePreview,
    dependencies=[Depends(rate_limit())],
)
def preview_stale_cache_clear(
    owner: Owner,
    repo: Repo,
    idle_days: int = Query(default=stale_cache_clear.DEFAULT_IDLE_DAYS, ge=1, le=stale_cache_clear.MAX_IDLE_DAYS),
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    """What the scheduled clear would delete from this repository now, applying the keep rules saved for it. Writes
    nothing."""
    assert_owner_matches_org(owner, ctx)
    saved = automation_settings_repo.get(db, ctx.org.tenant_id, f"{owner}/{repo}", STALE_CACHE_FEATURE)
    keep = stale_cache_clear.KeepRules.from_extra(saved.extra if saved is not None else None)
    try:
        # Installation only, like the scheduled run, so the preview cannot show what that run could not reach.
        token = resolve_org_token(
            db, org_id=ctx.org.id, account_login=owner, client_token=None, allow_client_token=False, read_only=True
        )
        stale = stale_cache_clear.find_stale(GitHubClient(token), owner, repo, idle_days, keep=keep)
    except NoGitHubTokenAvailable as exc:
        # A saved token is never used here, so don't suggest adding one.
        raise HTTPException(status_code=400, detail=str(exc).replace(SAVED_TOKEN_HINT, ""))
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise github_error(exc) from exc
    installation = installation_repo.get_for_org(db, ctx.org.id, owner)
    # Never synced permissions are unknown, not missing.
    missing = installation is not None and installation.permissions_synced_at is not None and app_permissions.missing_permissions(
        installation.granted_permissions, app_permissions.FEATURE_PERMISSIONS["actions_cache_clear"].permissions
    )
    return StaleCachePreview(
        can_delete=not missing,
        count=len(stale),
        bytes=sum(e.get("size_in_bytes") or 0 for e in stale),
        capped=len(stale) >= stale_cache_clear.MAX_DELETES_PER_REPO,
    )
