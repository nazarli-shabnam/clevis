import asyncio
import hashlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from typing import Literal, NamedTuple

import anyio
import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from checks.hygiene_checks import HYGIENE_CHECKS
from src.core.path_params import Owner
from src.core.app_config import get_config
from src.core.auth import UserOut, require_auth
from src.core.db import RepoEventDailyCount, User, get_db, release_connection, set_session_tenant, set_session_user
from src.core.rbac import (
    OrgContext,
    assert_owner_matches_org,
    audit_tenant,
    require_org_role,
    set_tenant_session_context,
)
from src.repositories import (
    audit_repo,
    cache_size_repo,
    installation_repo,
    job_repo,
    org_repo,
    scan_results_repo,
    tenant_repo,
    waiver_repo,
)
from src.routers.github import _cached_events, _fetch_events_from_repo_events
from src.schemas.analytics import (
    ActionsUsageResponse,
    AnalyticsInput,
    AnalyticsResponse,
    CacheSizePointOut,
    HygieneScoringSettings,
    HygieneScoringUpdate,
    ScoreSummary,
    ScoringExclusions,
    ScoringExclusionsInput,
    ScoringPreview,
    ScoringPreviewRequest,
    TargetScore,
    TargetScoreUpdate,
    AtRiskRepo,
    CockpitResponse,
    IssueSummary,
    LatestScanOut,
    MilestoneSummary,
    MyIssueListResponse,
    MyPrListResponse,
    MyViewResponse,
    OrgEventSummary,
    PRSummary,
    PrCycleTimeWeek,
    PrWeekBucket,
    ScanExportResponse,
    ScanHistoryEntry,
)
from src.services import api_job_runner, github_app, notifications, scan_limiter, scan_service, scan_staleness  # noqa: F401 - tests patch src.routers.analytics.notifications
from src.services.stored_identity import load_stored_identity
from src.services.analytics_service import (
    get_account_type,
    get_overview,
    get_token_login,
    instance_scores_hygiene,
    org_scores_hygiene,
    org_scoring_exclusions,
    tally,
)
from src.services import waivers as waiver_service
from src.services.github_client import GitHubClient, github_error as _github_error, list_owner_repos
from src.services.token_resolution import (
    InsufficientOrgRole,
    NoGitHubTokenAvailable,
    resolve_org_token,
    resolve_owner_token,
)

logger = logging.getLogger(__name__)

HYGIENE_CHECK_IDS = frozenset(c.metadata.check_id for c in HYGIENE_CHECKS)
router = APIRouter()

# Caps the per-repo fan-out (one GitHub call per repo) for large orgs.
_MAX_REPOS_FOR_AGGREGATES = 30
_CACHE_JOB_TYPE = "github.clear_actions_cache"

# One bounded pool for every cockpit GitHub fan-out. Per-helper pools multiplied per request and competed with
# the anyio threadpool that serves every sync endpoint; tasks submitted here are leaf GitHub calls that never
# wait on this pool, so sharing it cannot deadlock.
_GITHUB_FANOUT_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="cockpit-github")

# Short-TTL cache of the assembled cockpit. Keyed per user as well as owner/token because the response embeds
# the caller's own scan history and cache-job rate. Degraded responses are not cached, so a transient GitHub
# error does not stick for the whole TTL.
_COCKPIT_CACHE_TTL_SECONDS = 60
_cockpit_cache: dict[tuple[int, str, str], tuple[float, CockpitResponse]] = {}


def _overview_blocking(
    owner: str,
    token: str,
    account_type: str = "Organization",
    score_hygiene: bool | None = None,
    stored_identity: dict | None = None,
    exclude_repos: list[str] | None = None,
    on_progress=None,
) -> AnalyticsResponse:
    """The scan itself (hundreds of GitHub calls), with GitHub failures mapped to HTTP errors. Blocking:
    callers run it on a worker thread, either the request's or an async job's (which passes ``on_progress`` so
    the running job records how many checks are done)."""
    extra = {"on_progress": on_progress} if on_progress is not None else {}
    try:
        return get_overview(
            owner=owner, token=token, account_type=account_type, score_hygiene=score_hygiene,
            stored_identity=stored_identity, exclude_repos=exclude_repos, **extra,
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="GitHub API unreachable")
    except Exception:
        logger.exception("analytics_overview failed")
        raise HTTPException(status_code=500, detail="Internal error")


async def _run_overview(
    owner: str,
    token: str,
    account_type: str = "Organization",
    score_hygiene: bool | None = None,
    stored_identity: dict | None = None,
    exclude_repos: list[str] | None = None,
) -> AnalyticsResponse:
    return await anyio.to_thread.run_sync(
        lambda: _overview_blocking(owner, token, account_type, score_hygiene, stored_identity, exclude_repos)
    )


async def _get_account_type(owner: str, token: str) -> str:
    try:
        return await anyio.to_thread.run_sync(lambda: get_account_type(owner=owner, token=token))
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="GitHub API unreachable")


async def _require_token_owns_login(owner: str, token: str) -> None:
    """A user token lists its own repositories whatever `owner` was typed, so scanning another login
    with it would mix the token holder's repos into `owner`'s namespace and report misleading results."""
    try:
        login = await anyio.to_thread.run_sync(lambda: get_token_login(token))
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=400, detail=f"GitHub API error: {exc.response.status_code}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="GitHub API unreachable")
    if login is None:
        # /user refused it (an installation token has no user), so whose repositories it lists can't be
        # established; an installation is used through the connected GitHub App, not pasted.
        raise HTTPException(
            status_code=403,
            detail="Couldn't verify which account this token belongs to. Use a personal access token for "
            f"'{owner}', or connect the GitHub App.",
        )
    if login.lower() != owner.lower():
        raise HTTPException(
            status_code=403,
            detail=f"This token belongs to '{login}' and can only scan that account's own repositories. "
            f"Use a token for '{owner}'.",
        )


def _persist_scan(
    db: Session,
    result: dict,
    tenant_id: int | None,
    scanned_by_user_id: int | None = None,
    owner: str | None = None,
) -> None:
    scan_service.persist_scan(
        db, result, tenant_id=tenant_id, scanned_by_user_id=scanned_by_user_id, owner=owner
    )


# Scan persistence and score-drop alerting live in services.scan_service so the periodic scheduled-scan
# sweep shares them with these routes.


class HistoryScope(NamedTuple):
    """Which of an owner's scan rows a user may read. ``org``: the Clevis org's scans (``org_tenant_id``,
    ``org_login`` set). ``own``: only scans this user ran themselves."""

    kind: Literal["org", "own"]
    org_tenant_id: int | None = None
    org_login: str | None = None
    personal_tenant_id: int | None = None


def _user_history_scope(db: Session, user: UserOut, owner: str) -> HistoryScope | None:
    """How much of `owner`'s scan history this user may read (a local DB read, so it needs its own gate).

    ``org``: the user is a member of the Clevis org for that login, so they see the org's scans, not
    every row that happens to carry the same owner string (any user can scan any login with their own
    token). ``own``: only scans they ran themselves (`scanned_by_user_id`), which also covers a
    personal installation. ``None``: no access.
    """
    org = org_repo.get_by_login_ci(db, owner)
    if org is not None:
        org = org_repo.ensure_tenant_linked(db, org)
        if tenant_repo.get_membership(db, org.tenant_id, user.id) is not None:
            # The org scope subqueries `memberships`, which under enforced RLS shows every member only
            # with the tenant context set (membership is already confirmed above).
            set_tenant_session_context(db, org.tenant_id, user.id)
            return HistoryScope("org", org.tenant_id, org.github_login)
    # Only scans in the user's personal tenant: one they ran as an org member is stored under the org's
    # tenant and stops being theirs to read once they leave it.
    personal_tenant_id = tenant_repo.ensure_personal_tenant(db, user.id).id
    if (
        installation_repo.get_for_user(db, owner_user_id=user.id, account_login=owner) is not None
        or scan_results_repo.exists_for_user(db, owner=owner, user_id=user.id, personal_tenant_id=personal_tenant_id)
    ):
        return HistoryScope("own", personal_tenant_id=personal_tenant_id)
    return None


def _scope_filters(scope: HistoryScope, owner: str, user: UserOut) -> dict:
    """Keyword arguments for ``scan_results_repo.list_recent`` / ``list_for_export``."""
    if scope.kind == "org":
        return {"owner": scope.org_login, "org_tenant_id": scope.org_tenant_id}
    return {"owner": owner, "scanned_by_user_id": user.id, "personal_tenant_id": scope.personal_tenant_id}


def _scan_not_stored() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail="The organization changed or your access to it ended during the scan, so nothing was stored. Run it again.",
    )


def _persist_personal_scan(db: Session, user: UserOut, result: dict, member_tenant_id: int | None = None) -> None:
    """Store a scan run through the personal endpoint.

    A member of the Clevis org for the scanned owner stores it under the org's tenant (canonical
    login), so it shows up in the org's history, export, digest and score API. Anyone else scanning
    an arbitrary login with their own token (BYO-token) stays in their personal tenant and can never
    write into an org's tenant.

    ``member_tenant_id`` is the org tenant the scan started for. If the login belongs to another one by now
    (released and recreated meanwhile), or the user no longer reaches it, nothing is stored and the caller gets a
    409: the new organization must see none of the old data.
    """
    org = org_repo.get_by_login_ci(db, result["owner"])
    if org is not None:
        org = org_repo.ensure_tenant_linked(db, org)
        if tenant_repo.get_membership(db, org.tenant_id, user.id) is not None:
            if member_tenant_id is not None and org.tenant_id != member_tenant_id:
                raise _scan_not_stored()
            # The alert reads the org's notification destinations (RLS), which needs the tenant context.
            set_tenant_session_context(db, org.tenant_id, user.id)
            # The same persist-and-alert step the org route, the API-token route and the scheduled sweep use,
            # so a drop found by a member's UI scan is announced instead of silently becoming the baseline.
            scan_service.persist_scan_and_alert(
                db, org, result, org.tenant_id, scanned_by_user_id=user.id, owner=org.github_login
            )
            return
    if member_tenant_id is not None:
        raise _scan_not_stored()
    personal_tenant = tenant_repo.ensure_personal_tenant(db, user.id)
    _persist_scan(db, result, tenant_id=personal_tenant.id, scanned_by_user_id=user.id)


def _member_org_tenant_id(db: Session, user: UserOut, owner: str) -> int | None:
    """The tenant of the Clevis org for `owner` when the user belongs to it, else None. Decides which scan
    slot a personal-endpoint scan holds: a member's scan is stored under the org and runs on its shared
    installation token, so it counts against the org's cap like every other org scan."""
    org = org_repo.get_by_login_ci(db, owner)
    if org is None:
        return None
    org = org_repo.ensure_tenant_linked(db, org)
    return org.tenant_id if tenant_repo.get_membership(db, org.tenant_id, user.id) is not None else None


def _hygiene_setting_for_member(db: Session, user: UserOut, owner: str) -> bool | None:
    """The org's hygiene-scoring setting when `owner` is a Clevis org the user belongs to (their scan is
    stored under the org, so it must be scored the way the org's own scans are); None otherwise, which
    means the instance-wide setting."""
    org = org_repo.get_by_login_ci(db, owner)
    if org is None:
        return None
    org = org_repo.ensure_tenant_linked(db, org)
    if tenant_repo.get_membership(db, org.tenant_id, user.id) is None:
        return None
    return org_scores_hygiene(org)


def _exclusions_for_member(db: Session, user: UserOut, owner: str) -> list[str]:
    """The org's scoring exclusions when `owner` is a Clevis org the user belongs to (same condition as
    _hygiene_setting_for_member: their scan is stored under the org, so it is scored the way the org's own scans
    are); none for any other login."""
    org = org_repo.get_by_login_ci(db, owner)
    if org is None:
        return []
    org = org_repo.ensure_tenant_linked(db, org)
    if tenant_repo.get_membership(db, org.tenant_id, user.id) is None:
        return []
    return org_scoring_exclusions(org)


def _stored_identity_for_member(db: Session, user: UserOut, owner: str) -> dict | None:
    """The org's stored member/collaborator data when `owner` is a Clevis org the user belongs to (the same
    condition as _hygiene_setting_for_member: their scan is stored under the org); None for any other login,
    which has no such data and must not see another tenant's."""
    org = org_repo.get_by_login_ci(db, owner)
    if org is None:
        return None
    org = org_repo.ensure_tenant_linked(db, org)
    if tenant_repo.get_membership(db, org.tenant_id, user.id) is None:
        return None
    return load_stored_identity(db, org.tenant_id)


@router.get("/orgs/{org_login}/hygiene-scoring", response_model=HygieneScoringSettings)
def get_hygiene_scoring(ctx: OrgContext = Depends(require_org_role(min_role="admin"))):
    return HygieneScoringSettings(
        enabled=ctx.org.score_hygiene_checks,
        effective=org_scores_hygiene(ctx.org),
        instance_default=instance_scores_hygiene(),
    )


@router.put("/orgs/{org_login}/hygiene-scoring", response_model=HygieneScoringSettings)
def set_hygiene_scoring(
    body: HygieneScoringUpdate,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    if ctx.org.score_hygiene_checks != body.enabled:
        previous = ctx.org.score_hygiene_checks
        ctx.org.score_hygiene_checks = body.enabled
        audit_repo.write(
            db,
            actor=user.email,
            action="hygiene_scoring.updated",
            target=ctx.org.github_login,
            payload={"enabled": body.enabled, "previous": previous},
            tenant_id=ctx.org.tenant_id,
            commit=False,
        )
        db.commit()
    return HygieneScoringSettings(
        enabled=body.enabled, effective=org_scores_hygiene(ctx.org), instance_default=instance_scores_hygiene()
    )


@router.post("/orgs/{org_login}/scoring-preview", response_model=ScoringPreview)
def preview_scoring(
    body: ScoringPreviewRequest,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
):
    """The newest stored scan re-scored under a proposed hygiene setting and the org's *current* waivers, without a
    rescan; read-only. Only what the stored checks can answer is answered: turning hygiene scoring on needs those
    checks to be in the stored scan, and a different exclusion list changes which repositories were inspected, so
    both come back as ``exact: false`` with no ``after`` rather than as a guess."""
    scan = scan_results_repo.latest_for_org(db, ctx.org.github_login, ctx.org.tenant_id)
    if scan is None or scan["scanned_at"] is None:
        raise HTTPException(status_code=404, detail="No scan yet")
    checks = scan["checks"]
    before = ScoreSummary(score=scan["score"], scored_checks=scan["total_checks"], failed_checks=scan["failed_checks"])

    hygiene = {"on": True, "off": False, "follow": instance_scores_hygiene()}.get(body.hygiene or "", None)
    if hygiene is None:
        hygiene = org_scores_hygiene(ctx.org)

    reasons: list[str] = []
    if body.exclusions is not None and {p.lower() for p in body.exclusions.patterns} != {
        p.lower() for p in org_scoring_exclusions(ctx.org)
    }:
        reasons.append(
            "A different exclusion list changes which repositories the checks inspect, so it needs a rescan to score."
        )
    # The scan-time exclusion list is not stored, but every change to it is audited: one made after the scan means
    # the stored checks were gathered under a different list than the one in force now (or proposed as "the same").
    scanned_at = datetime.fromisoformat(scan["scanned_at"])
    if scanned_at.tzinfo is None:
        scanned_at = scanned_at.replace(tzinfo=timezone.utc)
    if db.execute(
        text("SELECT 1 FROM audit_logs WHERE tenant_id = :t AND action = 'scoring_exclusions.updated' AND created_at > :s LIMIT 1"),
        {"t": ctx.org.tenant_id, "s": scanned_at},
    ).first():
        reasons.append("The exclusion list was changed after the latest scan, so its checks were gathered under a different list; rescan first.")
    if hygiene and not any(c.get("id") in HYGIENE_CHECK_IDS for c in checks):
        reasons.append("The latest scan did not run the hygiene checks, so they cannot be scored without a rescan.")
    if reasons:
        return ScoringPreview(scanned_at=scan["scanned_at"], before=before, after=None, exact=False, reasons=reasons)

    restamped = waiver_service.rescored(
        checks,
        score_hygiene=hygiene,
        waivers=waiver_repo.active_for_tenant(db, ctx.org.tenant_id, datetime.now(timezone.utc)),
    )
    scored, failed, score = tally(restamped)
    return ScoringPreview(
        scanned_at=scan["scanned_at"],
        before=before,
        after=ScoreSummary(score=score, scored_checks=scored, failed_checks=failed),
        exact=True,
        reasons=[],
    )


@router.get("/orgs/{org_login}/scoring-exclusions", response_model=ScoringExclusions)
def get_scoring_exclusions(ctx: OrgContext = Depends(require_org_role(min_role="member"))):
    # Readable by any member: the Security page says which repositories its score leaves out.
    return ScoringExclusions(patterns=org_scoring_exclusions(ctx.org))


@router.put("/orgs/{org_login}/scoring-exclusions", response_model=ScoringExclusions)
def set_scoring_exclusions(
    body: ScoringExclusionsInput,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    previous = org_scoring_exclusions(ctx.org)
    if previous != body.patterns:
        ctx.org.scoring_excluded_repos = body.patterns or None
        audit_repo.write(
            db,
            actor=user.email,
            action="scoring_exclusions.updated",
            target=ctx.org.github_login,
            payload={"patterns": body.patterns, "previous": previous},
            tenant_id=ctx.org.tenant_id,
            commit=False,
        )
        db.commit()
    return ScoringExclusions(patterns=body.patterns)


@router.get("/orgs/{org_login}/target-score", response_model=TargetScore)
def get_target_score(ctx: OrgContext = Depends(require_org_role(min_role="member"))):
    # Any member reads it: the Security page shows the banner and the chart line to everyone.
    return TargetScore(target=ctx.org.target_score)


@router.put("/orgs/{org_login}/target-score", response_model=TargetScore)
def set_target_score(
    body: TargetScoreUpdate,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    previous = ctx.org.target_score
    if previous != body.target:
        ctx.org.target_score = body.target
        audit_repo.write(
            db,
            actor=user.email,
            action="target_score.updated",
            target=ctx.org.github_login,
            payload={"target": body.target, "previous": previous},
            tenant_id=ctx.org.tenant_id,
            commit=False,
        )
        db.commit()
    return TargetScore(target=body.target)


@router.post("/orgs/{org_login}/analytics/overview", response_model=AnalyticsResponse)
async def org_analytics_overview(
    payload: AnalyticsInput,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
    user: UserOut = Depends(require_auth),
    run_async: bool = Query(False, alias="async"),
):
    assert_owner_matches_org(payload.owner, ctx)
    client_token = payload.token.get_secret_value() if payload.token else None
    try:
        token = await anyio.to_thread.run_sync(
            lambda: resolve_org_token(
                db,
                org_id=ctx.org.id,
                account_login=payload.owner,
                client_token=client_token,
                # The scan is stored as the org's latest score (badge, score API, alerts). A member's own
                # token could be deliberately under-privileged so checks error out and the score drops.
                allow_client_token=ctx.membership.role == "admin",
                for_scan=True,
            )
        )
    except InsufficientOrgRole as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    score_hygiene = org_scores_hygiene(ctx.org)
    exclude_repos = org_scoring_exclusions(ctx.org)
    # Read before the scan (and before the connection is released): the scan runs on other threads.
    stored_identity = await anyio.to_thread.run_sync(lambda: load_stored_identity(db, ctx.org.tenant_id))
    if run_async:
        # Plain values only: the request session (and `ctx.org` with it) is gone by the time the job runs.
        org_id, tenant_id, owner = ctx.org.id, ctx.org.tenant_id, payload.owner

        def work(session: Session) -> dict:
            result = _overview_blocking(
                owner, token, score_hygiene=score_hygiene, stored_identity=stored_identity, exclude_repos=exclude_repos,
                on_progress=api_job_runner.report_check_progress,
            )
            org = org_repo.get_by_id(session, org_id)
            scan_service.persist_scan_and_alert(session, org, result, tenant_id)
            return result

        def start() -> int:
            # The slot is taken now, not when a pool thread picks the job up, so a caller already at the cap
            # gets 429 here; the job releases it when it ends.
            release_slot = scan_limiter.acquire(f"org:{tenant_id}")
            return api_job_runner.submit(
                db, api_job_runner.JOB_TYPE_ANALYTICS, tenant_id=tenant_id,
                user_id=ctx.membership.user_id, actor=user.email, work=work, on_finish=release_slot,
            )

        return api_job_runner.accepted(await anyio.to_thread.run_sync(start))
    # The scan holds no DB connection: read what the persist step needs, release the connection, scan, then
    # reconnect with the same RLS context. (`ctx.org` is expired by the release and reloads on first use.)
    tenant_id, user_id = ctx.org.tenant_id, ctx.membership.user_id
    release_connection(db)
    with scan_limiter.scan_slot(f"org:{tenant_id}"):
        result = await _run_overview(
            payload.owner, token, score_hygiene=score_hygiene, stored_identity=stored_identity, exclude_repos=exclude_repos
        )
    set_tenant_session_context(db, tenant_id, user_id)
    await anyio.to_thread.run_sync(lambda: scan_service.persist_scan_and_alert(db, ctx.org, result, tenant_id))
    return result


@router.post("/me/analytics/overview", response_model=AnalyticsResponse)
async def personal_analytics_overview(
    payload: AnalyticsInput,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    run_async: bool = Query(False, alias="async"),
):
    client_token = payload.token.get_secret_value() if payload.token else None
    try:
        token = await anyio.to_thread.run_sync(
            lambda: resolve_owner_token(
                db,
                user_id=user.id,
                owner=payload.owner,
                client_token=client_token,
                client_token_min_role="admin",
                for_scan=True,
            )
        )
    except InsufficientOrgRole as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Read before anything looked up by login: a release in between then ends in a 409, not in mixed data.
    member_tenant_id = await anyio.to_thread.run_sync(lambda: _member_org_tenant_id(db, user, payload.owner))
    score_hygiene = await anyio.to_thread.run_sync(lambda: _hygiene_setting_for_member(db, user, payload.owner))
    stored_identity = await anyio.to_thread.run_sync(lambda: _stored_identity_for_member(db, user, payload.owner))
    exclude_repos = await anyio.to_thread.run_sync(lambda: _exclusions_for_member(db, user, payload.owner))
    slot_key = f"org:{member_tenant_id}" if member_tenant_id is not None else f"user:{user.id}"
    # No DB connection is held across the GitHub calls below (see release_connection).
    release_connection(db)
    account_type = await _get_account_type(payload.owner, token)
    if account_type == "User" and client_token is not None and token == client_token:
        await _require_token_owns_login(payload.owner, token)
    if run_async:
        owner = payload.owner

        def work(session: Session) -> dict:
            result = _overview_blocking(
                owner, token, account_type=account_type, score_hygiene=score_hygiene,
                stored_identity=stored_identity, exclude_repos=exclude_repos,
                on_progress=api_job_runner.report_check_progress,
            )
            _persist_personal_scan(session, user, result, member_tenant_id)
            return result

        def start() -> int:
            # As for the org route: take the slot at submit so a caller at the cap gets 429 immediately.
            release_slot = scan_limiter.acquire(slot_key)
            # Tenant context is set per-statement by the persist path (it resolves the org or personal tenant).
            return api_job_runner.submit(
                db, api_job_runner.JOB_TYPE_ANALYTICS, tenant_id=None, user_id=user.id,
                actor=user.email, work=work, on_finish=release_slot,
            )

        return api_job_runner.accepted(await anyio.to_thread.run_sync(start))
    with scan_limiter.scan_slot(slot_key):
        result = await _run_overview(
            payload.owner, token, account_type=account_type, score_hygiene=score_hygiene,
            stored_identity=stored_identity, exclude_repos=exclude_repos,
        )
    set_session_user(db, user.id)
    # owner can be any account the user has a token for (BYO-token); where the scan is stored depends
    # on whether they belong to that org (see _persist_personal_scan).
    await anyio.to_thread.run_sync(lambda: _persist_personal_scan(db, user, result, member_tenant_id))
    return result


_TREND_RANGE_DAYS = {"30d": 30, "90d": 90, "1y": 365}
TrendRange = Literal["30d", "90d", "1y"]


def _history_window(trend_range: TrendRange | None) -> dict:
    """``list_recent`` arguments for the history endpoints. No range keeps the last 30 scans; a range returns the last
    scan of each day in that window, so a quarter or a year stays bounded however many CI scans ran."""
    if trend_range is None:
        return {"limit": 30}
    since = datetime.now(timezone.utc) - timedelta(days=_TREND_RANGE_DAYS[trend_range])
    return {"limit": _TREND_RANGE_DAYS[trend_range] + 1, "since": since, "daily": True}


@router.get("/orgs/{org_login}/analytics/history", response_model=list[ScanHistoryEntry])
def org_analytics_history(
    trend_range: TrendRange | None = Query(None, alias="range"),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
):
    return scan_results_repo.list_recent(
        db, owner=ctx.org.github_login, org_tenant_id=ctx.org.tenant_id, **_history_window(trend_range)
    )


@router.get("/orgs/{org_login}/analytics/cache-history", response_model=list[CacheSizePointOut])
def org_cache_history(
    days: int = Query(30, ge=1, le=365),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
):
    """The org's recorded daily total of Actions cache bytes (a point is written each time the cockpit is read)."""
    return cache_size_repo.list_points(db, ctx.org.tenant_id, days)


@router.get("/orgs/{org_login}/analytics/latest-scan", response_model=LatestScanOut)
def org_latest_scan(
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
):
    """The newest stored scan with every check, so the Security page can show results without a rescan."""
    scan = scan_results_repo.latest_for_org(db, ctx.org.github_login, ctx.org.tenant_id)
    if scan is None or scan["scanned_at"] is None:
        raise HTTPException(status_code=404, detail="No scan yet")
    return {**scan, "stale_after_days": scan_staleness.stale_after_days()}


def _billing_num(value: object) -> float:
    """Coerce a GitHub billing quantity to float; missing/non-numeric becomes 0.0 so shape drift can't 500."""
    return float(value) if isinstance(value, (int, float)) else 0.0


@router.get("/orgs/{org_login}/usage/actions", response_model=ActionsUsageResponse)
def org_actions_usage(
    response: Response,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    """GitHub Actions minutes used this billing month for the org.

    Needs the org Administration (read) permission, which Clevis doesn't request by default; a
    GitHub 403 becomes a 400 with a hint so the UI can hide the card. Served ``Cache-Control:
    no-store`` since billing data must never sit in a shared/browser cache (CWE-525).
    """
    try:
        token = resolve_org_token(
            db, org_id=ctx.org.id, account_login=ctx.org.github_login, client_token=x_github_token
        )
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    try:
        data = GitHubClient(token).request(
            "GET",
            f"/organizations/{ctx.org.github_login}/settings/billing/usage/summary",
            params={"year": now.year, "month": now.month, "product": "actions"},
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Clevis's GitHub App can't read this org's Actions billing — grant it "
                    "the org 'Administration' (plan) permission. See docs/self-hosting.md."
                ),
            ) from exc
        raise _github_error(exc) from exc
    except httpx.RequestError as exc:
        raise _github_error(exc) from exc

    if not isinstance(data, dict) or not isinstance(data.get("usageItems"), list):
        raise HTTPException(status_code=502, detail="Unexpected response from GitHub billing API")

    total = included = paid = 0.0
    breakdown: dict[str, float] = {}
    for item in data["usageItems"]:
        if not isinstance(item, dict):
            raise HTTPException(status_code=502, detail="Unexpected response from GitHub billing API")
        # The summary also carries Actions storage (unitType "GB"); count only minutes. GitHub's
        # unit-type casing isn't contractually fixed, so match loosely.
        if str(item.get("unitType", "")).lower() != "minutes":
            continue
        gross = _billing_num(item.get("grossQuantity"))
        total += gross
        included += _billing_num(item.get("discountQuantity"))
        paid += _billing_num(item.get("netQuantity"))
        sku = str(item.get("sku") or "actions")
        breakdown[sku] = breakdown.get(sku, 0.0) + gross

    response.headers["Cache-Control"] = "no-store"
    return ActionsUsageResponse(
        total_minutes_used=total,
        included_minutes_used=included,
        paid_minutes_used=paid,
        minutes_used_breakdown=breakdown,
    )


@router.get("/me/analytics/history", response_model=list[ScanHistoryEntry])
def personal_analytics_history(
    owner: str,
    trend_range: TrendRange | None = Query(None, alias="range"),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    scope = _user_history_scope(db, user, owner)
    if scope is None:
        raise HTTPException(status_code=403, detail="You don't have access to this owner's scan history")
    return scan_results_repo.list_recent(db, **_history_window(trend_range), **_scope_filters(scope, owner, user))


# Compliance export: scan history with per-check breakdown over an optional [since, until] window.
# Same access gating as the history endpoints; CSV is rendered client-side.

_EXPORT_MAX_ROWS = 5000


def _export_window(since: date | None, until: date | None) -> tuple[datetime | None, datetime | None]:
    if since is not None and until is not None and since > until:
        raise HTTPException(status_code=422, detail="`since` must not be after `until`")
    since_dt = datetime.combine(since, datetime.min.time(), tzinfo=timezone.utc) if since else None
    # `until` is an inclusive calendar day: widen to end of day.
    until_dt = (
        datetime.combine(until, datetime.max.time(), tzinfo=timezone.utc) if until else None
    )
    return since_dt, until_dt


def _build_export_response(rows: list[dict], limit: int) -> ScanExportResponse:
    # limit+1 distinguishes a full page from a truncated one; an export must never be silently partial.
    truncated = len(rows) > limit
    entries = rows[:limit]
    return ScanExportResponse(truncated=truncated, row_count=len(entries), entries=entries)


@router.get("/orgs/{org_login}/analytics/export", response_model=ScanExportResponse)
def org_analytics_export(
    since: date | None = None,
    until: date | None = None,
    limit: int = Query(_EXPORT_MAX_ROWS, ge=1, le=_EXPORT_MAX_ROWS),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    db: Session = Depends(get_db),
):
    since_dt, until_dt = _export_window(since, until)
    rows = scan_results_repo.list_for_export(
        db,
        owner=ctx.org.github_login,
        since=since_dt,
        until=until_dt,
        limit=limit,
        org_tenant_id=ctx.org.tenant_id,
    )
    return _build_export_response(rows, limit)


@router.get("/me/analytics/export", response_model=ScanExportResponse)
def personal_analytics_export(
    owner: str,
    since: date | None = None,
    until: date | None = None,
    limit: int = Query(_EXPORT_MAX_ROWS, ge=1, le=_EXPORT_MAX_ROWS),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    scope = _user_history_scope(db, user, owner)
    if scope is None:
        raise HTTPException(status_code=403, detail="You don't have access to this owner's scan history")
    since_dt, until_dt = _export_window(since, until)
    rows = scan_results_repo.list_for_export(
        db,
        since=since_dt,
        until=until_dt,
        limit=limit,
        # "own" scope: don't hand over scans other users (or an org) ran.
        **_scope_filters(scope, owner, user),
    )
    return _build_export_response(rows, limit)


# Overview cockpit: DB reads plus independent GitHub calls. Every GitHub helper is best-effort
# (degrading the response) except _safe_list_repos, since nothing is computable without repos.


def _safe_list_repos(owner: str, token: str, account_type: str = "Organization") -> list[dict]:
    client = GitHubClient(token)
    return list_owner_repos(client, owner, account_type)


def _owner_search_qualifier(owner: str, account_type: str) -> str:
    # GitHub search needs `user:` rather than `org:` to scope to a personal account's repos.
    return f"user:{owner}" if account_type == "User" else f"org:{owner}"


def _safe_member_count(owner: str, token: str, account_type: str = "Organization") -> tuple[int | None, bool]:
    """Returns (count, ok). count is None for a User-type owner (no members concept; ok=True).

    ok=False means the call failed and count is a fallback 0; callers must fold it into `degraded`."""
    if account_type == "User":
        return None, True
    try:
        client = GitHubClient(token)
        return len(client.request_paginated(f"/orgs/{owner}/members")), True
    except (httpx.HTTPStatusError, httpx.RequestError):
        return 0, False


def _record_cache_size(db: Session, tenant_id: int, total_bytes: int) -> None:
    """Best effort: a failed write must not fail the cockpit."""
    try:
        set_session_tenant(db, tenant_id)
        cache_size_repo.record(db, tenant_id, total_bytes)
    except Exception:
        db.rollback()
        logger.exception("could not record the cache size point for tenant %s", tenant_id)


def _cockpit_connected_tenant(db: Session, user_id: int, owner: str) -> int | None:
    # The cockpit is a personal endpoint (require_auth only), so `owner` may be any login the caller
    # has a token for. Without this membership check any caller could read another org's aggregate
    # data by naming its login; a connected installation alone isn't authorization.
    org = org_repo.get_by_login_ci(db, owner)
    if org is None:
        return None
    org = org_repo.ensure_tenant_linked(db, org)
    if tenant_repo.get_membership(db, org.tenant_id, user_id) is None:
        return None
    installation = installation_repo.get_for_org(db, org_id=org.id, account_login=owner)
    if installation is None or installation.installation_id is None:
        return None
    # Set RLS context for the tenant-scoped aggregate reads below, now that membership is confirmed.
    # resolve_owner_token itself doesn't set it (known gap in that helper).
    set_tenant_session_context(db, org.tenant_id, user_id)
    return org.tenant_id


def _safe_recent_events(
    db: Session, owner: str, token: str, tenant_id: int | None
) -> tuple[list[OrgEventSummary], bool]:
    """Returns (events, ok); ok=False means the fetch failed and events is a fallback []."""
    try:
        if tenant_id is not None:
            events = _fetch_events_from_repo_events(db, owner, tenant_id, per_page=10).events
        else:
            events = _cached_events(owner, token, per_page=10).events
        return [OrgEventSummary(**e.model_dump()) for e in events[:5]], True
    except (httpx.HTTPStatusError, httpx.RequestError, HTTPException):
        return [], False


_ACTIVITY_STALE_HOURS_DEFAULT = 6


def _activity_stale_hours() -> int:
    # Same config key and clamp as gap_heal_sweep._read_stale_hours, so "stale" means the same thing.
    raw = get_config("gap_heal_stale_hours", str(_ACTIVITY_STALE_HOURS_DEFAULT))
    try:
        return max(1, min(168, int(raw)))
    except ValueError:
        return _ACTIVITY_STALE_HOURS_DEFAULT


def _recent_events_staleness(db: Session, tenant_id: int) -> bool:
    """True if this tenant's activity cursor is older than gap_heal_stale_hours or never synced.

    Lets the UI label stale data as stale. Tenant context is already set by _cockpit_connected_tenant."""
    row = db.execute(
        text("SELECT last_synced_at FROM activity_sync_cursors WHERE tenant_id = :tenant_id"),
        {"tenant_id": tenant_id},
    ).fetchone()
    if row is None or row[0] is None:
        return True
    last_synced_at = row[0]
    if last_synced_at.tzinfo is None:
        last_synced_at = last_synced_at.replace(tzinfo=timezone.utc)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=_activity_stale_hours())
    return last_synced_at < cutoff


def _activity_incomplete_reason(db: Session, tenant_id: int | None) -> str | None:
    """Why this tenant's last event backfill could not read all the history, or None. Tenant context is already
    set by _cockpit_connected_tenant."""
    if tenant_id is None:
        return None
    return db.execute(
        text("SELECT incomplete_reason FROM activity_sync_cursors WHERE tenant_id = :tenant_id"),
        {"tenant_id": tenant_id},
    ).scalar()


def _cockpit_events_and_commit_activity(
    db: Session, owner: str, token: str, tenant_id: int | None, repo_names: list[str]
) -> tuple[list[OrgEventSummary], bool, bool, tuple[list[int], list[int], bool]]:
    # One call, not two gather entries: both branches read `db`, and a Session isn't safe to use
    # from two threads at once.
    recent_events, recent_events_ok = _safe_recent_events(db, owner, token, tenant_id)
    recent_events_stale = _recent_events_staleness(db, tenant_id) if tenant_id is not None else False
    if tenant_id is not None:
        commit_activity = (*_cockpit_commit_activity_from_aggregate(db, tenant_id), True)
    else:
        commit_activity = _safe_commit_activity_4w_and_heatmap_52w(owner, token, repo_names)
    return recent_events, not recent_events_ok, recent_events_stale, commit_activity


def _cockpit_commit_activity_from_aggregate(
    db: Session, tenant_id: int, human_only: bool = False
) -> tuple[list[int], list[int]]:
    """Same {4w, 52w} shape, approximated from repo_event_daily_counts' push counts across the tenant.

    ``human_only`` leaves out pushes by bot accounts (``count - bot_count``).
    Approximate since a push can carry multiple commits. Callers must set commit_activity_source="aggregate"."""
    today = datetime.now(timezone.utc).date()
    current_week_start = today - timedelta(days=(today.weekday() + 1) % 7)
    oldest_week_start = current_week_start - timedelta(weeks=51)

    rows = (
        db.query(
            RepoEventDailyCount.day,
            func.sum(RepoEventDailyCount.count - RepoEventDailyCount.bot_count if human_only else RepoEventDailyCount.count),
        )
        .filter(
            RepoEventDailyCount.tenant_id == tenant_id,
            RepoEventDailyCount.event_type == "push",
            RepoEventDailyCount.day >= oldest_week_start,
        )
        .group_by(RepoEventDailyCount.day)
        .all()
    )
    counts_by_day = {day: int(count) for day, count in rows}

    totals_52w = [
        sum(counts_by_day.get(oldest_week_start + timedelta(weeks=i, days=d), 0) for d in range(7))
        for i in range(52)
    ]
    return totals_52w[-4:], totals_52w


def _week_start(weeks_ago: int) -> date:
    today = datetime.now(timezone.utc).date()
    start_of_this_week = today - timedelta(days=today.weekday())
    return start_of_this_week - timedelta(weeks=weeks_ago)


def _search_count(client: GitHubClient, query: str) -> int:
    result = client.request("GET", "/search/issues", params={"q": query, "per_page": 1})
    return result.get("total_count", 0) if isinstance(result, dict) else 0


def _safe_open_pr_count(owner: str, token: str, account_type: str = "Organization") -> tuple[int, bool]:
    try:
        client = GitHubClient(token)
        qualifier = _owner_search_qualifier(owner, account_type)
        return _search_count(client, f"{qualifier} type:pr state:open"), True
    except (httpx.HTTPStatusError, httpx.RequestError):
        return 0, False


def _safe_pr_merge_rate_4w(owner: str, token: str, account_type: str = "Organization") -> tuple[list[PrWeekBucket], bool]:
    """(buckets, ok): ok=False means a search call failed, so the empty list is a fallback, not "no PRs"."""
    try:
        client = GitHubClient(token)
        qualifier = _owner_search_qualifier(owner, account_type)
        week_starts = [_week_start(weeks_ago) for weeks_ago in range(3, -1, -1)]
        with nullcontext(_GITHUB_FANOUT_POOL) as pool:
            futures = [
                (
                    start,
                    # Search date ranges are inclusive on both ends: +6 days keeps Monday..Sunday from
                    # sharing a day with the next week.
                    pool.submit(_search_count, client, f"{qualifier} type:pr created:{start}..{start + timedelta(days=6)}"),
                    pool.submit(_search_count, client, f"{qualifier} type:pr merged:{start}..{start + timedelta(days=6)}"),
                )
                for start in week_starts
            ]
            buckets = [
                PrWeekBucket(week=start.isoformat(), opened=opened_f.result(), merged=merged_f.result())
                for start, opened_f, merged_f in futures
            ]
            return buckets, True
    except (httpx.HTTPStatusError, httpx.RequestError):
        return [], False


def _week_total(week: dict) -> int:
    """Return a commit_activity week's total; raise AttributeError/TypeError on a malformed record.

    A malformed record must not coerce to 0 (looks like a real zero week). Rejects bool (an int
    subclass), fractional and negative counts, which list[int] can't represent faithfully."""
    total = week.get("total", 0)
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise TypeError(f"invalid week total: {total!r}")
    return total


def _safe_commit_activity_4w_and_heatmap_52w(
    owner: str, token: str, repo_names: list[str]
) -> tuple[list[int], list[int], bool]:
    # Both windows slice the same /stats/commit_activity response (52 weeks), so each repo is fetched once.
    # A failing repo is skipped and flips `ok`, so totals are an honest partial sum rather than "0 commits".
    client = GitHubClient(token)
    totals_4w = [0, 0, 0, 0]
    totals_52w = [0] * 52
    ok = True
    with nullcontext(_GITHUB_FANOUT_POOL) as pool:
        futures = [
            pool.submit(client.request, "GET", f"/repos/{owner}/{repo}/stats/commit_activity")
            for repo in repo_names[:_MAX_REPOS_FOR_AGGREGATES]
        ]
        for future in futures:
            try:
                weeks = future.result()
            except (httpx.HTTPStatusError, httpx.RequestError):
                ok = False
                continue
            if not isinstance(weeks, list):
                ok = False
                continue
            # A malformed record must not escape asyncio.gather and fail the whole cockpit. Accumulate
            # into a local delta so a mid-repo failure can't half-apply across the two arrays.
            try:
                delta_4w = [_week_total(week) for week in weeks[-4:]] if len(weeks) >= 4 else [0, 0, 0, 0]
                delta_52w = [_week_total(week) for week in weeks[-52:]] if len(weeks) >= 52 else [0] * 52
            except (AttributeError, TypeError):
                ok = False
                continue
            for i in range(4):
                totals_4w[i] += delta_4w[i]
            for i in range(52):
                totals_52w[i] += delta_52w[i]
    return totals_4w, totals_52w, ok


def _cache_entry_bytes(entry: dict) -> int:
    """Same contract as _week_total: raise on a malformed, bool, negative or fractional size."""
    size = entry.get("size_in_bytes", 0)
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise TypeError(f"invalid cache entry size: {size!r}")
    return size


def _safe_total_cache_bytes(owner: str, token: str, repo_names: list[str]) -> tuple[int, bool]:
    # Per-repo failures are caught in the loop, so no outer try/except.
    client = GitHubClient(token)
    total = 0
    ok = True
    with nullcontext(_GITHUB_FANOUT_POOL) as pool:
        futures = [
            pool.submit(client.request_paginated, f"/repos/{owner}/{repo}/actions/caches", None, "actions_caches")
            for repo in repo_names[:_MAX_REPOS_FOR_AGGREGATES]
        ]
        for future in futures:
            try:
                caches = future.result()  # every page: a repo with more than one page of caches is not understated
            except (httpx.HTTPStatusError, httpx.RequestError, TypeError, KeyError):
                ok = False
                continue
            if not isinstance(caches, list):
                ok = False
                continue
            # A malformed cache entry must degrade this one repo, not fail the whole cockpit.
            try:
                total += sum(_cache_entry_bytes(c) for c in caches)
            except (AttributeError, TypeError):
                ok = False
    return total, ok


def _milestone_state(due_on: str | None, progress_pct: float) -> str:
    if not due_on:
        return "on_track"
    try:
        due = datetime.fromisoformat(due_on.replace("Z", "+00:00"))
    except ValueError:
        return "on_track"
    now = datetime.now(timezone.utc)
    if due < now:
        return "overdue"
    if due - now < timedelta(days=7) and progress_pct < 70:
        return "at_risk"
    return "on_track"


def _safe_milestones(
    owner: str, token: str, repo_names: list[str]
) -> tuple[tuple[list[MilestoneSummary], list[AtRiskRepo]], bool]:
    """Each repo's open milestones, best-effort per repo so one broken repo doesn't blank the rest.
    Returns ((milestones, at_risk), ok); ok=False when any repo's read failed, so the result may be incomplete."""
    client = GitHubClient(token)
    milestones: list[MilestoneSummary] = []
    ok = True

    def _fetch(repo: str) -> list[dict] | None:
        try:
            return client.request("GET", f"/repos/{owner}/{repo}/milestones", params={"state": "open"})
        except (httpx.HTTPStatusError, httpx.RequestError):
            return None

    with nullcontext(_GITHUB_FANOUT_POOL) as pool:
        futures = {pool.submit(_fetch, repo): repo for repo in repo_names[:_MAX_REPOS_FOR_AGGREGATES]}
        for future, repo in futures.items():
            fetched = future.result()
            if fetched is None:
                ok = False
                continue
            for m in fetched:
                open_issues = m.get("open_issues", 0)
                closed_issues = m.get("closed_issues", 0)
                total = open_issues + closed_issues
                progress_pct = round((closed_issues / total) * 100, 1) if total else 0.0
                due_on = m.get("due_on")
                milestones.append(
                    MilestoneSummary(
                        repo=repo,
                        title=m.get("title", ""),
                        due_on=due_on,
                        open_issues=open_issues,
                        closed_issues=closed_issues,
                        progress_pct=progress_pct,
                        state=_milestone_state(due_on, progress_pct),
                    )
                )

    milestones.sort(key=lambda m: (m.due_on is None, m.due_on))

    at_risk_by_repo: dict[str, AtRiskRepo] = {}
    for m in milestones:
        if m.state == "on_track":
            continue
        severity = "critical" if m.state == "overdue" else "warning"
        reason = (
            f"Milestone '{m.title}' overdue"
            if m.state == "overdue"
            else f"Milestone '{m.title}' due soon at {m.progress_pct:.0f}% complete"
        )
        existing = at_risk_by_repo.get(m.repo)
        if existing is None:
            at_risk_by_repo[m.repo] = AtRiskRepo(repo=m.repo, reasons=[reason], severity=severity)
        else:
            existing.reasons.append(reason)
            if severity == "critical":
                existing.severity = "critical"

    at_risk_repos = sorted(at_risk_by_repo.values(), key=lambda r: r.severity != "critical")
    return (milestones[:10], at_risk_repos[:10]), ok


def _week_pr_cycle_time(client: GitHubClient, owner: str, start: date, account_type: str = "Organization") -> PrCycleTimeWeek:
    # closed_at approximates merge time (the search issues endpoint doesn't expose merged_at).
    # Search date qualifiers are inclusive at day granularity, so +6 days avoids double-counting.
    qualifier = _owner_search_qualifier(owner, account_type)
    result = client.request(
        "GET",
        "/search/issues",
        params={"q": f"{qualifier} type:pr merged:{start}..{start + timedelta(days=6)}", "per_page": 30},
    )
    items = result.get("items", []) if isinstance(result, dict) else []
    total = result.get("total_count", 0) if isinstance(result, dict) else 0
    incomplete = bool(result.get("incomplete_results")) if isinstance(result, dict) else False
    days: list[float] = []
    for item in items:
        try:
            created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            closed = datetime.fromisoformat(item["closed_at"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        days.append((closed - created).total_seconds() / 86400)
    avg_days = round(sum(days) / len(days), 1) if days else 0.0
    return PrCycleTimeWeek(week=start.isoformat(), avg_days=avg_days, partial=incomplete or total > len(items))


def _safe_pr_cycle_time_8w(owner: str, token: str, account_type: str = "Organization") -> tuple[list[PrCycleTimeWeek], bool]:
    """(weeks, ok): ok=False means a search call failed and the empty list is a fallback."""
    try:
        client = GitHubClient(token)
        week_starts = [_week_start(weeks_ago) for weeks_ago in range(7, -1, -1)]
        with nullcontext(_GITHUB_FANOUT_POOL) as pool:
            futures = [
                pool.submit(_week_pr_cycle_time, client, owner, start, account_type) for start in week_starts
            ]
            return [f.result() for f in futures], True
    except (httpx.HTTPStatusError, httpx.RequestError):
        return [], False


def _safe_release_cadence_4w(owner: str, token: str, repo_names: list[str]) -> tuple[list[int], bool]:
    """Weekly release counts across the org's repos for the last 4 weeks, as (totals, ok); ok=False when any
    repo's read failed, so the counts may be too low."""
    week_starts = [_week_start(weeks_ago) for weeks_ago in range(3, -1, -1)]
    totals = [0, 0, 0, 0]
    ok = True

    def _fetch(repo: str) -> list[dict] | None:
        try:
            client = GitHubClient(token)
            return client.request("GET", f"/repos/{owner}/{repo}/releases", params={"per_page": 20})
        except (httpx.HTTPStatusError, httpx.RequestError):
            return None

    with nullcontext(_GITHUB_FANOUT_POOL) as pool:
        futures = [pool.submit(_fetch, repo) for repo in repo_names[:_MAX_REPOS_FOR_AGGREGATES]]
        for future in futures:
            releases = future.result()
            if releases is None:
                ok = False
                continue
            if not isinstance(releases, list):
                continue
            for r in releases:
                published_at = r.get("published_at")
                if not published_at:
                    continue
                try:
                    published = datetime.fromisoformat(published_at.replace("Z", "+00:00")).date()
                except ValueError:
                    continue
                for i, start in enumerate(week_starts):
                    if start <= published < start + timedelta(days=7):
                        totals[i] += 1
                        break
    return totals, ok


def _has_automation_run(db: Session, user: UserOut, owner: str) -> bool | None:
    """Whether an automation has really run for the tenant this owner's audit rows are written under
    (the org's, for a member; otherwise the caller's personal one). None if it couldn't be read."""
    try:
        return audit_repo.has_any_action(db, audit_tenant(db, user.id, owner), audit_repo.AUTOMATION_RUN_ACTIONS)
    except Exception:
        db.rollback()
        logger.exception("could not read automation history for %s", owner)
        return None


def _cache_job_success_rate(
    db: Session, owner: str, user: UserOut | None = None, tenant_id: int | None = None
) -> float | None:
    """None (not 0.0) when the owner has no finished cache-clear jobs: "no data" is not a 0% rate."""
    jobs = job_repo.list_recent_by_type(db, job_type=_CACHE_JOB_TYPE, owner=owner,
        actor_user_id=user.id if user else None, actor_email=user.email if user else None,
        tenant_id=tenant_id, limit=20,
    )
    done = sum(1 for j in jobs if j["status"] == "done")
    failed = sum(1 for j in jobs if j["status"] == "failed")
    return done / (done + failed) if (done + failed) else None


@router.get("/me/analytics/cockpit/{owner}", response_model=CockpitResponse)
async def personal_analytics_cockpit(
    owner: Owner,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    try:
        token = await anyio.to_thread.run_sync(
            lambda: resolve_owner_token(db, user_id=user.id, owner=owner, client_token=x_github_token, for_scan=True)
        )
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    key = (user.id, owner, hashlib.sha256(token.encode()).hexdigest())
    now = time.monotonic()
    cached = _cockpit_cache.get(key)
    if cached and now - cached[0] < _COCKPIT_CACHE_TTL_SECONDS:
        return cached[1]
    # The caller's own token backs the read only when nothing else could (e.g. the installation token
    # could not be minted); what it can see is not the org's view, so it must not land in the org's history.
    response = await _build_cockpit(owner, user, db, token, record_history=token != x_github_token)
    if not response.degraded:
        _cockpit_cache[key] = (now, response)
    # Rotating installation tokens add a key each hour; sweep so the dict can't grow without bound.
    for stale in [k for k, (at, _) in list(_cockpit_cache.items()) if now - at >= _COCKPIT_CACHE_TTL_SECONDS]:
        _cockpit_cache.pop(stale, None)
    return response


async def _build_cockpit(owner: str, user: UserOut, db: Session, token: str, record_history: bool = True) -> CockpitResponse:

    # Establish tenant context BEFORE any tenant-scoped read: scan_results is FORCE RLS, so reading it
    # first returns nothing under enforced RLS.
    connected_tenant_id = await anyio.to_thread.run_sync(lambda: _cockpit_connected_tenant(db, user.id, owner))

    # Scan history is a local DB read, so it needs its own access gate (same as /me/analytics/history).
    # A caller with no claim still gets the rest of the cockpit, just no trend.
    def _scans_and_cache_job_rate() -> tuple[list[dict], float | None]:
        history_scope = _user_history_scope(db, user, owner)
        scans = (
            scan_results_repo.list_recent(db, limit=10, **_scope_filters(history_scope, owner, user))
            if history_scope is not None
            else []
        )
        # Same gate as the scan history: no claim on this owner, no rate. A caller whose only claim is a
        # scan of their own (no org membership) sees only the cache-clears they enqueued themselves.
        cache_rate = (
            None
            if history_scope is None
            else _cache_job_success_rate(
                db, owner,
                user=user if history_scope.kind == "own" else None,
                tenant_id=history_scope.org_tenant_id if history_scope.kind == "org" else None,
            )
        )
        return scans, cache_rate

    scans, cache_job_success_rate = await anyio.to_thread.run_sync(_scans_and_cache_job_rate)
    latest_score = scans[0]["score"] if scans else None
    scored_scans = [s for s in reversed(scans) if s["score"] is not None]
    score_trend = [s["score"] for s in scored_scans]
    score_trend_dates = [datetime.fromisoformat(s["created_at"]) for s in scored_scans if s["created_at"]]
    if len(score_trend_dates) != len(score_trend):  # a row without a timestamp: better no dates than misaligned ones
        score_trend_dates = []

    account_type = await _get_account_type(owner, token)
    try:
        repos = await anyio.to_thread.run_sync(lambda: _safe_list_repos(owner, token, account_type))
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc
    repo_names = [r["name"] for r in repos]
    activity_incomplete = await anyio.to_thread.run_sync(lambda: _activity_incomplete_reason(db, connected_tenant_id))

    (
        (member_count, member_count_ok),
        (recent_events, recent_events_degraded, recent_events_stale, (commit_activity_4w, commit_heatmap_52w, commit_activity_ok)),
        (open_pr_count, open_pr_count_ok),
        (pr_merge_rate_4w, pr_merge_rate_ok),
        (total_cache_size_bytes, cache_bytes_ok),
        ((milestones, at_risk_repos), milestones_ok),
        (pr_cycle_time_8w, pr_cycle_time_ok),
        (release_cadence_4w, release_cadence_ok),
    ) = await asyncio.gather(
        anyio.to_thread.run_sync(lambda: _safe_member_count(owner, token, account_type)),
        anyio.to_thread.run_sync(
            lambda: _cockpit_events_and_commit_activity(db, owner, token, connected_tenant_id, repo_names)
        ),
        anyio.to_thread.run_sync(lambda: _safe_open_pr_count(owner, token, account_type)),
        anyio.to_thread.run_sync(lambda: _safe_pr_merge_rate_4w(owner, token, account_type)),
        anyio.to_thread.run_sync(lambda: _safe_total_cache_bytes(owner, token, repo_names)),
        anyio.to_thread.run_sync(lambda: _safe_milestones(owner, token, repo_names)),
        anyio.to_thread.run_sync(lambda: _safe_pr_cycle_time_8w(owner, token, account_type)),
        anyio.to_thread.run_sync(lambda: _safe_release_cadence_4w(owner, token, repo_names)),
    )

    degraded = (
        not member_count_ok
        or not open_pr_count_ok
        or not cache_bytes_ok
        or not commit_activity_ok
        or recent_events_degraded
        or not pr_merge_rate_ok
        or not milestones_ok
        or not pr_cycle_time_ok
        or not release_cadence_ok
    )

    # Before the audit tenant is re-pointed below: today's total, for the Overview's growth chart.
    # Only a read that covered every repo is a comparable point.
    if (
        record_history
        and connected_tenant_id is not None
        and cache_bytes_ok
        and len(repo_names) <= _MAX_REPOS_FOR_AGGREGATES
    ):
        await anyio.to_thread.run_sync(lambda: _record_cache_size(db, connected_tenant_id, total_cache_size_bytes))

    # Last: audit_tenant re-points the RLS tenant context, which every read above has already finished with.
    has_automation_run = await anyio.to_thread.run_sync(lambda: _has_automation_run(db, user, owner))
    # The same heatmap without bot pushes, for the "Human activity only" toggle. Only the stored rollup knows who
    # pushed, so a live GitHub heatmap has none.
    commit_heatmap_52w_human = (
        await anyio.to_thread.run_sync(lambda: _cockpit_commit_activity_from_aggregate(db, connected_tenant_id, True)[1])
        if connected_tenant_id is not None
        else []
    )

    return CockpitResponse(
        repo_count=len(repos),
        member_count=member_count,
        latest_score=latest_score,
        score_trend=score_trend,
        score_trend_dates=score_trend_dates,
        recent_events=recent_events,
        open_pr_count=open_pr_count,
        pr_merge_rate_4w=pr_merge_rate_4w,
        commit_activity_4w=commit_activity_4w,
        commit_heatmap_52w=commit_heatmap_52w,
        commit_heatmap_52w_human=commit_heatmap_52w_human,
        total_cache_size_bytes=total_cache_size_bytes,
        cache_job_success_rate=cache_job_success_rate,
        at_risk_repos=at_risk_repos,
        milestones=milestones,
        pr_cycle_time_8w=pr_cycle_time_8w,
        release_cadence_4w=release_cadence_4w,
        commit_activity_source="aggregate" if connected_tenant_id is not None else "github",
        recent_events_source="aggregate" if connected_tenant_id is not None else "github",
        recent_events_stale=recent_events_stale,
        activity_history_incomplete=activity_incomplete,
        degraded=degraded,
        aggregate_repo_limit=_MAX_REPOS_FOR_AGGREGATES if len(repo_names) > _MAX_REPOS_FOR_AGGREGATES else None,
        has_automation_run=has_automation_run,
    )


# My View: the token owner's open PRs, review queue, assigned issues and recent runs. Search spans
# every repo the token can see, so only token resolution is scoped to `owner`.


def _my_login(client: GitHubClient, token: str, github_user_id: int | None) -> str | None:
    try:
        data = client.request("GET", "/user")
        return data.get("login") if isinstance(data, dict) else None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 403:
            # A real auth/server failure (not the expected installation-token 403); propagate rather
            # than masquerade as zero PRs/issues.
            raise
        # Installation tokens get a 403 on /user. Ask GitHub for the login of the account the Clevis user linked,
        # by its immutable id: the stored github_login can be stale after a rename, and the released name may now
        # belong to someone else, whose private items this token could then search. None if they never linked
        # GitHub or the account no longer exists.
        if github_user_id is None:
            return None
        return github_app.get_user_login_by_id(token, github_user_id)


async def _resolve_my_login(db: Session, user: UserOut, client: GitHubClient, token: str) -> str | None:
    """`_my_login` off the event loop, with a GitHub failure on /user answered like the search call that follows it
    (400 for a rejected token, 503 for an unreachable GitHub) instead of escaping as a 500."""
    def lookup() -> str | None:
        github_user_id = db.query(User.github_user_id).filter(User.id == user.id).scalar()
        return _my_login(client, token, github_user_id)

    try:
        return await anyio.to_thread.run_sync(lookup)
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc


def _search_items(client: GitHubClient, query: str, per_page: int = 10, sort_oldest: bool = False) -> list[dict]:
    params: dict = {"q": query, "per_page": per_page}
    if sort_oldest:
        params.update(sort="created", order="asc")
    try:
        result = client.request("GET", "/search/issues", params=params)
        return result.get("items", []) if isinstance(result, dict) else []
    except (httpx.HTTPStatusError, httpx.RequestError):
        return []


def _search_with_total(
    client: GitHubClient, query: str, per_page: int = 10, sort_oldest: bool = False
) -> tuple[list[dict], int, bool]:
    """(items, GitHub's total_count, ok). ok=False means the search itself failed (rate limit, 5xx),
    which callers must not present as "zero results"."""
    params: dict = {"q": query, "per_page": per_page}
    if sort_oldest:
        params.update(sort="created", order="asc")
    else:
        params.update(sort="updated", order="desc")
    try:
        result = client.request("GET", "/search/issues", params=params)
    except (httpx.HTTPStatusError, httpx.RequestError):
        return [], 0, False
    if not isinstance(result, dict):
        return [], 0, False
    items = result.get("items", [])
    return items, max(int(result.get("total_count", len(items)) or 0), len(items)), True


# A completed check run only counts as green when it ended in one of these; failure, timed_out,
# cancelled, action_required, startup_failure, stale all mean the PR is not mergeable-green.
_PASSING_CONCLUSIONS = {"success", "neutral", "skipped"}
# Each PR costs three GitHub calls (head sha, check runs, legacy commit status), and the inbox lists
# only this many, so only this many are fetched (and therefore every listed PR has a CI state).
_MAX_PRS_FOR_CI = 5
_CHECK_RUNS_PER_PAGE = 100


def _pr_ci_status(client: GitHubClient, repository: str, number: int) -> str:
    """CI state of a PR's head commit from its check runs and its legacy commit statuses:
    failing > pending > passing. "unknown" on any error, with no CI evidence at all, or when the
    check runs were truncated at one page and nothing in that page failed."""
    try:
        pr = client.request("GET", f"/repos/{repository}/pulls/{number}")
        sha = ((pr or {}).get("head") or {}).get("sha") if isinstance(pr, dict) else None
        if not sha:
            return "unknown"
        runs_data = client.request(
            "GET", f"/repos/{repository}/commits/{sha}/check-runs", params={"per_page": _CHECK_RUNS_PER_PAGE}
        )
        status_data = client.request("GET", f"/repos/{repository}/commits/{sha}/status")
    except (httpx.HTTPStatusError, httpx.RequestError):
        return "unknown"
    runs = runs_data.get("check_runs", []) if isinstance(runs_data, dict) else []
    truncated = isinstance(runs_data, dict) and int(runs_data.get("total_count", 0) or 0) > len(runs)
    statuses = status_data if isinstance(status_data, dict) else {}
    state = statuses.get("state") if statuses.get("statuses") else None  # "state" defaults to pending when empty

    if any(r.get("status") == "completed" and r.get("conclusion") not in _PASSING_CONCLUSIONS for r in runs) or state in (
        "failure",
        "error",
    ):
        return "failing"
    if truncated:
        return "unknown"
    if any(r.get("status") != "completed" for r in runs) or state == "pending":
        return "pending"
    return "passing" if runs or state == "success" else "unknown"


def _with_ci_status(client: GitHubClient, prs: list[PRSummary]) -> list[PRSummary]:
    head = prs[:_MAX_PRS_FOR_CI]
    if not head:
        return prs
    with ThreadPoolExecutor(max_workers=_MAX_PRS_FOR_CI) as pool:
        statuses = list(pool.map(lambda pr: _pr_ci_status(client, pr.repository, pr.number), head))
    return [pr.model_copy(update={"ci_status": s}) for pr, s in zip(head, statuses)] + prs[_MAX_PRS_FOR_CI:]


def _pr_summaries(items: list[dict]) -> list[PRSummary]:
    return [
        PRSummary(
            number=i["number"],
            title=i.get("title", ""),
            repository=i.get("repository_url", "").split("/repos/")[-1],
            html_url=i.get("html_url", ""),
            updated_at=i["updated_at"],
            created_at=i.get("created_at"),
        )
        for i in items
        if "number" in i and "updated_at" in i
    ]


def _issue_summaries(items: list[dict]) -> list[IssueSummary]:
    return [
        IssueSummary(
            number=i["number"],
            title=i.get("title", ""),
            repository=i.get("repository_url", "").split("/repos/")[-1],
            html_url=i.get("html_url", ""),
            updated_at=i["updated_at"],
        )
        for i in items
        if "number" in i and "updated_at" in i
    ]


@router.get("/me/github/my-view", response_model=MyViewResponse)
async def my_view(
    owner: str,
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    try:
        token = await anyio.to_thread.run_sync(
            lambda: resolve_owner_token(db, user_id=user.id, owner=owner, client_token=x_github_token)
        )
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    client = GitHubClient(token)
    login = await _resolve_my_login(db, user, client, token)
    if login is None:
        return MyViewResponse(identity_unresolved=True)

    (my_prs_search, reviews_search, issues_search) = await asyncio.gather(
        anyio.to_thread.run_sync(lambda: _search_with_total(client, f"is:pr is:open author:{login}", per_page=_MAX_PRS_FOR_CI)),
        anyio.to_thread.run_sync(
            lambda: _search_with_total(client, f"is:pr is:open review-requested:{login}", sort_oldest=True)
        ),
        anyio.to_thread.run_sync(lambda: _search_with_total(client, f"is:issue is:open assignee:{login}")),
    )
    my_open_prs = await anyio.to_thread.run_sync(lambda: _with_ci_status(client, _pr_summaries(my_prs_search[0])))

    return MyViewResponse(
        my_open_prs=my_open_prs,
        review_requests=_pr_summaries(reviews_search[0]),
        assigned_issues=_issue_summaries(issues_search[0]),
        my_open_prs_total=my_prs_search[1],
        review_requests_total=reviews_search[1],
        assigned_issues_total=issues_search[1],
        incomplete=not (my_prs_search[2] and reviews_search[2] and issues_search[2]),
    )


# My PRs / My Reviews / My Issues: paginated lists (via search total_count), separate from
# my_view's fixed top-10 widget.

# GitHub search only returns the first 1000 results; pages beyond that 422, so short-circuit to empty.
_MAX_SEARCH_RESULTS = 1000


def _search_items_page(
    client: GitHubClient, query: str, page: int, per_page: int, sort_oldest: bool = False
) -> tuple[list[dict], int]:
    params: dict = {"q": query, "per_page": per_page, "page": page}
    if sort_oldest:
        params.update(sort="created", order="asc")
    else:
        params.update(sort="updated", order="desc")
    # A failed search (rate limit, 403, 5xx, network) raises: answering an empty page would tell the user
    # their review queue is empty. The caller turns it into an HTTP error the UI shows with a retry.
    result = client.request("GET", "/search/issues", params=params)
    if not isinstance(result, dict):
        return [], 0
    return result.get("items", []), result.get("total_count", 0)


async def _my_items_list(
    db: Session,
    user: UserOut,
    owner: str,
    x_github_token: str | None,
    query_template: str,
    mapper,
    response_cls,
    page: int,
    per_page: int,
    sort_oldest: bool = False,
):
    try:
        token = await anyio.to_thread.run_sync(
            lambda: resolve_owner_token(db, user_id=user.id, owner=owner, client_token=x_github_token)
        )
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    client = GitHubClient(token)
    login = await _resolve_my_login(db, user, client, token)
    if login is None:
        return response_cls(page=page, per_page=per_page, identity_unresolved=True)
    query = query_template.format(login=login)
    # Beyond the reachable window GitHub rejects the page, so ask for the first result only: its total_count
    # still tells us whether the 1000 cap truncated anything, and page math stays consistent.
    in_window = (page - 1) * per_page < _MAX_SEARCH_RESULTS
    try:
        items_raw, total_count = await anyio.to_thread.run_sync(
            lambda: _search_items_page(client, query, page if in_window else 1, per_page if in_window else 1, sort_oldest)
        )
        if not in_window:
            items_raw = []
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _github_error(exc) from exc
    # Cap the reported total to what's reachable so the UI's Next button disables at the true boundary.
    return response_cls(
        items=mapper(items_raw),
        total_count=min(total_count, _MAX_SEARCH_RESULTS),
        page=page,
        per_page=per_page,
        truncated=total_count > _MAX_SEARCH_RESULTS,
    )


@router.get("/me/github/my-prs", response_model=MyPrListResponse)
async def my_prs(
    owner: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    return await _my_items_list(
        db, user, owner, x_github_token, "is:pr is:open author:{login}", _pr_summaries, MyPrListResponse, page, per_page
    )


@router.get("/me/github/my-reviews", response_model=MyPrListResponse)
async def my_reviews(
    owner: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    return await _my_items_list(
        db,
        user,
        owner,
        x_github_token,
        "is:pr is:open review-requested:{login}",
        _pr_summaries,
        MyPrListResponse,
        page,
        per_page,
        sort_oldest=True,
    )


@router.get("/me/github/my-issues", response_model=MyIssueListResponse)
async def my_issues(
    owner: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
    x_github_token: str | None = Header(default=None),
):
    return await _my_items_list(
        db,
        user,
        owner,
        x_github_token,
        "is:issue is:open assignee:{login}",
        _issue_summaries,
        MyIssueListResponse,
        page,
        per_page,
    )
