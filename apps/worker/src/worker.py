import json
import logging
import os
import signal
import threading
from collections.abc import Callable
import time
from pathlib import Path

import httpx
import psycopg
from cryptography.fernet import InvalidToken
from pydantic import BaseModel, Field, ValidationError, field_validator

import backfill
import membership_reconcile
import org_membership_store
import repo_events_store
import security_alerts_backfill
import security_alerts_store
from _crypto import decrypt_job_token
from _rate_limit import primary_limit_wait_seconds
from _sanitize import sanitize_error
from config import plain_db_url, settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

# Touched by each loop iteration, and by _JobHeartbeat while a job runs, so the healthcheck can detect a hung
# (not just crashed) worker. _JobHeartbeat stops touching it once a job passes _JOB_DEADLINE_SECONDS, so a
# handler stuck somewhere the deadline cannot interrupt turns the container unhealthy instead of looking alive.
HEARTBEAT_FILE = Path("/tmp/worker_heartbeat")
# Healthcheck treats the heartbeat as stale past 60s; cap the live-editable poll
# interval well below that so a normal sleep can't look like a hang.
_MAX_POLL_SECONDS = 30

_DB_URL = plain_db_url(settings.database_url.get_secret_value())

# Set by SIGTERM/SIGINT (a `docker stop` or redeploy). The loop stops claiming new jobs, the job in flight is
# left to finish, and the process then exits; see `_request_shutdown` and the compose `stop_grace_period`.
_shutdown = threading.Event()

# Shared cap on retry_count for both reclaim-after-crash and transient-failure requeue.
MAX_RETRIES = 5
# Worst case ~23 min of total backoff across MAX_RETRIES. That alone fits the 1h lifetime of the installation token a
# job payload carries, but a spent-quota hold (below) can last up to an hour, so a retried job can still outlive its
# token: with WORKER_API_TOKEN set the worker fetches a fresh one per attempt (_job_token), otherwise process_job
# fails the job with TOKEN_EXPIRED_MESSAGE instead of running it with a dead token.
_RETRY_BACKOFF_BASE_SECONDS = 30
_RETRY_BACKOFF_CAP_SECONDS = 480
# Extra seconds past GitHub's stated quota reset before the job is tried again, and the longest such hold (the
# primary quota is hourly, so this hold can reach past the payload token's expiry; see the backoff note above).
_QUOTA_RESET_SLACK_SECONDS = 5
_MAX_QUOTA_WAIT_SECONDS = 3600
# The token a job carries may lapse while the job waits in the queue or between retries, and the worker (which has
# no GitHub App key) cannot mint another. When the payload carries ``token_expires_at``, process_job refuses to
# start an attempt within this many seconds of it. Keep the message's prefix in step with api/services/sweep_lock.py.
_TOKEN_EXPIRY_SKEW_SECONDS = 60
# Starts with the same words as TOKEN_EXPIRED_MESSAGE on purpose: the sweeps' has_blocking_job (api sweep_lock.py)
# ignores a failure whose result begins "installation token expired", so a replacement job is enqueued instead of
# the org being held back for the whole failure window.
QUOTA_AFTER_TOKEN_EXPIRY_MESSAGE = (
    "installation token expired before GitHub's rate limit resets, so the job cannot finish; "
    "start it again once the limit has reset"
)
TOKEN_DECRYPT_FAILED_MESSAGE = "could not decrypt the job token; JOB_SECRET_KEY may have changed since the job was queued"
TOKEN_EXPIRED_MESSAGE = (
    "installation token expired before the job could run (it waited or was retried for too long); start it again"
)
TOKEN_REFRESH_UNAVAILABLE_MESSAGE = (
    "installation token expired and the API could not issue a fresh one (unreachable or erroring); will retry"
)
# A 'processing' job older than this, with a stale heartbeat, is presumed crashed.
RECLAIM_TIMEOUT_MINUTES = 30

# Kept well below RECLAIM_TIMEOUT_MINUTES so a slow-but-alive job stays fresh.
_JOB_HEARTBEAT_INTERVAL_SECONDS = 10
# Longest one job attempt may run. Past it _JobHeartbeat stops refreshing heartbeat_at and the heartbeat file and
# cancels the statement the job's connection is running, so a handler stuck in the database fails (and is
# requeued) instead of looking alive forever. An hour is the lifetime of the installation token a job runs with,
# so no attempt can still be doing useful GitHub work past it.
_JOB_DEADLINE_SECONDS = 3600
# Cancelling the statement only helps a handler stuck in the database. One stuck somewhere else (a hung call,
# a deadlock in our own code) is still running this long after the deadline, so the process exits: Docker restarts
# the container, the job's connection (and its advisory lock) goes with it, and _reclaim_stale_jobs requeues it,
# using one retry. Without this the job would hold its lock, and this replica's job loop, forever.
_JOB_KILL_GRACE_SECONDS = 300
# Indirection so tests can observe the exit instead of dying.
_hard_exit = os._exit
# Session limits on the job connection. Without them a handler waiting on a lock (the tenant membership lock, a
# FOR UPDATE row) or a runaway statement blocks forever while the heartbeat thread keeps the job looking alive.
# Generous on purpose: they bound a hang, not normal work. lock_timeout also bounds pg_advisory_lock waits.
_JOB_STATEMENT_TIMEOUT = "5min"
_JOB_LOCK_TIMEOUT = "2min"
# Consecutive failed heartbeat writes after which the log escalates from warning to error: the job
# row is then drifting toward "looks crashed" (the job lock below still keeps it from being reclaimed).
_HEARTBEAT_FAILURES_BEFORE_ERROR = 3

# Per-job session-level advisory lock, held by the worker that claimed the job for as long as it
# processes it. The reclaim sweep skips a job whose lock is held, so a heartbeat that can't be written
# can't get a still-running job reclaimed and run twice (duplicate cache deletes, duplicate backfill
# fetches). It is released on completion, and Postgres drops it if the worker's connection dies, so a
# genuinely crashed worker's job is still reclaimed. Two-int form: (namespace hash, job id).
_JOB_LOCK_NAMESPACE = "clevis.jobs.processing"


def _read_app_config(key: str, default: str) -> str:
    """Read a single value from app_config. Falls back to default on any error."""
    try:
        with psycopg.connect(_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM app_config WHERE key = %s", (key,))
                row = cur.fetchone()
        return row[0] if row else default
    except Exception as exc:
        log.warning("Could not read app_config[%r]: %s; using default %r", key, exc, default)
        return default


def _read_poll_seconds() -> int:
    """Read worker_poll_seconds, clamped to [1, _MAX_POLL_SECONDS]; 5 on a malformed value."""
    raw = _read_app_config("worker_poll_seconds", "5")
    try:
        return max(1, min(_MAX_POLL_SECONDS, int(raw)))
    except ValueError:
        log.warning("worker_poll_seconds %r is not an integer; using 5", raw)
        return 5


class ClearActionsCachePayload(BaseModel):
    # Interpolated into the GitHub URL below, so a queued payload must not be able to change its shape
    # (``?``, ``#``, ``/``, ``%``, ``..``), whatever the API let through.
    owner: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,38}$")
    repo: str = Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")
    token: str = Field(min_length=1)
    key: str | None = None
    ref: str | None = None
    deleted_so_far: int = Field(default=0, ge=0)

    @field_validator("repo")
    @classmethod
    def _repo_not_a_dot_segment(cls, value: str) -> str:
        if value in (".", ".."):
            raise ValueError("repo must not be '.' or '..'")
        return value


class BackfillRepoEventsPayload(BaseModel):
    tenant_id: int
    account_login: str = Field(min_length=1)
    account_type: str = Field(min_length=1)
    token: str = Field(min_length=1)


class BackfillSecurityAlertsPayload(BaseModel):
    tenant_id: int
    account_login: str = Field(min_length=1)
    account_type: str = Field(min_length=1)
    token: str = Field(min_length=1)


class ReconcileOrgMembershipPayload(BaseModel):
    tenant_id: int
    org_login: str = Field(min_length=1)
    token: str = Field(min_length=1)


def _refresh_configured() -> bool:
    api_token = settings.worker_api_token
    return api_token is not None and bool(api_token.get_secret_value())  # compose passes "" when it is not configured


class TokenRefreshUnavailable(RuntimeError):
    """The token refresh could not be reached or answered with a server error while the payload token is already
    expired: nothing says the job has no usable token, so it is retried instead of failed."""


def _job_token(job_id: int, encrypted: str, payload_raw: str) -> str:
    """The GitHub token for this attempt. The payload's token is decrypted first (a corrupt one still fails the
    job as before) and is the fallback; when WORKER_API_TOKEN is set the API is asked for a fresh installation
    token, because the payload's was minted at enqueue time and may be near or past its 60-minute life after
    queue wait, a long run or retry backoff. A PAT-backed job, a disabled endpoint or any error keeps the
    payload token, unless that token has itself expired: the job then fails with TOKEN_EXPIRED_MESSAGE rather
    than a GitHub 401."""
    try:
        fallback = decrypt_job_token(encrypted, settings.job_secret_key.get_secret_value())
    except InvalidToken as error:
        # InvalidToken has no message, so the job would fail with a blank reason in the UI.
        raise RuntimeError(TOKEN_DECRYPT_FAILED_MESSAGE) from error
    if not _refresh_configured():
        return fallback
    api_token = settings.worker_api_token
    unavailable = False
    try:
        resp = httpx.post(
            f"{settings.api_internal_url.rstrip('/')}/internal/jobs/{job_id}/installation-token",
            headers={"Authorization": f"Bearer {api_token.get_secret_value()}"},
            timeout=15,
        )
        if resp.status_code == 200 and isinstance(resp.json().get("token"), str) and resp.json()["token"]:
            return resp.json()["token"]
        if resp.status_code != 404:  # 404 = PAT-backed job / endpoint off: the normal "no refresh" answer
            log.warning("job %d: token refresh answered %d; using the payload token", job_id, resp.status_code)
            unavailable = resp.status_code >= 500 or resp.status_code == 429
    except (httpx.HTTPError, ValueError) as error:
        log.warning("job %d: token refresh failed (%s); using the payload token", job_id, type(error).__name__)
        unavailable = True
    if _token_expired(payload_raw):
        # An outage of the refresh endpoint (API redeploy, 5xx, network) says nothing about the job: retry it.
        raise TokenRefreshUnavailable(TOKEN_REFRESH_UNAVAILABLE_MESSAGE) if unavailable else RuntimeError(TOKEN_EXPIRED_MESSAGE)
    return fallback


def _attempt_token(conn: psycopg.Connection, job_id: int, encrypted: str, payload_raw: str, retry_count: int) -> str | None:
    """The token for this attempt, or None after the job was requeued (refresh outage with an expired payload
    token, up to MAX_RETRIES) or failed (corrupt token, or the API answered and has no usable one)."""
    try:
        return _job_token(job_id, encrypted, payload_raw)
    except TokenRefreshUnavailable as error:
        log.warning("job %d: token refresh unavailable and its payload token expired (attempt %d)", job_id, retry_count + 1)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
    except Exception as error:
        log.error("job %d has no usable GitHub token: %s", job_id, error)
        _mark_failed(conn, job_id, sanitize_error(error), retry_count)
    return None


def _fenced_update(conn: psycopg.Connection, job_id: int, sql: str, params: tuple) -> bool:
    """Run a status UPDATE fenced on (status='processing', retry_count) and commit.

    Returns False when the fence matched no row: another worker already reclaimed or
    finished the job (issue #253), so this worker's write never landed."""
    with conn.cursor() as cur:
        cur.execute(sql, params)
        applied = cur.rowcount == 1
    conn.commit()
    if not applied:
        log.warning("job %d already claimed by another worker, skipping status update", job_id)
    return applied


def _mark_done(conn: psycopg.Connection, job_id: int, result: dict, expected_retry_count: int) -> bool:
    # The retry_count match fences against reclaim resetting this job and a second
    # worker re-claiming it (status is 'processing' again, but retry_count was bumped).
    return _fenced_update(
        conn,
        job_id,
        "UPDATE jobs SET status='done', result=%s, payload=jobs_scrub_token(payload), updated_at=NOW() "
        "WHERE id=%s AND status='processing' AND retry_count=%s",
        (json.dumps(result), job_id, expected_retry_count),
    )


def _mark_failed(conn: psycopg.Connection, job_id: int, error_text: str, expected_retry_count: int) -> bool:
    return _fenced_update(
        conn,
        job_id,
        "UPDATE jobs SET status='failed', result=%s, payload=jobs_scrub_token(payload), updated_at=NOW() "
        "WHERE id=%s AND status='processing' AND retry_count=%s",
        (error_text, job_id, expected_retry_count),
    )


def _hand_back_unstarted(conn: psycopg.Connection, job_id: int, retry_count: int) -> bool:
    """Return a job claimed just as shutdown began to the queue without consuming a retry.

    updated_at is backdated by the backoff cap so the next worker can claim it at once instead of waiting
    out a retry backoff the job never earned (the job did not run)."""
    return _fenced_update(
        conn,
        job_id,
        "UPDATE jobs SET status='queued', updated_at=NOW() - make_interval(secs => %s) "
        "WHERE id=%s AND status='processing' AND retry_count=%s",
        (_RETRY_BACKOFF_CAP_SECONDS, job_id, retry_count),
    )


def _requeue_for_retry(
    conn: psycopg.Connection, job_id: int, retry_count: int, error_text: str,
    wait_seconds: float | None = None, *, deleted_so_far: int = 0,
) -> bool:
    """Put the job back for another attempt, consuming one retry. ``wait_seconds`` holds it back that long
    (a spent GitHub quota resetting later) instead of just the usual backoff."""
    # Fence on the retry_count observed at claim time, same as _mark_done/_mark_failed.
    new_count = retry_count + 1
    if new_count > MAX_RETRIES:
        return _fenced_update(
            conn,
            job_id,
            "UPDATE jobs SET status='failed', retry_count=%s, result=%s, payload=jobs_scrub_token(payload), updated_at=NOW() "
            "WHERE id=%s AND status='processing' AND retry_count=%s",
            (new_count, f"exceeded max retry attempts ({MAX_RETRIES}): {error_text}", job_id, retry_count),
        )
    # Persist confirmed bulk deletes in the same fenced write as the retry.
    # Patch the stored payload so credentials and any additional fields survive.
    updates = "UPDATE jobs SET status='queued', retry_count=%s, result=%s, "
    params = (new_count, error_text)
    if deleted_so_far:
        updates += "payload=jsonb_set(payload::jsonb, '{deleted_so_far}', to_jsonb(%s::bigint))::text, "
        params += (deleted_so_far,)
    if wait_seconds is not None:
        # The claim query only takes a job once updated_at <= NOW() - backoff(retry_count), so stamp updated_at
        # ahead by the wait *minus* that backoff and the job becomes claimable exactly when the wait ends.
        backoff = min(_RETRY_BACKOFF_BASE_SECONDS * 2**new_count, _RETRY_BACKOFF_CAP_SECONDS)
        updates += "updated_at=NOW() + make_interval(secs => %s) "
        params += (wait_seconds - backoff,)
    else:
        updates += "updated_at=NOW() "
    return _fenced_update(
        conn,
        job_id,
        updates + "WHERE id=%s AND status='processing' AND retry_count=%s",
        (*params, job_id, retry_count),
    )



def _token_expiry(payload_raw: str) -> float | None:
    """When the payload's installation token expires (epoch seconds), or None for a payload without a usable
    ``token_expires_at`` (a PAT, an older job, malformed JSON)."""
    try:
        expires_at = json.loads(payload_raw).get("token_expires_at")
    except (ValueError, AttributeError):
        return None
    return expires_at if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool) else None


def _token_expired(payload_raw: str) -> bool:
    """Whether the payload's installation token has expired (or is about to). A payload without a usable
    ``token_expires_at`` is never refused here; the handler validates it."""
    expires_at = _token_expiry(payload_raw)
    return expires_at is not None and time.time() >= expires_at - _TOKEN_EXPIRY_SKEW_SECONDS


def _payload_tenant_mismatch(payload_raw: str, job_tenant_id: int | None) -> bool:
    """Whether the payload names a different tenant than the job row it came with. The handlers write under the
    payload's tenant_id (SET app.tenant_id), so a payload that disagrees with jobs.tenant_id, or whose tenant_id is
    not an integer, must not run. A job row without a tenant (one that predates the column) or a payload without a
    tenant_id (a cache clear) is not judged here."""
    if job_tenant_id is None:
        return False
    try:
        payload = json.loads(payload_raw)
    except ValueError:
        return False
    if not isinstance(payload, dict) or "tenant_id" not in payload:
        return False
    payload_tenant = payload["tenant_id"]
    # A tenant_id that is present but not a plain integer ("8", 8.0, true) must not pass: the handlers validate the
    # payload leniently ("8" and 8.0 become 8), so it would be written under a tenant this check never compared.
    if not isinstance(payload_tenant, int) or isinstance(payload_tenant, bool):
        return True
    return payload_tenant != job_tenant_id


_LOGIN_FIELD = {"github.reconcile_org_membership": "org_login"}


def _payload_login(payload_raw: str, job_type: str) -> tuple[str | None, bool]:
    """(the login the job's handler acts on, whether the payload is self-contradictory). Each handler reads one
    field (`org_login` for the membership reconcile, `account_login` for the rest); a payload carrying both with
    different values is refused outright, since the handler would ignore the one a check looked at."""
    try:
        payload = json.loads(payload_raw)
    except ValueError:
        return None, False
    if not isinstance(payload, dict):
        return None, False
    field = _LOGIN_FIELD.get(job_type, "account_login")
    login = payload.get(field)
    other = payload.get("account_login" if field == "org_login" else "org_login")
    conflict = isinstance(login, str) and isinstance(other, str) and bool(other) and login.lower() != other.lower()
    return (login if isinstance(login, str) and login else None), conflict


def _payload_login_mismatch(
    conn: psycopg.Connection, payload_raw: str, job_tenant_id: int | None, job_type: str = ""
) -> bool:
    """Whether the payload's account login is not the login of the org that owns the job's tenant. The login names
    the account the job's token acts on and the handlers write under the job's tenant, so they must agree (an
    org's login is compared case-insensitively, as GitHub does). Not judged, and so never a failure, when: the
    job or payload names no login or tenant, the tenant is not an org's (a personal tenant has no orgs row), or
    the orgs row cannot be read (a worker started before the grant of migration 0100, or an unexpected error:
    the check is an extra safeguard, not a reason to stop running jobs)."""
    login, conflict = _payload_login(payload_raw, job_type)
    if conflict:
        return True
    if job_tenant_id is None or login is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT github_login FROM orgs WHERE tenant_id = %s", (job_tenant_id,))
            row = cur.fetchone()
        conn.rollback()  # a read: end the transaction so the handler starts clean
    except psycopg.Error as error:
        conn.rollback()
        log.warning("could not verify the account login of a job against its tenant: %s", error)
        return False
    return row is not None and row[0].lower() != login.lower()


def _set_job_session_timeouts(conn: psycopg.Connection) -> None:
    """Apply _JOB_STATEMENT_TIMEOUT/_JOB_LOCK_TIMEOUT to the job connection for its whole session (committed,
    so a later rollback does not undo them)."""
    with conn.cursor() as cur:
        cur.execute(f"SET statement_timeout = '{_JOB_STATEMENT_TIMEOUT}'")
        cur.execute(f"SET lock_timeout = '{_JOB_LOCK_TIMEOUT}'")
    conn.commit()


class _CacheWriteTimeout(RuntimeError):
    """Keep confirmed GitHub deletes until process_job can safely retry the database write."""

    def __init__(self, error: psycopg.Error, deleted_so_far: int):
        super().__init__(str(error))
        self.deleted_so_far = deleted_so_far


def process_job(
    conn: psycopg.Connection,
    job_id: int,
    job_type: str,
    payload_raw: str,
    retry_count: int = 0,
    job_tenant_id: int | None = None,
    on_handler_done: Callable[[], None] | None = None,
) -> None:
    handler = JOB_HANDLERS.get(job_type)
    if handler is None:
        log.error("job %d has no handler registered for job_type %r", job_id, job_type)
        _mark_failed(conn, job_id, f"no handler registered for job_type {job_type!r}", retry_count)
        return
    if _payload_tenant_mismatch(payload_raw, job_tenant_id):
        log.error("job %d: its payload names a different tenant than the job row (%d)", job_id, job_tenant_id)
        _mark_failed(conn, job_id, "the job payload's tenant_id does not match the job's tenant", retry_count)
        return
    if _payload_login_mismatch(conn, payload_raw, job_tenant_id, job_type):
        log.error("job %d: its payload names an account that is not the org of the job's tenant", job_id)
        _mark_failed(conn, job_id, "the job payload's account does not match the job's tenant", retry_count)
        return
    # With a refresh configured, an expired payload token is replaced per attempt (see _job_token, which still
    # fails the job if the refresh does not deliver); without one nothing can mint another, so refuse up front.
    if not _refresh_configured() and _token_expired(payload_raw):
        log.error("job %d: its installation token expired before attempt %d", job_id, retry_count + 1)
        _mark_failed(conn, job_id, TOKEN_EXPIRED_MESSAGE, retry_count)
        return
    try:
        try:
            handler(conn, job_id, payload_raw, retry_count)
        finally:
            if on_handler_done is not None:
                on_handler_done()  # the deadline's cancel must not hit the recovery statements below
    except (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable, _CacheWriteTimeout) as error:
        # statement_timeout, lock_timeout or the job deadline's cancel: likely a transient wait on another
        # session, so retry later (bounded by MAX_RETRIES). Roll back first: the transaction is aborted.
        conn.rollback()
        log.warning("job %d timed out in the database (attempt %d): %s", job_id, retry_count + 1, error)
        deleted = error.deleted_so_far if isinstance(error, _CacheWriteTimeout) else 0
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error), deleted_so_far=deleted)
    except Exception as error:
        # Safety net for anything unhandled, so the job fails/retries now instead of
        # waiting for the reclaim sweep.
        log.error("job %d hit an unexpected error: %s", job_id, error)
        # Discard whatever the handler wrote before it failed: _mark_failed commits, and would otherwise commit
        # those half-done writes together with the 'failed' status.
        conn.rollback()
        _mark_failed(conn, job_id, sanitize_error(error), retry_count)


def _github_error_message(resp: httpx.Response) -> str:
    """Prefer GitHub's own error message over a bare status code in jobs.result."""
    try:
        message = resp.json().get("message")
    except (ValueError, AttributeError):
        message = None
    if message:
        return f"GitHub API error: {resp.status_code} - {message}"
    return f"GitHub API error: {resp.status_code}"


def _is_transient_github_error(resp: httpx.Response) -> bool:
    """Whether a failed GitHub response is worth retrying later: a 5xx, a 429, or a secondary-rate-limit 403
    (told apart from a permission-denied 403 by its rate-limit headers or its message). Any other 4xx is
    permanent. Every job handler uses this one rule, so none of them fails a job that another would retry."""
    return resp.status_code >= 500 or resp.status_code == 429 or membership_reconcile._is_secondary_rate_limit(resp)


def _github_response_is_error(
    conn: psycopg.Connection, job_id: int, retry_count: int, resp: httpx.Response,
    payload_raw: str | None = None, *, deleted_so_far: int = 0,
) -> bool:
    """Apply the transient/permanent split to one GitHub response.

    ``payload_raw`` lets a spent quota be checked against the payload token's expiry (see below).

    Returns True (after requeueing or failing the job) on an error, False otherwise."""
    if _is_transient_github_error(resp):
        # 5xx, 429, and secondary-rate-limit 403 are transient: back off and retry.
        wait = primary_limit_wait_seconds(resp)
        log.warning("job %d got a %d from GitHub (attempt %d)", job_id, resp.status_code, retry_count + 1)
        if wait is not None and payload_raw is not None and not _refresh_configured():
            # Nothing can mint another token, and the quota resets only after this one has expired: waiting would
            # end in the same failure an hour later, so say so now (a run after the reset gets a fresh token).
            expires_at = _token_expiry(payload_raw)
            if expires_at is not None and time.time() + min(wait + _QUOTA_RESET_SLACK_SECONDS, _MAX_QUOTA_WAIT_SECONDS) >= (
                expires_at - _TOKEN_EXPIRY_SKEW_SECONDS
            ):
                log.error("job %d: GitHub quota resets after the job's token expires; failing it now", job_id)
                _mark_failed(conn, job_id, QUOTA_AFTER_TOKEN_EXPIRY_MESSAGE, retry_count)
                return True
        if wait is not None:
            # The hourly quota is spent: retrying on the usual 60/120/240 s backoff would burn every attempt
            # before it resets, so hold the job until then (one retry used, not five).
            log.warning("job %d: GitHub quota spent, holding the job %.0f s until it resets", job_id, wait)
        _requeue_for_retry(
            conn, job_id, retry_count, sanitize_error(_github_error_message(resp)),
            deleted_so_far=deleted_so_far,
            wait_seconds=None if wait is None else min(wait + _QUOTA_RESET_SLACK_SECONDS, _MAX_QUOTA_WAIT_SECONDS),
        )
        return True
    if resp.status_code >= 300:
        log.error("job %d failed: GitHub API error %d", job_id, resp.status_code)
        _mark_failed(conn, job_id, sanitize_error(_github_error_message(resp)), retry_count)
        return True
    return False


def _requeue_unreadable_body(conn: psycopg.Connection, job_id: int, retry_count: int, error: ValueError) -> None:
    """A GitHub answer whose body was not JSON (an HTML error page from a proxy or an outage) says nothing
    about the job itself, so it is retried like a network error instead of failing the job for good."""
    log.warning("job %d got a response that is not JSON (attempt %d): %s", job_id, retry_count + 1, error)
    _requeue_for_retry(conn, job_id, retry_count, f"GitHub returned a response that is not JSON: {sanitize_error(error)}")


def _handle_clear_actions_cache(conn: psycopg.Connection, job_id: int, payload_raw: str, retry_count: int) -> None:
    try:
        payload = ClearActionsCachePayload.model_validate_json(payload_raw)
    except ValidationError as error:
        log.error("job %d has an invalid payload: %s", job_id, error)
        _mark_failed(conn, job_id, sanitize_error(error), retry_count)
        return

    token = _attempt_token(conn, job_id, payload.token, payload_raw, retry_count)
    if token is None:
        return

    try:
        _clear_actions_cache(conn, job_id, payload_raw, retry_count, payload, token)
    except (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable) as error:
        # Let process_job stop the deadline and roll back before writing the retry.
        if payload.deleted_so_far:
            raise _CacheWriteTimeout(error, payload.deleted_so_far) from error
        raise


def _clear_actions_cache(
    conn: psycopg.Connection, job_id: int, payload_raw: str, retry_count: int, payload: ClearActionsCachePayload, token: str
) -> None:
    base = settings.github_api_base
    repo_path = f"{base}/repos/{payload.owner}/{payload.repo}/actions/caches"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            if payload.key:
                # Targeted clear: GitHub's DELETE-by-key does the work in one call.
                params = {k: v for k, v in (("key", payload.key), ("ref", payload.ref)) if v}
                resp = client.delete(repo_path, headers=headers, params=params)
                if resp.status_code == 404 and retry_count > 0:
                    # The earlier attempt may have deleted it before its answer was lost. A first-attempt 404 still
                    # fails: it can also mean the token cannot see the repo.
                    if _mark_done(conn, job_id, {"ok": True, "deleted": 0}, retry_count):
                        log.info("job %d done (the cache was already gone)", job_id)
                    return
                if _github_response_is_error(conn, job_id, retry_count, resp, payload_raw):
                    return
                if _mark_done(conn, job_id, {"ok": True, "status": resp.status_code}, retry_count):
                    log.info("job %d done", job_id)
                return

            # GitHub has no bulk-delete endpoint (keyless DELETE is a 422): list every
            # cache entry, then delete each by id. A ref without a key narrows the listing to that ref,
            # so a branch-scoped request never deletes the caches of other branches.
            cache_ids: list[int] = []
            page = 1
            list_params = {"per_page": 100, **({"ref": payload.ref} if payload.ref else {})}
            while True:
                resp = client.get(repo_path, headers=headers, params={**list_params, "page": page})
                if _github_response_is_error(conn, job_id, retry_count, resp, payload_raw):
                    return
                batch = (resp.json() or {}).get("actions_caches", [])
                cache_ids.extend(entry["id"] for entry in batch if entry.get("id") is not None)
                if len(batch) < 100:
                    break
                page += 1

            for cache_id in cache_ids:
                resp = client.delete(f"{repo_path}/{cache_id}", headers=headers)
                if resp.status_code == 404:
                    # Already gone (retry after partial success, or a concurrent clear).
                    continue
                if _github_response_is_error(conn, job_id, retry_count, resp, payload_raw, deleted_so_far=payload.deleted_so_far):
                    return
                payload.deleted_so_far += 1
    except httpx.RequestError as error:
        log.warning("job %d hit a network error (attempt %d): %s", job_id, retry_count + 1, error)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error), deleted_so_far=payload.deleted_so_far)
        return
    except json.JSONDecodeError as error:
        _requeue_unreadable_body(conn, job_id, retry_count, error)
        return

    if _mark_done(conn, job_id, {"ok": True, "deleted": payload.deleted_so_far}, retry_count):
        log.info("job %d done (%d cache entries deleted)", job_id, payload.deleted_so_far)


def _handle_backfill_repo_events(conn: psycopg.Connection, job_id: int, payload_raw: str, retry_count: int) -> None:
    try:
        payload = BackfillRepoEventsPayload.model_validate_json(payload_raw)
    except ValidationError as error:
        log.error("job %d has an invalid payload: %s", job_id, error)
        _mark_failed(conn, job_id, sanitize_error(error), retry_count)
        return

    token = _attempt_token(conn, job_id, payload.token, payload_raw, retry_count)
    if token is None:
        return

    base = settings.github_api_base
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    coverage = backfill.Coverage()
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            raw_events = backfill.fetch_all_events(
                client, base, headers, payload.account_login, payload.account_type, coverage
            )
    except httpx.HTTPStatusError as error:
        # Still failing after fetch_events' own retries: a 5xx or a rate limit is requeued with the job
        # backoff, a genuine 4xx fails the job.
        _github_response_is_error(conn, job_id, retry_count, error.response, payload_raw)
        return
    except httpx.RequestError as error:
        log.warning("job %d hit a network error (attempt %d): %s", job_id, retry_count + 1, error)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
        return
    except json.JSONDecodeError as error:
        _requeue_unreadable_body(conn, job_id, retry_count, error)
        return

    inserted_count = 0
    skipped_duplicates = 0
    try:
        with conn.cursor() as cur:
            # Session context for RLS, same as event_consumer.py's _process_entry.
            cur.execute(f"SET app.tenant_id = {int(payload.tenant_id)}")
            normalized_events = [n for n in map(backfill.normalize, raw_events) if n is not None]
            # An event the webhook path already stored must not be stored again under a backfill id,
            # or repo_events and the daily rollup count it twice (issue #542).
            webhook_twins = (
                repo_events_store.webhook_events_between(
                    cur,
                    tenant_id=payload.tenant_id,
                    start=min(n["occurred_at"] for n in normalized_events),
                    end=max(n["occurred_at"] for n in normalized_events),
                )
                if normalized_events
                else {}
            )
            stored = repo_events_store.stored_delivery_ids(
                cur, tenant_id=payload.tenant_id, delivery_ids=[n["delivery_id"] for n in normalized_events]
            )
            for normalized in normalized_events:
                if normalized["delivery_id"] in stored:
                    continue  # a replay: counting it again, or letting it consume a twin, would double-count
                if repo_events_store.consume_webhook_twin(
                    webhook_twins,
                    repo=normalized["repo"],
                    event_type=normalized["event_type"],
                    actor=normalized["actor"],
                    occurred_at=normalized["occurred_at"],
                ):
                    skipped_duplicates += 1
                    continue
                if repo_events_store.insert_event_and_upsert_daily_count(cur, tenant_id=payload.tenant_id, **normalized):
                    inserted_count += 1

            # Upserted in the same transaction so a rollback doesn't advance the cursor.
            cur.execute(
                """
                INSERT INTO activity_sync_cursors (tenant_id, account_login, account_type, last_synced_at, incomplete_reason)
                VALUES (%s, %s, %s, NOW(), %s)
                ON CONFLICT (tenant_id) DO UPDATE SET
                    account_login = EXCLUDED.account_login,
                    account_type = EXCLUDED.account_type,
                    last_synced_at = EXCLUDED.last_synced_at,
                    incomplete_reason = EXCLUDED.incomplete_reason,
                    updated_at = NOW()
                """,
                (payload.tenant_id, payload.account_login, payload.account_type, coverage.reason),
            )
        conn.commit()
    except psycopg.Error as error:
        # Roll back so the aborted transaction doesn't break the safety-net UPDATE;
        # synthetic delivery_ids make a full retry safe.
        conn.rollback()
        log.warning("job %d failed to store backfilled events (attempt %d): %s", job_id, retry_count + 1, error)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
        return

    if _mark_done(
        conn,
        job_id,
        {
            "ok": True,
            "events_seen": len(raw_events),
            "events_inserted": inserted_count,
            "events_skipped_duplicate": skipped_duplicates,
        },
        retry_count,
    ):
        log.info(
            "job %d done: backfilled %d/%d events for %s", job_id, inserted_count, len(raw_events), payload.account_login
        )


def _handle_backfill_security_alerts(conn: psycopg.Connection, job_id: int, payload_raw: str, retry_count: int) -> None:
    try:
        payload = BackfillSecurityAlertsPayload.model_validate_json(payload_raw)
    except ValidationError as error:
        log.error("job %d has an invalid payload: %s", job_id, error)
        _mark_failed(conn, job_id, sanitize_error(error), retry_count)
        return

    token = _attempt_token(conn, job_id, payload.token, payload_raw, retry_count)
    if token is None:
        return

    base = settings.github_api_base
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    # The database's clock, like the ingested_at it is compared with in close_missing / close_unlisted_repos.
    fetch_started = security_alerts_backfill.db_now(conn)
    received_at = security_alerts_backfill.now()
    sla_windows = security_alerts_backfill.sla_windows(_read_app_config)
    stored = 0
    lists_complete = 0
    try:
        # Lists an earlier attempt of this job already read in full and committed: a retry (rate limit, 5xx,
        # crash) carries on from the first repo it did not finish instead of restarting from zero.
        done = security_alerts_backfill.synced_since(
            conn, tenant_id=payload.tenant_id, since=security_alerts_backfill.job_created_at(conn, job_id)
        )
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            repos = security_alerts_backfill.list_repos(client, base, headers, payload.account_login, payload.account_type)
            for full_name in repos:
                kinds = [k for k in security_alerts_backfill._ALERT_PATHS if (full_name, k) not in done]
                if not kinds:
                    continue
                repo_started = security_alerts_backfill.db_now(conn)
                # kind -> alerts, for every list of this repo read in full; anything unreadable is simply absent.
                complete: dict[str, list[dict]] = {}
                for kind in kinds:
                    try:
                        complete[kind] = security_alerts_backfill.fetch_open_alerts(client, base, headers, full_name, kind)
                    except httpx.HTTPStatusError as error:
                        if not security_alerts_backfill.is_unreadable(error):
                            raise
                    except security_alerts_backfill.IncompleteListing as error:
                        log.warning("job %d: %s; not recording it as complete", job_id, error)
                # A secret alert missing from the open list is not closed for that (generic patterns are left out),
                # so ask which of the stored open ones GitHub reports as resolved (a missed webhook).
                resolved: list[dict] = []
                if "secret_scanning" in complete:
                    missing = security_alerts_backfill.stored_open_numbers(
                        conn, tenant_id=payload.tenant_id, repo=full_name, kind="secret_scanning"
                    ) - {a.get("number") for a in complete["secret_scanning"]}
                    # One lookup each: the resolved list is capped, and leaves out the same generic patterns.
                    for number in sorted(missing):
                        try:
                            alert = security_alerts_backfill.fetch_secret_alert(client, base, headers, full_name, number)
                        except httpx.HTTPStatusError as error:
                            if not security_alerts_backfill.is_unreadable(error):
                                raise
                            log.warning("job %d: could not read %s secret alert %d; leaving it open", job_id, full_name, number)
                            continue
                        if alert.get("state") == "resolved":
                            resolved.append(alert)
                # One transaction per repo: its rows and its "complete" records land together, and survive a
                # later failure of the job.
                with conn.cursor() as cur:
                    cur.execute(f"SET app.tenant_id = {int(payload.tenant_id)}")
                    for alert in resolved:
                        normalized = security_alerts_backfill.normalize("secret_scanning", full_name, alert, received_at)
                        if normalized is not None:
                            security_alerts_store.upsert_security_alert(cur, tenant_id=payload.tenant_id, **normalized)
                    for kind, alerts in complete.items():
                        for alert in alerts:
                            normalized = security_alerts_backfill.normalize(kind, full_name, alert, received_at)
                            if normalized is not None:
                                inserted = security_alerts_store.upsert_security_alert(
                                    cur, tenant_id=payload.tenant_id, listed_at=repo_started, **normalized
                                )
                                if inserted and security_alerts_backfill.is_old(normalized["created_at"], received_at):
                                    security_alerts_backfill.mark_announced(
                                        cur, tenant_id=payload.tenant_id, repo=full_name, kind=kind,
                                        number=normalized["number"],
                                        sla_days=sla_windows.get(kind, {}).get(normalized["severity"]),
                                    )
                                stored += 1
                        # A complete listing is the whole truth for open alerts: close the stored ones it lacks.
                        security_alerts_backfill.close_missing(
                            cur, tenant_id=payload.tenant_id, repo=full_name, kind=kind,
                            open_numbers=[a["number"] for a in alerts if isinstance(a.get("number"), int)],
                            fetched_before=repo_started,
                        )
                        # After the alerts, in the same transaction: a rollback never leaves a repo marked
                        # complete without its rows.
                        security_alerts_backfill.mark_synced(cur, tenant_id=payload.tenant_id, repo=full_name, kind=kind)
                conn.commit()
                lists_complete += len(complete)
            # Repos that left the listing (renamed, deleted, removed from the installation) have no list to
            # close their alerts from. Only trust a listing that was not cut off at the repo cap (and is not
            # empty, which cannot be told apart from a failed read). And only for an installation token (ghs_):
            # the job can carry a pasted PAT instead, whose view of the repos may be narrower than the install's.
            if token.startswith("ghs_") and repos and len(repos) < security_alerts_backfill._MAX_REPOS:
                with conn.cursor() as cur:
                    cur.execute(f"SET app.tenant_id = {int(payload.tenant_id)}")
                    security_alerts_backfill.close_unlisted_repos(
                        cur, tenant_id=payload.tenant_id, account_login=payload.account_login,
                        listed_repos=repos, fetched_before=fetch_started,
                    )
                conn.commit()
    except httpx.HTTPStatusError as error:
        conn.rollback()
        _github_response_is_error(conn, job_id, retry_count, error.response, payload_raw)
        return
    except httpx.RequestError as error:
        conn.rollback()
        log.warning("job %d hit a network error (attempt %d): %s", job_id, retry_count + 1, error)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
        return
    except security_alerts_backfill.IncompleteListing as error:
        # Only the repo listing raises this out here (a per-list one is handled above): without the full set of
        # repos nothing below can be trusted, so try again rather than store against a partial picture.
        conn.rollback()
        log.warning("job %d could not read the repo listing (attempt %d): %s", job_id, retry_count + 1, error)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
        return
    except json.JSONDecodeError as error:
        conn.rollback()
        _requeue_unreadable_body(conn, job_id, retry_count, error)
        return
    except psycopg.Error as error:
        conn.rollback()
        log.warning("job %d failed to store backfilled alerts (attempt %d): %s", job_id, retry_count + 1, error)
        _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
        return

    if _mark_done(conn, job_id, {"ok": True, "alerts_stored": stored, "lists_complete": lists_complete}, retry_count):
        log.info("job %d done: %d open alerts across %d lists for %s", job_id, stored, lists_complete, payload.account_login)


def _handle_reconcile_org_membership(conn: psycopg.Connection, job_id: int, payload_raw: str, retry_count: int) -> None:
    try:
        payload = ReconcileOrgMembershipPayload.model_validate_json(payload_raw)
    except ValidationError as error:
        log.error("job %d has an invalid payload: %s", job_id, error)
        _mark_failed(conn, job_id, sanitize_error(error), retry_count)
        return

    token = _attempt_token(conn, job_id, payload.token, payload_raw, retry_count)
    if token is None:
        return

    base = settings.github_api_base
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    # Held from before the roster fetch until the snapshot commits; must span the HTTP
    # round trip, so it can't be transaction-scoped.
    # The snapshot time is read before the roster request so a removal webhook received during the
    # fetch (which the consumer then applies after this commit) compares as newer than the `added_at`
    # we insert. It is the database's clock, the same one that stamps the webhook's received_at.
    synced_at = org_membership_store.acquire_tenant_lock(conn, payload.tenant_id)
    try:
        try:
            with httpx.Client(timeout=20, follow_redirects=True) as client:
                roster = membership_reconcile.fetch_org_roster(client, base, headers, payload.org_login)
        except httpx.HTTPStatusError as error:
            # A rate limit still in effect after _get_with_retry's backoff is requeued for a later
            # attempt rather than failing like a genuine 4xx.
            _github_response_is_error(conn, job_id, retry_count, error.response, payload_raw)
            return
        except httpx.RequestError as error:
            log.warning("job %d hit a network error (attempt %d): %s", job_id, retry_count + 1, error)
            _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
            return
        except membership_reconcile.RosterIncomplete as error:
            # An untrustworthy roster would DELETE real members; requeue, likely transient.
            log.warning("job %d got an incomplete roster (attempt %d): %s", job_id, retry_count + 1, error)
            _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
            return
        except json.JSONDecodeError as error:
            _requeue_unreadable_body(conn, job_id, retry_count, error)
            return

        two_factor_disabled = roster["two_factor_disabled_logins"]
        members = [
            {
                **m,
                # None (overlay unavailable) stays None; else enabled iff not in the disabled set.
                "two_factor_enabled": None if two_factor_disabled is None else m["login"] not in two_factor_disabled,
            }
            for m in roster["members"]
        ]
        member_logins = {m["login"] for m in members}

        try:
            with conn.cursor() as cur:
                # Session context for RLS, same as event_consumer.py's _process_entry.
                cur.execute(f"SET app.tenant_id = {int(payload.tenant_id)}")
                org_membership_store.reconcile_org_members(cur, tenant_id=payload.tenant_id, members=members, synced_at=synced_at)
                # Revoking access on a wrong roster locks people out. Without the 2FA overlay (which only an
                # owner-level token can read) the member list may be the public-only one, so leave access alone.
                if two_factor_disabled is not None:
                    org_membership_store.reconcile_github_memberships(cur, tenant_id=payload.tenant_id, members=members)
                else:
                    log.warning(
                        "job %d: 2FA overlay unavailable, so the roster may be incomplete; not changing Clevis memberships", job_id
                    )
                # None = outside_collaborators was refused (missing permission): marking everyone
                # outside from a missing list would be wrong, so leave the flags as they are.
                if roster["outside_logins"] is not None:
                    org_membership_store.reconcile_repo_collaborator_outside_status(
                        cur, tenant_id=payload.tenant_id, member_logins=member_logins, outside_logins=roster["outside_logins"],
                        synced_at=synced_at, prune=two_factor_disabled is not None,
                    )
                # Upserted in the same transaction so a rollback doesn't advance the cursor.
                cur.execute(
                    """
                    INSERT INTO org_membership_sync_cursors (tenant_id, org_login, last_synced_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (tenant_id) DO UPDATE SET
                        org_login = EXCLUDED.org_login,
                        last_synced_at = EXCLUDED.last_synced_at,
                        updated_at = NOW()
                    """,
                    (payload.tenant_id, payload.org_login),
                )
            conn.commit()
        except psycopg.Error as error:
            # Roll back so the aborted transaction doesn't leave the job stuck.
            conn.rollback()
            log.warning("job %d failed to store reconciled membership (attempt %d): %s", job_id, retry_count + 1, error)
            _requeue_for_retry(conn, job_id, retry_count, sanitize_error(error))
            return

        if _mark_done(conn, job_id, {"ok": True, "members_seen": len(members)}, retry_count):
            log.info("job %d done: reconciled %d members for %s", job_id, len(members), payload.org_login)
    except BaseException:
        # A failure here (e.g. _mark_done hitting the job session's lock_timeout) leaves the transaction aborted.
        # Roll back first, so release_tenant_lock can run and the original error, not InFailedSqlTransaction,
        # reaches process_job, which requeues the attempt. Same rule as the event consumer's tenant lock.
        conn.rollback()
        raise
    finally:
        org_membership_store.release_tenant_lock(conn, payload.tenant_id)


# job_type -> handler(conn, job_id, payload_raw, retry_count); each handler owns its
# payload validation and terminal/retry outcome.
JOB_HANDLERS = {
    "github.clear_actions_cache": _handle_clear_actions_cache,
    "github.backfill_repo_events": _handle_backfill_repo_events,
    "github.backfill_security_alerts": _handle_backfill_security_alerts,
    "github.reconcile_org_membership": _handle_reconcile_org_membership,
}


def _acquire_job_lock(conn: psycopg.Connection, job_id: int) -> bool:
    """Take the non-blocking per-job lock; False means another live worker already holds it."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s), %s)", (_JOB_LOCK_NAMESPACE, job_id))
        acquired = bool(cur.fetchone()[0])
    conn.commit()
    return acquired


def _release_job_lock(conn: psycopg.Connection, job_id: int) -> None:
    """Release _acquire_job_lock's lock. Rolls back first: a handler that errored mid-transaction leaves
    the connection unusable, and a session-level lock survives a rollback. Never raises: the lock also
    dies with the connection, so a failed release must not mask the job's own outcome."""
    try:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s), %s)", (_JOB_LOCK_NAMESPACE, job_id))
        conn.commit()
    except Exception as exc:
        log.warning("could not release the lock for job %d (it is dropped with the connection): %s", job_id, exc)


def _reclaim_stale_jobs(conn: psycopg.Connection) -> None:
    """Reset jobs stuck in 'processing' past RECLAIM_TIMEOUT_MINUTES back to 'queued'.

    Only reclaims when heartbeat_at is also stale (or null), since updated_at is set once at
    claim time, and never a job whose per-job lock is held: a live worker still owns it, whatever
    its heartbeat says. Shares retry_count/MAX_RETRIES with process_job so a crash loop ends 'failed'."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE jobs
            SET status = CASE WHEN retry_count + 1 > %(max_retries)s THEN 'failed' ELSE 'queued' END,
                retry_count = retry_count + 1,
                result = CASE WHEN retry_count + 1 > %(max_retries)s THEN %(exceeded_message)s ELSE result END,
                payload = CASE WHEN retry_count + 1 > %(max_retries)s THEN jobs_scrub_token(payload) ELSE payload END,
                updated_at = NOW()
            WHERE status = 'processing'
              AND updated_at < NOW() - make_interval(mins => %(timeout_minutes)s)
              AND (heartbeat_at IS NULL OR heartbeat_at < NOW() - make_interval(mins => %(timeout_minutes)s))
              -- Skip a job a live worker holds the lock for (pg_locks shows the two-int advisory key
              -- as classid = namespace hash, unsigned; objid = job id).
              AND NOT EXISTS (
                  SELECT 1 FROM pg_locks l
                  WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 2
                    AND l.classid = (hashtext(%(lock_namespace)s)::bigint & 4294967295)::oid
                    AND l.objid = jobs.id::oid
              )
            RETURNING id, status
            """,
            {
                "max_retries": MAX_RETRIES,
                "exceeded_message": f"exceeded max reclaim attempts ({MAX_RETRIES})",
                "timeout_minutes": RECLAIM_TIMEOUT_MINUTES,
                "lock_namespace": _JOB_LOCK_NAMESPACE,
            },
        )
        reclaimed = cur.fetchall()
    conn.commit()
    for job_id, status in reclaimed:
        log.warning("reclaimed stale job %d -> %s", job_id, status)


# The heartbeat runs on its own connection, so the job connection's timeouts do not reach it. Without limits a row
# lock held by another transaction would park the heartbeat thread in the UPDATE, and the same thread also runs
# the deadline watchdog (cancel, then the exit): it must never wait on the database.
_HEARTBEAT_DB_TIMEOUT_MS = 5000


def _touch_job_heartbeat(job_id: int) -> bool:
    """Runs on its own connection; psycopg connections aren't thread-safe. Returns whether the
    jobs.heartbeat_at write succeeded. Bounded: connecting, and the UPDATE (statement and lock wait), give up
    after _HEARTBEAT_DB_TIMEOUT_MS so a stuck database cannot stall the deadline watchdog."""
    ok = True
    try:
        with psycopg.connect(
            _DB_URL,
            connect_timeout=max(1, _HEARTBEAT_DB_TIMEOUT_MS // 1000),
            options=f"-c statement_timeout={_HEARTBEAT_DB_TIMEOUT_MS} -c lock_timeout={_HEARTBEAT_DB_TIMEOUT_MS}",
            # statement_timeout is enforced by the server: if the database accepts the connection and then stops
            # answering, only the client can give up. libpq drops a connection whose sent data goes unacknowledged
            # this long (and probes an idle one), so the call below cannot wait forever on a dead network path.
            tcp_user_timeout=_HEARTBEAT_DB_TIMEOUT_MS * 2,
            keepalives=1,
            keepalives_idle=5,
            keepalives_interval=3,
            keepalives_count=3,
        ) as hb_conn:
            with hb_conn.cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET heartbeat_at = NOW() WHERE id = %s AND status = 'processing'",
                    (job_id,),
                )
            hb_conn.commit()
    except Exception as exc:
        # Non-fatal: the per-job lock (not the heartbeat) is what keeps the reclaim sweep off a live job.
        ok = False
        log.warning("could not touch heartbeat for job %d: %s", job_id, exc)
    return ok


class _JobHeartbeat:
    """Context manager: touches jobs.heartbeat_at every _JOB_HEARTBEAT_INTERVAL_SECONDS on a
    background thread while the block runs, for at most _JOB_DEADLINE_SECONDS.

    Past the deadline it stops touching anything and, given the job's connection, cancels the statement it
    is running (``cancel_safe`` is the one psycopg call meant to be made from another thread)."""

    def __init__(self, job_id: int, conn: psycopg.Connection | None = None):
        self._job_id = job_id
        self._conn = conn
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._consecutive_failures = 0
        self._started = time.monotonic()
        self._expired = False
        self._handler_running = True
        self._helper: threading.Thread | None = None

    def handler_done(self) -> None:
        """The job's handler returned or raised: what runs next (rollback, requeue, mark failed) is recovery on
        the same connection, which a later cancel must not interrupt."""
        self._handler_running = False

    def _expire(self) -> None:
        self._expired = True
        log.error(
            "job %d is still running after %ds; no longer reporting it alive and cancelling its current statement",
            self._job_id,
            _JOB_DEADLINE_SECONDS,
        )
        self._cancel_current_statement()

    def _abort(self) -> None:
        log.critical(
            "job %d is still running %ds past its deadline and could not be cancelled; exiting so the worker "
            "restarts and the job is requeued",
            self._job_id,
            _JOB_KILL_GRACE_SECONDS,
        )
        _hard_exit(1)

    def _cancel_current_statement(self) -> None:
        if self._conn is None or not self._handler_running:
            return
        try:
            self._conn.cancel_safe(timeout=_JOB_HEARTBEAT_INTERVAL_SECONDS)
        except Exception as exc:
            log.warning("could not cancel the statement of job %d: %s", self._job_id, exc)

    def _touch(self) -> bool:
        """_touch_job_heartbeat on a helper thread, abandoned after a bounded wait. The database side is bounded
        by statement_timeout/lock_timeout and the client side by tcp_user_timeout, but a call that still hangs
        (an unresponsive network path) must not stop this thread, which also runs the deadline watchdog."""
        if self._helper is not None and self._helper.is_alive():
            # The previous write is still stuck: one outstanding helper (and database connection) at a time.
            return False
        outcome: list[bool] = []
        helper = threading.Thread(target=lambda: outcome.append(_touch_job_heartbeat(self._job_id)), daemon=True)
        self._helper = helper
        helper.start()
        helper.join(_HEARTBEAT_DB_TIMEOUT_MS / 1000 * 4)
        if helper.is_alive():
            log.warning("heartbeat write for job %d did not finish in time; will retry next interval", self._job_id)
            return False
        return bool(outcome and outcome[0])

    def _tick(self) -> None:
        if self._expired:
            # A cancel only reaches a statement that is running at that instant (PostgreSQL discards it
            # otherwise), so it is repeated every tick until the job ends or the grace period runs out.
            self._cancel_current_statement()
            if time.monotonic() - self._started > _JOB_DEADLINE_SECONDS + _JOB_KILL_GRACE_SECONDS:
                self._abort()
            return
        if time.monotonic() - self._started > _JOB_DEADLINE_SECONDS:
            self._expire()
            return
        if self._touch():
            self._consecutive_failures = 0
            # The container's liveness file is refreshed here, on the watchdog thread and only while the job is
            # inside its deadline, so a handler running past 60s does not mark the container unhealthy mid-job
            # and an abandoned helper can never refresh it after the job stopped reporting alive.
            _touch_heartbeat()
            return
        self._consecutive_failures += 1
        if self._consecutive_failures % _HEARTBEAT_FAILURES_BEFORE_ERROR == 0:
            # At error level (so alerting sees it, not just warnings), repeated every N failures for as long
            # as the streak lasts, so a long outage keeps producing an alertable line.
            log.error(
                "job %d heartbeat failed %d times in a row; its row will look crashed to the reclaim sweep "
                "(the job lock still protects it from a second worker)",
                self._job_id,
                self._consecutive_failures,
            )

    def _run(self) -> None:
        while not self._stop.wait(_JOB_HEARTBEAT_INTERVAL_SECONDS):
            self._tick()

    def __enter__(self) -> "_JobHeartbeat":
        self._started = time.monotonic()
        self._tick()  # immediate first tick, don't wait a full interval
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(timeout=_JOB_HEARTBEAT_INTERVAL_SECONDS)


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(time.time()))
    except OSError as exc:
        # Non-fatal: the heartbeat is only a healthcheck liveness signal.
        log.warning("could not write heartbeat file %s: %s", HEARTBEAT_FILE, exc)


_RLS_WARNING = (
    "Row-Level Security is NOT enforced for the worker: the database role %r is a superuser, has BYPASSRLS or owns the tables, "
    "so tenant isolation relies on application-level filters only. To enforce RLS as a second layer, set "
    "WORKER_DB_PASSWORD (and the API's API_DB_PASSWORD); see 'Enabling Row-Level Security enforcement' in "
    "docs/self-hosting.md."
)


def _warn_if_rls_bypassed() -> bool:
    """Log once at startup when RLS is inert for the worker's role (the default deployment). Best effort:
    never raises and never blocks startup. Returns True when it warned."""
    try:
        with psycopg.connect(_DB_URL) as conn, conn.cursor() as cur:
            # Owning the tenant tables also escapes RLS on the ENABLE-only ones (see the API's core/rls_posture.py).
            cur.execute(
                "SELECT current_user, r.rolsuper, r.rolbypassrls OR EXISTS ("
                "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'orgs' AND tableowner = current_user"
                ") FROM pg_roles r WHERE r.rolname = current_user"
            )
            row = cur.fetchone()
    except Exception as exc:
        log.warning("could not determine whether Row-Level Security applies to the worker's database role: %s", exc)
        return False
    if row is None or not (row[1] or row[2]):
        return False
    log.warning(_RLS_WARNING, row[0])
    return True


def _request_shutdown(signum: int, _frame) -> None:
    log.info("received signal %d: finishing the current job, then exiting", signum)
    _shutdown.set()


def _wait(seconds: float) -> None:
    """Idle between polls, waking at once if shutdown is requested."""
    _shutdown.wait(seconds)


def run() -> None:
    _warn_if_rls_bypassed()
    poll_seconds = _read_poll_seconds()
    log.info("worker started, polling every %ds", poll_seconds)
    while not _shutdown.is_set():
        _touch_heartbeat()
        processed_a_job = False
        try:
            with psycopg.connect(_DB_URL) as conn:
                _set_job_session_timeouts(conn)
                _reclaim_stale_jobs(conn)

                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE jobs SET status = 'processing', updated_at = NOW()
                        WHERE id = (
                            SELECT id FROM jobs
                            WHERE status = 'queued'
                              -- Exponential backoff for retries (60s, 120s, ... capped at
                              -- _RETRY_BACKOFF_CAP_SECONDS) so a rate-limited job doesn't burn
                              -- all MAX_RETRIES in seconds. updated_at is stamped at requeue.
                              AND (retry_count = 0 OR updated_at <= NOW() - make_interval(
                                  secs => LEAST(%(base)s * power(2, retry_count), %(cap)s)))
                            ORDER BY id
                            LIMIT 1
                            FOR UPDATE SKIP LOCKED
                        )
                        RETURNING id, job_type, payload, retry_count, tenant_id
                    """, {"base": _RETRY_BACKOFF_BASE_SECONDS, "cap": _RETRY_BACKOFF_CAP_SECONDS})
                    row = cur.fetchone()

                if row:
                    conn.commit()
                    job_id = row[0]
                    if _shutdown.is_set():
                        # Claimed in the instant shutdown began: don't start it; give it back untouched.
                        log.info("job %d claimed during shutdown; returning it to the queue", job_id)
                        _hand_back_unstarted(conn, job_id, row[3])
                    elif not _acquire_job_lock(conn, job_id):
                        # Only reachable if a live worker holds this job (reclaim skips locked jobs, so a
                        # second claim should be impossible). Never run it twice: hand it back to the queue
                        # (fenced on the retry_count we claimed, so it can't clobber the holder's own writes)
                        # to be retried after the usual backoff instead of sitting in 'processing' until reclaim.
                        log.error("job %d is locked by another live worker; requeueing instead of processing it", job_id)
                        _requeue_for_retry(conn, job_id, row[3], "another live worker holds this job")
                    else:
                        try:
                            with _JobHeartbeat(job_id, conn) as heartbeat:
                                process_job(conn, *row[:4], job_tenant_id=row[4], on_handler_done=heartbeat.handler_done)
                            processed_a_job = True
                        finally:
                            _release_job_lock(conn, job_id)
        except psycopg.OperationalError:
            log.error("database connection failed, retrying after the poll interval")
        except Exception:
            log.exception("worker poll error")

        if processed_a_job:
            # More jobs may be waiting: poll again straight away. Sleeping here capped throughput at one
            # job per poll interval, so a backlog of N jobs took N x poll_seconds however fast the
            # handlers were. The sleep below only happens once a poll comes back empty, or on an error.
            continue
        # Read only when about to sleep (it opens its own connection), and each time so a settings change
        # takes effect without a restart.
        _wait(_read_poll_seconds())
    log.info("worker stopped")


if __name__ == "__main__":
    import event_consumer

    # Event consumer on its own daemon thread; does not fail the container healthcheck on its own.
    event_consumer.start_background_thread()
    # PID 1 in the container: without handlers a SIGTERM is ignored and Docker SIGKILLs the process, losing
    # the job in flight to the 30-minute reclaim.
    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)
    run()
