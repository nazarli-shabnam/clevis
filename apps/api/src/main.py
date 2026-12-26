import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError

from src.core.config import settings
from src.core.db import engine
from src.core.logging import setup_logging
from src.core.middleware import CookieOriginMiddleware, RequestIdMiddleware, SecurityHeadersMiddleware
from src.core.key_posture import warn_if_job_secret_key_short
from src.core.grants_posture import warn_if_grants_missing
from src.core.rls_posture import warn_if_rls_bypassed
from src.core.coded_errors import CodedHTTPException, coded_http_exception_handler
from src.core.validation_errors import validation_error_handler
from src.core.version import VERSION
from src.routers import (
    actions_cache,
    admin_diagnostics,
    admin_users,
    auth_mfa,
    analytics,
    api_tokens,
    audit,
    auth,
    automation,
    branch_protection,
    collab,
    config,
    dependabot_triage,
    compliance,
    evidence,
    github,
    github_auth,
    health,
    ingestion_health,
    installations,
    invitations,
    issues,
    jobs,
    notifications,
    org_activity,
    org_memberships,
    org_notifications,
    orgs,
    pr_nudges,
    remediation,
    remediation_bulk,
    repos,
    automation_schedules,
    digest,
    scheduled_scans,
    security,
    tokens,
    waivers,
    webhooks,
    internal_jobs,
    instance_status,
    operator_health,
    background_loops,
    webhook_health,
    github_app_setup,
    workflow_lint,
)
from src.services.automation_loop import automation_loop
from src.services.digest_loop import digest_loop
from src.services.gap_heal_loop import gap_heal_loop
from src.services.github_app import warn_if_private_key_invalid
from src.services.membership_reconcile_loop import membership_reconcile_loop
from src.services.scheduled_scan_loop import scheduled_scan_loop
from src.services.retention_loop import retention_loop
from src.services.scan_service import ScanAllErrored
from src.services.membership_alert_loop import membership_alert_loop, repository_alert_loop
from src.services.security_alert_loop import security_alert_loop
from src.services import api_job_runner, retention_sweep
from src.services.repo_owner_loop import repo_owner_loop
from src.services.saved_token_health_loop import saved_token_health_loop
from src.services.waiver_expiry_loop import waiver_expiry_loop
from src.services.invitation_reminder_loop import invitation_reminder_loop
from src.services.webhook_requeue_loop import webhook_requeue_loop

# CORS allowed origins are a deploy-time security boundary, set via the CORS_ORIGINS env var.
_cors_origins = settings.cors_origins


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging()
    warn_if_private_key_invalid()
    warn_if_job_secret_key_short(settings.job_secret_key.get_secret_value())
    retention_sweep.stop_requested.clear()
    # Separate tasks: unrelated concerns, each tolerating its own iteration errors.
    tasks = [
        # Fails API jobs a previous process left running (best effort; a slow DB cannot delay startup).
        asyncio.create_task(asyncio.to_thread(api_job_runner.reap_orphans_at_startup)),
        # One-time, best-effort notice when the DB role bypasses RLS (the default deployment); see
        # core/rls_posture.py. Not awaited: an unreachable DB must not delay startup.
        asyncio.create_task(asyncio.to_thread(warn_if_rls_bypassed, engine)),
        # Same idea for the restricted clevis_api role: names any table it was never granted (core/grants_posture.py).
        asyncio.create_task(asyncio.to_thread(warn_if_grants_missing, engine)),
        asyncio.create_task(gap_heal_loop()),
        asyncio.create_task(membership_reconcile_loop()),
        # No-op unless digest_cadence is configured.
        asyncio.create_task(digest_loop()),
        # No-op unless scheduled_scan_cadence is configured (or an org opted in).
        asyncio.create_task(scheduled_scan_loop()),
        # No-op unless pr_nudge_cadence / dependabot_triage_cadence is configured (or an org opted in).
        asyncio.create_task(automation_loop()),
        # Retries webhook_deliveries rows left at queue_failed.
        asyncio.create_task(webhook_requeue_loop()),
        # Announces lapsed check waivers once (audit row + alert destinations).
        asyncio.create_task(waiver_expiry_loop()),
        # Emails invitees a reminder once, a day before their invitation lapses (only when SMTP is configured).
        asyncio.create_task(invitation_reminder_loop()),
        asyncio.create_task(retention_loop()),
        # Re-checks each saved GitHub PAT against GitHub so an expiring or revoked one is flagged early.
        asyncio.create_task(saved_token_health_loop()),
        # Keeps repo_owners (from each repo's CODEOWNERS) fresh for the Owner column.
        asyncio.create_task(repo_owner_loop()),
        # Announces newly ingested critical/high security alerts once to alert destinations.
        asyncio.create_task(security_alert_loop()),
        # Announces removed, demoted, GitHub-revoked and refused-last-admin membership changes once.
        asyncio.create_task(membership_alert_loop()),
        # A slow publication destination must not delay membership revocation notices.
        asyncio.create_task(repository_alert_loop()),
    ]
    try:
        yield
    finally:
        retention_sweep.stop_requested.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="clevis API",
    version=VERSION,
    lifespan=lifespan,
    # Docs intentionally disabled in all environments so the API surface is never published.
    openapi_url=None,
    docs_url=None,
    redoc_url=None,
)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(CodedHTTPException, coded_http_exception_handler)


async def _scan_all_errored_handler(_request: Request, _exc: ScanAllErrored) -> JSONResponse:
    # Raised by scan_service.persist_scan for any scan route: nothing was assessed, so nothing was stored (#1384).
    return JSONResponse(
        status_code=502,
        content={
            "detail": "Every scored check errored (expired or revoked token, rate limit or a GitHub outage), so "
            "the scan was not stored and the previous score stays. Check the GitHub token and try again later."
        },
    )


app.add_exception_handler(ScanAllErrored, _scan_all_errored_handler)


async def _nul_byte_data_error_handler(_request: Request, exc: DataError) -> JSONResponse:
    # Postgres text cannot hold NUL (0x00), so the driver refuses such a value from a body field or a query
    # parameter; that is the client's input, not a server fault (#2184, #1838). Any other DataError is re-raised.
    if "NUL (0x00)" not in str(exc.orig):
        raise exc
    return JSONResponse(status_code=422, content={"detail": "Text fields cannot contain NUL (0x00) characters."})


app.add_exception_handler(DataError, _nul_byte_data_error_handler)
# Each add_middleware wraps the ones before it. The cookie-origin check goes in first so it sits inside all
# the others: a refusal then still gets the request id and the security headers, and (being inside CORS) the
# CORS headers the UI needs to read it.
app.add_middleware(CookieOriginMiddleware, allowed_origins=_cors_origins)
app.add_middleware(RequestIdMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    # Needed for the httpOnly session cookie cross-origin; credentialed CORS rejects "*", so
    # CORS_ORIGINS must list explicit UI origins.
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # So the UI can read these on the evidence download (cross-origin responses hide other headers).
    expose_headers=["Content-Disposition", "X-Evidence-Truncated", "X-Audit-Truncated"],
)

app.include_router(health.router)
app.include_router(auth.router, prefix="/auth", tags=["auth"])
app.include_router(auth_mfa.router, prefix="/auth", tags=["auth"])
app.include_router(admin_users.router, prefix="/auth/admin/users", tags=["admin-users"])
app.include_router(admin_diagnostics.router)
app.include_router(github_auth.router, prefix="/auth/github", tags=["github-auth"])
app.include_router(installations.router, tags=["installations"])
app.include_router(ingestion_health.router, tags=["orgs"])
app.include_router(orgs.router, tags=["orgs"])
app.include_router(invitations.router, tags=["invitations"])
app.include_router(org_memberships.router, tags=["orgs"])
app.include_router(analytics.router, tags=["analytics"])
app.include_router(actions_cache.router, tags=["actions-cache"])
app.include_router(repos.router, tags=["repos"])
app.include_router(github.router, tags=["github"])
app.include_router(collab.router, tags=["collab"])
app.include_router(security.router, tags=["security"])
app.include_router(issues.router, tags=["issues"])
app.include_router(remediation.router, tags=["security"])
app.include_router(remediation_bulk.router, tags=["security"])
app.include_router(automation.router, tags=["automation"])
app.include_router(pr_nudges.router, tags=["pull-requests"])
app.include_router(branch_protection.router, tags=["automation"])
app.include_router(notifications.router, tags=["notifications"])
app.include_router(api_tokens.router, tags=["api-tokens"])
app.include_router(workflow_lint.router, tags=["automation"])
app.include_router(dependabot_triage.router, tags=["automation"])
app.include_router(jobs.router, prefix="/jobs", tags=["jobs"])
app.include_router(audit.router, prefix="/audit", tags=["audit"])
app.include_router(org_activity.router, tags=["audit", "jobs"])
app.include_router(org_notifications.router, tags=["notifications"])
app.include_router(scheduled_scans.router, tags=["analytics"])
app.include_router(digest.router, tags=["digest"])
app.include_router(automation_schedules.router, tags=["automation"])
app.include_router(waivers.router, tags=["waivers"])
app.include_router(evidence.router, tags=["audit"])
app.include_router(compliance.router, tags=["compliance"])
app.include_router(tokens.router, prefix="/tokens", tags=["tokens"])
app.include_router(config.router, prefix="/config", tags=["config"])
app.include_router(webhooks.router, tags=["webhooks"])
app.include_router(internal_jobs.router)
app.include_router(operator_health.router)
app.include_router(background_loops.router, tags=["admin"])
app.include_router(webhook_health.router, tags=["admin"])
app.include_router(instance_status.router)
app.include_router(github_app_setup.router)
