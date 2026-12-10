"""Per-tick work for the scheduled-scan loop.

Re-scans org tenants whose latest scan is older than their cadence (see scan_schedule), storing the
result and alerting on a drop exactly like a manual scan (scan_service). Shape follows digest_sweep.py.

Safety rails, because this spends GitHub API quota nobody is watching:
- installation tokens only (``client_token=None``): an org without a GitHub App is never scanned, and a
  pasted token is never used for an unattended run;
- at most MAX_SCANS_PER_TICK scans per tick, oldest first, so a large instance spreads its usage;
- a per-tenant advisory lock plus a re-check of "is it still due" after taking it, so two API replicas
  don't scan the same org twice;
- a ``scan.scheduled_started`` marker is committed before the scan (the advisory lock is transaction-scoped
  and the scan can take minutes, so no transaction stays open while it runs; everything the scan needs is
  read before that commit, since a read after it would begin a new transaction that idles through the whole
  scan): other replicas see the org as in progress for IN_PROGRESS_WINDOW;
- a scan in which every scored check errored (expired token, rate limit) counts as a failure and is not stored;
- a failure of any kind after that is recorded (``scan.scheduled_failed``) and retried only after
  FAILURE_RETRY, so a broken org doesn't burn a slot on every tick;
- orgs without an App installation are not candidates at all, so they can't crowd out the others.
"""

import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core._sanitize import sanitize_error
from src.core.db import Org, set_session_tenant
from src.repositories import audit_repo, scan_results_repo
from src.services import scan_service
from src.services.analytics_service import get_overview, org_scores_hygiene, org_scoring_exclusions
from src.services.stored_identity import load_stored_identity
from src.services.scan_schedule import CADENCE_INTERVAL, effective_cadence, instance_cadence
from src.services.sweep_lock import try_acquire_sweep_slot
from src.services.token_resolution import resolve_org_token

logger = logging.getLogger(__name__)

_SWEEP_KEY = "scheduled_scan"
ACTOR = "system:scheduled_scan"
MAX_SCANS_PER_TICK = 3
# Same grace the digest uses, so a scan doesn't drift a poll-interval later every period.
_GRACE = timedelta(hours=1)
FAILURE_RETRY = timedelta(hours=6)
IN_PROGRESS_WINDOW = timedelta(hours=1)


class ScanAllErrored(Exception):
    """Every scored check errored (expired token, rate limit): nothing was assessed, so the result is not stored."""


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _last_action_at(db: Session, tenant_id: int, action: str) -> datetime | None:
    row = db.execute(
        text("SELECT MAX(created_at) FROM audit_logs WHERE tenant_id = :t AND action = :a"),
        {"t": tenant_id, "a": action},
    ).fetchone()
    return _aware(row[0]) if row else None


def _due_since(db: Session, org_login: str, tenant_id: int, cadence: str, now: datetime) -> datetime | None:
    """None when the org is not due, else the time of its latest scan (or the epoch when never scanned),
    used to scan the longest-waiting orgs first."""
    latest = scan_results_repo.latest_with_checks(db, org_login, tenant_id)
    last_scan = _aware(datetime.fromisoformat(latest["scanned_at"])) if latest and latest["scanned_at"] else None
    if last_scan is not None and now - last_scan < CADENCE_INTERVAL[cadence] - _GRACE:
        return None
    failed = _last_action_at(db, tenant_id, "scan.scheduled_failed")
    if failed is not None and now - failed < FAILURE_RETRY:
        return None
    started = _last_action_at(db, tenant_id, "scan.scheduled_started")
    if started is not None and now - started < IN_PROGRESS_WINDOW and (last_scan is None or started > last_scan):
        return None  # another replica (or an earlier tick) is scanning it right now
    return last_scan or datetime.fromtimestamp(0, tz=timezone.utc)


def _has_installation(db: Session, org_id: int) -> bool:
    """Whether the org has a GitHub App installation: the only way a scheduled scan gets a token."""
    return (
        db.execute(
            text("SELECT 1 FROM github_installations WHERE org_id = :o AND installation_id IS NOT NULL LIMIT 1"),
            {"o": org_id},
        ).first()
        is not None
    )


def _scan_one(db: Session, org_id: int, tenant_id: int, org_login: str, cadence: str, now: datetime) -> bool:
    """Scan one org if it is still due once this replica holds its lock. True when a scan was attempted
    (stored or failed after the GitHub work began), so it uses a slot of the per-tick budget; False when the org
    was skipped or failed before any scan call."""
    set_session_tenant(db, tenant_id)
    if not try_acquire_sweep_slot(db, _SWEEP_KEY, tenant_id):
        return False
    # Re-check under the lock: another replica may have scanned between the candidate query and now.
    if _due_since(db, org_login, tenant_id, cadence, now) is None:
        db.commit()
        return False
    org = db.get(Org, org_id)
    try:
        token = resolve_org_token(db, org_id=org_id, account_login=org_login, client_token=None, for_scan=True)
    except Exception as exc:
        # Includes NoGitHubTokenAvailable: only orgs with an installation are candidates, so this is a token that
        # could not be minted. Recording it holds the org back for FAILURE_RETRY instead of retrying every tick.
        return _record_failure(db, tenant_id, org_login, exc)
    # Read what the scan needs first: any SELECT after the marker commit would open a transaction that stays
    # idle (pinning the vacuum horizon, killable by idle_in_transaction_session_timeout) for the whole scan.
    try:
        score_hygiene = org_scores_hygiene(org)
        exclude_repos = org_scoring_exclusions(org)
        stored_identity = load_stored_identity(db, tenant_id)
    except Exception as exc:
        return _record_failure(db, tenant_id, org_login, exc)
    # Commit the marker (releasing the transaction-scoped lock) before the long GitHub work.
    audit_repo.write(db, actor=ACTOR, action="scan.scheduled_started", target=org_login, payload={}, tenant_id=tenant_id)
    try:
        result = get_overview(
            owner=org_login,
            token=token,
            account_type="Organization",
            score_hygiene=score_hygiene,
            stored_identity=stored_identity,
            exclude_repos=exclude_repos,
        )
        scored = [c for c in result["checks"] if c.get("scored")]
        if scored and all(c["status"] == "error" for c in scored):
            raise ScanAllErrored(f"all {len(scored)} scored checks errored")
        previous = scan_service.persist_scan_and_alert(db, org, result, tenant_id, actor=ACTOR)
        audit_repo.write(
            db, actor=ACTOR, action="scan.scheduled", target=org_login,
            payload={"cadence": cadence, "score": result["score"], "previous_score": previous["score"] if previous else None},
            tenant_id=tenant_id,
        )
    except Exception as exc:
        # The GitHub calls were already spent, so the attempt still counts against MAX_SCANS_PER_TICK.
        _record_failure(db, tenant_id, org_login, exc)
    return True


def _failure_reason(exc: Exception) -> str:
    """The reason shown to org admins. Only errors whose text is ours or GitHub's are passed on (redacted);
    anything else (a database error, say) could carry SQL or internals, so it gets a fixed sentence and the
    details stay in the server log."""
    if isinstance(exc, (ScanAllErrored, httpx.HTTPError)):
        return sanitize_error(str(exc))[:200]
    return "Unexpected error; see the server log."


def _record_failure(db: Session, tenant_id: int, org_login: str, exc: Exception) -> bool:
    """Log and audit a failed attempt so the org is retried only after FAILURE_RETRY."""
    db.rollback()
    logger.exception("scheduled scan failed for %s", org_login, exc_info=exc)
    set_session_tenant(db, tenant_id)
    audit_repo.write(
        db, actor=ACTOR, action="scan.scheduled_failed", target=org_login,
        payload={"error": type(exc).__name__, "reason": _failure_reason(exc)}, tenant_id=tenant_id,
    )
    return False


def run_scheduled_scan_sweep(db: Session) -> None:
    instance = instance_cadence()
    now = datetime.now(timezone.utc)

    # tenants has no RLS (identity table) -- read freely, then scope per tenant below.
    rows = db.execute(
        text(
            "SELECT t.id, o.id, o.github_login, o.scheduled_scans FROM tenants t "
            "JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'"
        )
    ).fetchall()

    candidates: list[tuple[datetime, int, int, str, str]] = []
    for tenant_id, org_id, org_login, override in rows:
        cadence = effective_cadence(override, instance)
        if cadence is None:
            continue
        try:
            # github_installations is tenant-isolated (RLS), so it can only be read with the tenant set.
            set_session_tenant(db, tenant_id)
            if not _has_installation(db, org_id):
                continue
            since = _due_since(db, org_login, tenant_id, cadence, now)
        except Exception:
            db.rollback()
            logger.exception("scheduled scan: due check failed for tenant %d", tenant_id)
            continue
        if since is not None:
            candidates.append((since, tenant_id, org_id, org_login, cadence))

    scanned = 0
    ordered = sorted(candidates)
    for _, tenant_id, org_id, org_login, cadence in ordered:
        if scanned >= MAX_SCANS_PER_TICK:
            logger.info("scheduled scan: per-tick cap of %d reached; %d org(s) still due", MAX_SCANS_PER_TICK, len(ordered) - scanned)
            break
        try:
            if _scan_one(db, org_id, tenant_id, org_login, cadence, now):
                scanned += 1
        except Exception:
            db.rollback()
            logger.exception("scheduled scan: iteration failed for tenant %d", tenant_id)
