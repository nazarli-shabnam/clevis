"""Operator diagnostics for a workspace admin: the facts that decide whether an instance is healthy, each with a
status and a one-line fix (#1410).

Every check is independent and never raises: one that cannot be answered (Redis down, GitHub unreachable) reports
``unknown`` for itself and the rest still render. Nothing secret is returned, only whether it is set and where it
came from. ``/internal/metrics`` serves the same numbers to a scraper; this is the readable version.
"""

import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
import jwt
import redis
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core import key_posture, rls_posture
from src.core.config import settings
from src.core.db import engine
from src.core.redis_client import get_redis_client
from src.routers.operator_health import GROUP_NAME, HEARTBEAT_KEY, STREAM_KEY
from src.routers.webhooks import SUBSCRIBED_EVENT_TYPES
from src.services import app_permissions, github_app, github_app_credentials
from src.services.background_loop_health import loop_health

logger = logging.getLogger(__name__)

OK, WARN, FAIL, UNKNOWN = "ok", "warn", "fail", "unknown"

# A processing job proves it is alive every ~10 s; the consumer republishes its heartbeat every cycle (TTL 120 s).
_JOB_HEARTBEAT_WARN_SECONDS = 120
_QUEUED_WARN_SECONDS = 300
_QUEUED_FAIL_SECONDS = 3600
_CONSUMER_HEARTBEAT_WARN_SECONDS = 60
_LAG_WARN = 100
_LAG_FAIL = 5000
_DELIVERY_BACKLOG_WARN_SECONDS = 900
_SECRET_FILES = {"JOB_SECRET_KEY": Path("/run/clevis/job/job_secret"), "AUTH_SECRET": Path("/run/clevis/auth/auth_secret")}


@dataclass
class Check:
    id: str
    title: str
    status: str
    summary: str
    hint: str = ""
    details: list[str] | None = None


def _rls() -> Check:
    result = rls_posture.rls_bypassed(engine)
    if result is None:
        return Check("rls", "Row-Level Security", UNKNOWN, "Could not read the database role.", "Check the API's database connection.")
    role, bypassed = result
    if not bypassed:
        return Check("rls", "Row-Level Security", OK, f"Enforced: the API connects as {role}, which RLS binds.")
    return Check(
        "rls", "Row-Level Security", WARN,
        f"Not enforced: {role} is a superuser, has BYPASSRLS or owns the tables, so tenant isolation relies on application filters only.",
        "Run the API and worker as their restricted roles: docker compose does by default, elsewhere set API_DB_PASSWORD and WORKER_DB_PASSWORD. See the Security notes in docs/self-hosting.md.",
    )


def _migrations(db: Session) -> Check:
    try:
        config = Config()
        config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
        heads = sorted(ScriptDirectory.from_config(config).get_heads())
        # A savepoint, so a refused read (the restricted API role may not be granted alembic_version) does not
        # abort the transaction the other checks still use.
        with db.begin_nested():
            current = sorted(r[0] for r in db.execute(text("SELECT version_num FROM alembic_version")).all())
    except Exception:
        logger.warning("diagnostics: could not compare the migration head", exc_info=True)
        return Check(
            "migrations", "Database migrations", UNKNOWN, "Could not read the migration state.",
            "Run `alembic current` in apps/api. The API's database role needs SELECT on alembic_version to show it here.",
        )
    if current == heads:
        return Check("migrations", "Database migrations", OK, f"Up to date at {', '.join(heads)}.")
    return Check(
        "migrations", "Database migrations", FAIL,
        f"The database is at {', '.join(current) or 'no revision'} but this build expects {', '.join(heads)}.",
        "Run `alembic upgrade head` (the container entrypoint does this on start; check the API's startup log), or deploy the build that matches the database.",
    )


def _jobs(db: Session) -> Check:
    now = time.time()
    oldest = db.execute(text("SELECT extract(epoch FROM min(created_at)) FROM jobs WHERE status = 'queued'")).scalar()
    stalest = db.execute(
        text("SELECT extract(epoch FROM min(coalesce(heartbeat_at, updated_at))) FROM jobs WHERE status = 'processing'")
    ).scalar()
    queued_age = max(0.0, now - float(oldest)) if oldest else 0.0
    stale_age = max(0.0, now - float(stalest)) if stalest else 0.0
    details = [f"Oldest queued job: {int(queued_age)} s", f"Stalest processing heartbeat: {int(stale_age)} s"]
    hint = "Check that the worker container is running (`docker compose ps worker`) and read its log."
    if queued_age >= _QUEUED_FAIL_SECONDS:
        return Check("worker", "Background worker", FAIL, "A job has been waiting over an hour: the worker is probably down.", hint, details)
    if queued_age >= _QUEUED_WARN_SECONDS or stale_age >= _JOB_HEARTBEAT_WARN_SECONDS:
        why = "A processing job has stopped reporting progress." if stale_age >= _JOB_HEARTBEAT_WARN_SECONDS else "A job has been queued for several minutes."
        return Check("worker", "Background worker", WARN, why, hint, details)
    return Check("worker", "Background worker", OK, "Jobs are being picked up and their heartbeats are fresh.", details=details)


def _background_loops(db: Session) -> Check:
    title = "API background loops"
    loops = loop_health(db)
    if not loops:
        return Check("background_loops", title, UNKNOWN, "No background loop has recorded a tick yet.")
    details = []
    for row, stale in loops:
        problems = []
        if stale:
            problems.append("stale")
        if row.last_error is not None:
            problems.append("last tick failed")
        if problems:
            details.append(f"{row.label}: {', '.join(problems)}")
    if details:
        return Check(
            "background_loops", title, WARN, "Some background loops are overdue or failed on their last tick.",
            "Check Ingestion health for the last tick and error, then inspect the API logs.", details,
        )
    return Check("background_loops", title, OK, "All recorded loops are current and their latest ticks succeeded.")


def _stream(db: Session) -> list[Check]:
    hint_down = "Check the redis service and REDIS_PASSWORD, then restart the worker."
    try:
        client = get_redis_client()
        length = client.xlen(STREAM_KEY)
        try:
            groups = client.xinfo_groups(STREAM_KEY)
        except redis.ResponseError:
            groups = []
        heartbeat = client.get(HEARTBEAT_KEY)
    except (redis.RedisError, OSError):
        logger.warning("diagnostics: redis unreachable", exc_info=True)
        down = Check("stream", "Webhook event stream", FAIL, "Redis is unreachable, so webhooks cannot be queued.", hint_down)
        return [down, Check("consumer", "Event consumer", UNKNOWN, "Needs Redis.", hint_down)]

    checks: list[Check] = []
    group = next((g for g in groups if g.get("name") == GROUP_NAME), None)
    oldest = db.execute(
        text(
            "SELECT extract(epoch FROM min(received_at)) FROM webhook_deliveries "
            "WHERE status = 'queue_failed' OR (status = 'queued' AND tenant_id IS NOT NULL)"
        )
    ).scalar()
    backlog = max(0.0, time.time() - float(oldest)) if oldest else 0.0
    lag = int(group["lag"]) if group and group.get("lag") is not None else None
    pending = int(group.get("pending") or 0) if group else 0
    details = [f"Entries on the stream: {length}", f"Pending (delivered, not acknowledged): {pending}", f"Oldest unprocessed delivery: {int(backlog)} s"]
    if lag is not None:
        details.insert(1, f"Lag (not yet delivered): {lag}")
    hint = "The worker's event consumer is behind or stopped; check the worker log. Stuck deliveries are re-queued automatically once it runs."
    if group is None and length:
        checks.append(Check("stream", "Webhook event stream", WARN, "Events are queued but no consumer group exists yet.", hint, details))
    elif (lag or 0) >= _LAG_FAIL:
        checks.append(Check("stream", "Webhook event stream", FAIL, f"{lag} events are waiting to be processed.", hint, details))
    elif (lag or 0) >= _LAG_WARN or backlog >= _DELIVERY_BACKLOG_WARN_SECONDS:
        checks.append(Check("stream", "Webhook event stream", WARN, "Events are backing up.", hint, details))
    else:
        checks.append(Check("stream", "Webhook event stream", OK, "No backlog.", details=details))

    try:
        age = max(0.0, time.time() - float(heartbeat)) if heartbeat is not None else None
    except ValueError:
        age = None
    if age is None:
        checks.append(Check("consumer", "Event consumer", FAIL, "No heartbeat: the consumer is down or stalled (the key expires after two minutes).", hint))
    elif age >= _CONSUMER_HEARTBEAT_WARN_SECONDS:
        checks.append(Check("consumer", "Event consumer", WARN, f"Last heartbeat {int(age)} s ago.", hint))
    else:
        checks.append(Check("consumer", "Event consumer", OK, f"Last heartbeat {int(age)} s ago."))
    return checks


def _secrets() -> Check:
    details, worst = [], OK
    for name, path in _SECRET_FILES.items():
        value = (settings.job_secret_key if name == "JOB_SECRET_KEY" else settings.auth_secret).get_secret_value()
        try:
            from_volume = path.read_text().strip() == value
        except OSError:
            from_volume = False
        details.append(f"{name}: {'generated by init-secrets (volume)' if from_volume else 'set in the environment'}, {len(value)} characters")
        if len(value) < key_posture.MIN_RECOMMENDED_LENGTH:
            worst = WARN
    if worst == WARN:
        return Check(
            "secrets", "Secrets", WARN, "A secret is shorter than the recommended 32 characters.",
            "Generate one with `openssl rand -hex 32`; rotate JOB_SECRET_KEY with `python -m src.cli.rotate_secret_key`.", details,
        )
    return Check(
        "secrets", "Secrets", OK, "Both secrets are set and long enough.",
        "Back up the job-secret and auth-secret volumes with the database; a multi-host deployment must share one value.", details,
    )


def _github_app() -> Check:
    if not github_app.credentials_configured():
        return Check(
            "github_app", "GitHub App", WARN, "Not configured: Sign in with GitHub and installations are unavailable.",
            "Create the App from Settings -> GitHub App, or set the GITHUB_APP_* variables.",
        )
    source = github_app_credentials.source()
    try:
        app = github_app.get_app()
    except (httpx.HTTPError, ValueError, TypeError, jwt.PyJWTError, github_app.GitHubAppNotConfigured):
        logger.warning("diagnostics: could not read the GitHub App", exc_info=True)
        return Check("github_app", "GitHub App", UNKNOWN, "Could not read the App from GitHub.", "Check the App id and private key, and that GitHub is reachable.")
    granted = app.get("permissions")
    events = app.get("events")
    missing_perms = app_permissions.app_permission_gaps(granted) if isinstance(granted, dict) else {}
    missing_events = sorted(SUBSCRIBED_EVENT_TYPES - set(events)) if isinstance(events, list) else []
    details = [f"Credentials from: {source}"]
    details += [f"Missing permission: {k} ({v})" for k, v in sorted(missing_perms.items())]
    details += [f"Missing event: {e}" for e in missing_events]
    if not missing_perms and not missing_events:
        return Check("github_app", "GitHub App", OK, "Subscribed to every event and requesting every permission Clevis uses.", details=details[:1])
    return Check(
        "github_app", "GitHub App", WARN,
        "The App is missing " + " and ".join(
            part for part in (
                f"{len(missing_events)} event subscription{'s' if len(missing_events) != 1 else ''}" if missing_events else "",
                f"{len(missing_perms)} permission{'s' if len(missing_perms) != 1 else ''}" if missing_perms else "",
            ) if part
        ) + ", so those features stay silent.",
        "In the App's settings on GitHub add them, then accept the new permissions on each installation.", details,
    )


def run(db: Session) -> list[dict]:
    """Every check, in the order an operator would work through them."""
    checks: list[Check] = []
    for build in (_rls, lambda: _migrations(db), lambda: _jobs(db), lambda: _background_loops(db), lambda: _stream(db), _secrets, _github_app):
        try:
            result = build()
        except Exception:
            logger.exception("diagnostics: a check failed")
            db.rollback()
            continue
        checks += result if isinstance(result, list) else [result]
    return [asdict(c) for c in checks]
