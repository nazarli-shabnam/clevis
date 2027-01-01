"""API tokens for CI, the machine score endpoints they unlock, and the opt-in score badge.

Tokens are org-scoped and cannot change configuration: they can read scores and alert counts, and trigger
a fresh scan. A scan only reads GitHub, but it does store a score snapshot (feeding the badge, the score
API and trend history) and can send score-drop alerts, so "read" is a scope name, not a promise that
nothing is written. Scans are single-flight per org and reused for a short window (see ``run_scan``).
"""

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.api_token_auth import require_scope
from src.core.auth import UserOut, require_auth
from src.core.db import Membership, User, get_db, release_connection, set_session_tenant
from src.core.path_params import RowId
from src.core.rate_limit import check_account_rate_limit
from src.core.rbac import OrgContext, require_org_role
from src.repositories import api_token_repo, audit_repo, org_repo, scan_results_repo, tenant_repo
from src.repositories.api_token_repo import ResolvedToken
from src.routers.analytics import _run_overview
from src.services import alert_summary, waivers
from src.services.scan_service import persist_scan_and_alert
from src.schemas.api_token import (
    AlertSummaryOut,
    ApiTokenCreate,
    ApiTokenCreated,
    ApiTokenOut,
    ApiTokenPolicy,
    BadgeSettings,
    ScoreCheck,
    ScoreOut,
)
from src.services.analytics_service import org_scores_hygiene, org_scoring_exclusions
from src.services.stored_identity import load_stored_identity
from src.services.token_resolution import NoGitHubTokenAvailable, resolve_org_token

router = APIRouter()
logger = logging.getLogger(__name__)

_MAX_TOKENS_PER_ORG = 20

# A scan costs hundreds of GitHub calls under the org's shared installation token. One that finished
# within this window is returned instead of running another, so a looping or parallel CI job can't
# burn the org's rate limit.
_SCAN_REUSE_SECONDS = 60
# ponytail: per-process lock, so N API replicas allow N concurrent scans per org; a Redis/advisory
# lock if replicas ever matter. One entry per org that ever scanned, so it can't grow unboundedly.
_scan_locks: dict[str, asyncio.Lock] = {}


def _with_current_waivers(db: Session, token: ResolvedToken, scan: dict) -> dict:
    """Recheck stamped failures against current waiver coverage, including scope edits, revocations and expiry."""
    org = org_repo.get_by_id(db, token.org_id)
    return waivers.refresh_lapsed(db, token.tenant_id, scan, score_hygiene=org_scores_hygiene(org))


def _recent_scan(db: Session, token: ResolvedToken) -> dict | None:
    scan = scan_results_repo.latest_with_checks(db, token.org_login, token.tenant_id)
    if scan is None or not scan["scanned_at"]:
        return None
    age = datetime.now(timezone.utc) - datetime.fromisoformat(scan["scanned_at"])
    return _with_current_waivers(db, token, scan) if age.total_seconds() < _SCAN_REUSE_SECONDS else None


# --- token management (org admins, session auth) ---

@router.get("/orgs/{org_login}/api-tokens", response_model=list[ApiTokenOut])
def list_tokens(ctx: OrgContext = Depends(require_org_role(min_role="admin")), db: Session = Depends(get_db)):
    members = {
        uid
        for (uid,) in db.query(Membership.user_id)
        .join(User, User.id == Membership.user_id)
        .filter(Membership.tenant_id == ctx.org.tenant_id, User.disabled_at.is_(None))
    }
    out = []
    for row in api_token_repo.list_for_tenant(db, ctx.org.tenant_id):
        item = ApiTokenOut.model_validate(row)
        item.creator_left = row.creator_departed_at is not None or (
            row.created_by_user_id is not None and row.created_by_user_id not in members
        )
        out.append(item)
    return out


@router.get("/orgs/{org_login}/api-token-policy", response_model=ApiTokenPolicy)
def get_token_policy(ctx: OrgContext = Depends(require_org_role(min_role="admin"))):
    return ApiTokenPolicy(revoke_on_creator_leave=ctx.org.revoke_tokens_on_creator_leave)


@router.put("/orgs/{org_login}/api-token-policy", response_model=ApiTokenPolicy)
def set_token_policy(
    body: ApiTokenPolicy,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    turned_on = body.revoke_on_creator_leave and not ctx.org.revoke_tokens_on_creator_leave
    ctx.org.revoke_tokens_on_creator_leave = body.revoke_on_creator_leave
    payload = {"revoke_on_creator_leave": body.revoke_on_creator_leave}
    if turned_on:
        # Departures before now were never seen by the per-removal revoke, so catch up once (same transaction).
        payload["revoked_existing"] = api_token_repo.revoke_for_departed_creators(db, ctx.org.tenant_id)
    audit_repo.write(
        db,
        actor=user.email,
        action="api_token_policy.updated",
        target=ctx.org.github_login,
        payload=payload,
        tenant_id=ctx.org.tenant_id,
        commit=False,
    )
    db.commit()
    return body


@router.post("/orgs/{org_login}/api-tokens", response_model=ApiTokenCreated, status_code=status.HTTP_201_CREATED)
def create_token(
    body: ApiTokenCreate,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    # Serialize creations per tenant for this transaction, so two concurrent requests can't both read a
    # count under the cap and both insert past it (same as waivers).
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('api_tokens'), :t)"), {"t": ctx.org.tenant_id})
    active = [
        t
        for t in api_token_repo.list_for_tenant(db, ctx.org.tenant_id)
        if t.revoked_at is None and (t.expires_at is None or t.expires_at > now)
    ]
    if len(active) >= _MAX_TOKENS_PER_ORG:
        raise HTTPException(status_code=409, detail=f"At most {_MAX_TOKENS_PER_ORG} active tokens per organization")
    if ctx.org.revoke_tokens_on_creator_leave:
        # Lock the creator's membership row: a removal that commits first is seen here (no row), and one that
        # waits on this lock runs its revoke sweep after this token is inserted, so it is swept too.
        if tenant_repo.get_membership(db, ctx.org.tenant_id, user.id, for_update=True) is None:
            raise HTTPException(status_code=403, detail="You are no longer a member of this organization")
    row, token = api_token_repo.create(
        db,
        tenant_id=ctx.org.tenant_id,
        name=body.name,
        created_by=user.email,
        created_by_user_id=user.id,
        expires_in_days=body.expires_in_days,
    )
    audit_repo.write(
        db,
        actor=user.email,
        action="api_token.created",
        target=ctx.org.github_login,
        payload={
            "token_id": row.id,
            "name": body.name,
            "prefix": row.prefix,
            "scope": row.scope,
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        },
        tenant_id=ctx.org.tenant_id,
        commit=False,
    )
    db.commit()
    db.refresh(row)
    return ApiTokenCreated(**ApiTokenOut.model_validate(row).model_dump(), token=token)


@router.delete("/orgs/{org_login}/api-tokens/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_token(
    token_id: RowId,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    row = api_token_repo.get(db, ctx.org.tenant_id, token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Token not found")
    if row.revoked_at is None:
        db.execute(text("UPDATE api_tokens SET revoked_at = now() WHERE id = :id"), {"id": row.id})
        audit_repo.write(
            db,
            actor=user.email,
            action="api_token.revoked",
            target=ctx.org.github_login,
            payload={"token_id": row.id, "name": row.name, "prefix": row.prefix},
            tenant_id=ctx.org.tenant_id,
            commit=False,
        )
        db.commit()


# --- machine endpoints (bearer token) ---

def _scan_age_seconds(scanned_at: str | None) -> int | None:
    if not scanned_at:
        return None
    return max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(scanned_at)).total_seconds()))


def _score_out(org_login: str, scan: dict, *, reused: bool, target_score: int | None) -> ScoreOut:
    lift = waivers.waiver_lift(scan) if any(isinstance(c, dict) and c.get("waived") for c in scan["checks"]) else None
    return ScoreOut(
        target_score=target_score,
        score_without_waivers=None if lift is None else scan["score"] - lift,
        waivers_add=lift,
        org=org_login,
        score=scan["score"],
        total_checks=scan["total_checks"],
        failed_checks=scan["failed_checks"],
        scanned_at=scan["scanned_at"],
        reused=reused,
        scan_age_seconds=_scan_age_seconds(scan["scanned_at"]),
        checks=[
            ScoreCheck(
                id=str(c.get("id", "")),
                title=str(c.get("title", "")),
                status=str(c.get("status", "")),
                waived=bool(c.get("waived")),
                scored=c.get("scored", True) is not False,
            )
            for c in scan["checks"]
            if isinstance(c, dict)
        ],
    )


def _own_org(org_login: str, token: ResolvedToken) -> None:
    # 404 (not 403) so a token can't be used to probe which other orgs exist.
    if org_login.lower() != token.org_login.lower():
        raise HTTPException(status_code=404, detail="Organization not found")


@router.get(
    "/api/v1/orgs/{org_login}/score",
    response_model=ScoreOut,
    summary="Latest security score",
    description="The newest stored scan of the token's organization, with waivers applied as of now. "
    "404 when the organization has never been scanned; run `POST /api/v1/orgs/{org}/scan` first.",
    openapi_extra={"x-required-scope": "read"},
)
def latest_score(org_login: str, token: ResolvedToken = Depends(require_scope("read")), db: Session = Depends(get_db)):
    _own_org(org_login, token)
    scan = scan_results_repo.latest_with_checks(db, token.org_login, token.tenant_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="No scan yet; run one with POST /api/v1/orgs/{org}/scan")
    target = org_repo.get_by_id(db, token.org_id).target_score
    return _score_out(token.org_login, _with_current_waivers(db, token, scan), reused=True, target_score=target)


@router.get(
    "/api/v1/orgs/{org_login}/alerts/summary",
    response_model=AlertSummaryOut,
    summary="Open and overdue security alerts",
    description="Dependabot and code scanning counts by severity for the token's organization. "
    "Each kind requires a fresh listing for every repository known from alert syncs or open alerts. "
    "If coverage is missing or stale, synced is false and severities is null for that kind.",
    openapi_extra={"x-required-scope": "read"},
)
def alerts_summary(org_login: str, token: ResolvedToken = Depends(require_scope("read")), db: Session = Depends(get_db)):
    _own_org(org_login, token)
    return {"org": token.org_login, "kinds": alert_summary.by_kind(db, token.tenant_id, datetime.now(timezone.utc))}


def build_token_openapi(app) -> dict:
    """OpenAPI document of only the routes an API token can call (``/api/v1/...``): the full schema stays off,
    so nothing else about the API surface is published. Built once per process."""
    global _token_openapi
    if _token_openapi is None:
        from fastapi.openapi.utils import get_openapi

        routes = [r for r in app.routes if getattr(r, "path", "").startswith("/api/v1/") and getattr(r, "include_in_schema", True)]
        doc = get_openapi(title="Clevis API (API tokens)", version=app.version, routes=routes)
        doc["components"].setdefault("securitySchemes", {})["bearerToken"] = {
            "type": "http",
            "scheme": "bearer",
            "description": "An API token created under Settings -> API tokens.",
        }
        for methods in doc["paths"].values():
            for operation in methods.values():
                operation["security"] = [{"bearerToken": []}]
        _token_openapi = doc
    return _token_openapi


_token_openapi: dict | None = None


@router.get("/api/v1/openapi.json", include_in_schema=False)
def token_openapi(request: Request):
    """The trimmed OpenAPI reference for API-token holders (public: it describes only the token routes)."""
    return build_token_openapi(request.app)


_RELEASE_LIMITER = anyio.CapacityLimiter(8)


async def _release(db: Session) -> None:
    await anyio.to_thread.run_sync(release_connection, db, limiter=_RELEASE_LIMITER)


@router.post(
    "/api/v1/orgs/{org_login}/scan",
    response_model=ScoreOut,
    summary="Run a security scan",
    description="Scans the token's organization and stores the result (which feeds the badge, the trend and "
    "score-drop alerts). A scan less than 60 seconds old is returned instead of starting another "
    "(`reused: true`), and concurrent calls for one organization queue behind the running scan.",
    openapi_extra={"x-required-scope": "read"},
)
async def run_scan(org_login: str, token: ResolvedToken = Depends(require_scope("read")), db: Session = Depends(get_db)):
    _own_org(org_login, token)
    # Auth left a transaction open on this connection. Hand it back before queueing, so callers waiting
    # on the lock hold no pooled connection; each step below reconnects with the tenant context set.
    # Both are database round trips, so they run off the event loop like every other DB step here.
    await _release(db)
    # Callers queue behind an in-flight scan, then find its result as the "recent" one and return it.
    async with _scan_locks.setdefault(token.org_login.lower(), asyncio.Lock()):

        def _recent() -> tuple[dict | None, int | None]:
            set_session_tenant(db, token.tenant_id)
            return _recent_scan(db, token), org_repo.get_by_id(db, token.org_id).target_score

        recent, target = await anyio.to_thread.run_sync(_recent)
        if recent is not None:
            return _score_out(token.org_login, recent, reused=True, target_score=target)
        return await _scan_and_record(token, db)


async def _scan_and_record(token: ResolvedToken, db: Session) -> ScoreOut:
    try:
        github_token = await anyio.to_thread.run_sync(
            lambda: resolve_org_token(
                db, org_id=token.org_id, account_login=token.org_login, client_token=None, for_scan=True
            )
        )
    except NoGitHubTokenAvailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    org = await anyio.to_thread.run_sync(lambda: org_repo.get_by_id(db, token.org_id))
    stored_identity = await anyio.to_thread.run_sync(lambda: load_stored_identity(db, token.tenant_id))
    score_hygiene = org_scores_hygiene(org)
    exclude_repos = org_scoring_exclusions(org)
    # No DB connection is held across the GitHub calls (hundreds of them); see release_connection.
    await _release(db)
    result = await _run_overview(
        token.org_login, github_token, score_hygiene=score_hygiene, stored_identity=stored_identity,
        exclude_repos=exclude_repos,
    )
    await anyio.to_thread.run_sync(set_session_tenant, db, token.tenant_id)

    # Attributes the scan, and any alert it triggers, to this token rather than to "system".
    actor = f"api_token:{token.token_id}"

    # One thread for the whole DB sequence: a Session is not safe to share between threads at once,
    # and these steps depend on each other anyway.
    def _record_and_notify() -> tuple[dict, int | None]:
        set_session_tenant(db, token.tenant_id)
        previous = persist_scan_and_alert(
            db, org_repo.get_by_id(db, token.org_id), result, token.tenant_id, actor=actor
        )
        # The scan is already stored (and any alert sent); a failing audit write must not 500 it, or a CI
        # retry would just scan twice.
        try:
            audit_repo.write(
                db,
                actor=actor,
                action="api_token.scan",
                target=token.org_login,
                payload={
                    "token_id": token.token_id,
                    "score": result["score"],
                    "previous_score": previous["score"] if previous else None,
                },
                tenant_id=token.tenant_id,
            )
        except Exception:
            db.rollback()
            logger.exception("could not audit the api-token scan for %s", token.org_login)
        scan = scan_results_repo.latest_with_checks(db, token.org_login, token.tenant_id)
        # Read after the scan: an admin may have changed the target while it ran.
        return scan, org_repo.get_by_id(db, token.org_id).target_score

    scan, target = await anyio.to_thread.run_sync(_record_and_notify)
    return _score_out(token.org_login, scan, reused=False, target_score=target)


# --- badge (opt-in, public) ---

@router.get("/orgs/{org_login}/badge", response_model=BadgeSettings)
def get_badge_setting(ctx: OrgContext = Depends(require_org_role(min_role="admin"))):
    return BadgeSettings(enabled=ctx.org.badge_enabled)


@router.put("/orgs/{org_login}/badge", response_model=BadgeSettings)
def set_badge_setting(
    body: BadgeSettings,
    ctx: OrgContext = Depends(require_org_role(min_role="admin")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    ctx.org.badge_enabled = body.enabled
    audit_repo.write(
        db,
        actor=user.email,
        action="badge.enabled" if body.enabled else "badge.disabled",
        target=ctx.org.github_login,
        payload={},
        tenant_id=ctx.org.tenant_id,
        commit=False,
    )
    db.commit()
    # Drop this process's cached answer so opting out takes effect at once here (other replicas
    # keep serving theirs for up to _BADGE_CACHE_TTL_SECONDS).
    _badge_invalidate(ctx.org.github_login)
    return BadgeSettings(enabled=body.enabled)


_BADGE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="20" role="img" aria-label="security score: {label}">'
    '<rect width="{lw}" height="20" fill="#555"/><rect x="{lw}" width="{vw}" height="20" fill="{color}"/>'
    '<g fill="#fff" font-family="Verdana,DejaVu Sans,sans-serif" font-size="11" text-anchor="middle">'
    '<text x="{lx}" y="14">security</text><text x="{vx}" y="14">{label}</text></g></svg>'
)


def _age_label(scanned_at: datetime, now: datetime | None = None) -> str:
    if scanned_at.tzinfo is None:
        scanned_at = scanned_at.replace(tzinfo=timezone.utc)
    seconds = max(0, int(((now or datetime.now(timezone.utc)) - scanned_at).total_seconds()))
    if seconds >= 86400:
        return f"{seconds // 86400}d ago"
    if seconds >= 3600:
        return f"{seconds // 3600}h ago"
    return "just now"


def _badge_svg(score: int | None, scanned_at: datetime | None = None, *, with_age: bool = False) -> str:
    """The badge image. No score (enabled but never scanned, or the newest scan assessed nothing) is a grey
    "unknown" badge, still a valid image; ``with_age`` appends how long ago the shown score was produced."""
    if score is None:
        label, color = "unknown", "#9f9f9f"
    else:
        label = f"{score} - {_age_label(scanned_at)}" if with_age and scanned_at is not None else str(score)
        color = "#4c1" if score >= 90 else "#dfb317" if score >= 70 else "#e05d44"
    lw, vw = 62, 14 + 7 * len(label)
    return _BADGE.format(w=lw + vw, lw=lw, vw=vw, color=color, label=label, lx=lw // 2, vx=lw + vw // 2)


# The badge is unauthenticated, so reads are cached per login (including "no badge") and only cache
# misses, which hit the database, are rate limited. Per-process: with several API replicas each keeps
# its own cache and budget. Bounded so a stream of random logins can't grow it without limit.
_BADGE_CACHE_TTL_SECONDS = 60
_BADGE_CACHE_MAX_ENTRIES = 1024
_BADGE_MISS_LIMIT_PER_MINUTE = 60
# (score or None for "enabled, nothing scored", when the shown scan was taken), or None for "no badge".
_BadgeState = tuple[int | None, datetime | None]
_badge_cache: dict[str, tuple[float, "_BadgeState | None"]] = {}
# Guards the cache and `_badge_epoch`. The epoch is bumped by every invalidation; a lookup records it
# before reading the database and only stores its answer if it is unchanged afterwards, so a read that
# started before an opt-out cannot write the pre-opt-out score back after the entry was dropped. One
# counter for all logins is deliberate: a change elsewhere only makes an in-flight lookup skip caching.
_badge_lock = threading.Lock()
_badge_epoch = 0


def _badge_invalidate(org_login: str) -> None:
    global _badge_epoch
    with _badge_lock:
        _badge_epoch += 1
        _badge_cache.pop(org_login.lower(), None)


def _current_badge_score(db: Session, row) -> int | None:
    """The newest score after checking existing stamps for scope edits, expiry and revocation. The
    waiver table is tenant-scoped, so it is only read (under that tenant) when the scan carries a waived stamp."""
    if row is None:
        return None
    try:
        checks = json.loads(row.checks_json or "[]")
    except ValueError:
        return row.score
    if not isinstance(checks, list) or not any(isinstance(c, dict) and c.get("waived") for c in checks):
        return row.score
    set_session_tenant(db, row.tenant_id)
    org = org_repo.get_by_id(db, row.org_id)
    scan = {"score": row.score, "total_checks": 0, "failed_checks": 0, "checks": checks}
    return waivers.refresh_lapsed(db, row.tenant_id, scan, score_hygiene=org_scores_hygiene(org))["score"]


def _badge_state(db: Session, request: Request, org_login: str) -> "_BadgeState | None":
    """``None`` for a disabled badge or an unknown org (404), else the score (``None`` when nothing was scored yet)
    and when it was scanned."""
    key = org_login.lower()
    with _badge_lock:
        hit = _badge_cache.get(key)
        epoch = _badge_epoch
    if hit is not None and time.monotonic() - hit[0] < _BADGE_CACHE_TTL_SECONDS:
        return hit[1]
    # Keyed by client IP alone (not path): a per-path key would let a caller dodge the limit by
    # cycling through org names.
    ip = request.client.host if request.client else "unknown"
    check_account_rate_limit(f"badge:{ip}", max_requests=_BADGE_MISS_LIMIT_PER_MINUTE)
    row = db.execute(
        text("SELECT org_id, tenant_id, score, checks_json, scanned_at FROM public_badge_state(:login)"), {"login": org_login}
    ).first()
    state = None if row is None else (_current_badge_score(db, row), getattr(row, "scanned_at", None))
    with _badge_lock:
        if epoch == _badge_epoch:
            if len(_badge_cache) >= _BADGE_CACHE_MAX_ENTRIES:
                _badge_cache.clear()
            _badge_cache[key] = (time.monotonic(), state)
    return state


@router.get("/badges/{org_login}/score.svg")
def score_badge(org_login: str, request: Request, age: bool = False, db: Session = Depends(get_db)):
    # Disabled and unknown orgs look identical (404), so the badge can't be used to discover which orgs exist or
    # have opted out. An org that enabled its badge but has no score yet gets a valid "unknown" image instead of a
    # broken one: it opted in to being public, and the image says nothing but that. ``?age=1`` adds how long ago the
    # score was produced. Only the bare score and its age ever leave this endpoint.
    state = _badge_state(db, request, org_login)
    if state is None:
        raise HTTPException(status_code=404, detail="Not found")
    score, scanned_at = state
    return Response(
        content=_badge_svg(score, scanned_at, with_age=age),
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=300"},
    )
