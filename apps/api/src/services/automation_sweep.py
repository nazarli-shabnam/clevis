"""Per-tick work for the unattended-automation loop: stale-PR nudges, Dependabot auto-triage and clearing idle
Actions caches.

All are opt-in per repo (``automation_repo_settings``) and were manual-only; this runs them on a cadence.
It follows scheduled_scan_sweep.py and keeps its safety rails, because it writes to GitHub with nobody watching:
- installation tokens only (``client_token=None``): an org without a GitHub App is never touched, and a pasted
  token is never used for an unattended run;
- only repos an admin enabled for that feature, at most MAX_REPOS_PER_RUN per org, and at most
  MAX_ORGS_PER_TICK orgs per automation per tick, longest-waiting first;
- a per-tenant advisory lock plus a re-check of "is it still due" after taking it, so two API replicas don't
  both run the same org;
- a ``<name>.scheduled_started`` marker is committed before the GitHub work and refreshed as
  ``<name>.scheduled_running`` every RUN_HEARTBEAT_INTERVAL while it goes (so a run longer than IN_PROGRESS_WINDOW is
  not started a second time by another replica), a failure is recorded as
  ``<name>.scheduled_failed`` and retried only after FAILURE_RETRY, and success as ``<name>.scheduled``;
- every write to a PR is audited under the system actor, exactly like the manual run;
- a run in which any repository or PR errored is recorded as failed (retried after FAILURE_RETRY), not as a
  success that would hold the rest back for a whole cadence; a missing/unmintable token is recorded the same
  way, so such orgs cannot occupy every per-tick slot;
- when an org enables more than MAX_REPOS_PER_RUN repos, each run takes the next window of them;
- a repo whose PR listing GitHub answers 404 or 301 for (deleted, removed from the installation, or renamed) is a
  stale opt-in: it is audited and skipped, not counted as a failure, so it cannot fail every run of the org (a 404
  on a later PR write is still a failure).
The nudge mode (``pr_nudge_mode``) and stale-days settings apply as for a manual nudge. Mode ``off`` runs
nothing and records nothing, so the first run after it is turned on is not held back by a skipped one.
"""

import logging
import threading
from fnmatch import fnmatchcase
from types import SimpleNamespace
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core._sanitize import sanitize_error
from src.core.app_config import get_config
from src.core.db import SessionLocal, set_session_tenant
from src.repositories import audit_repo, automation_settings_repo
from src.services import automation_failures, dependabot_triage, notifications, pr_nudge, stale_cache_clear
from src.services.github_client import GitHubClient
from src.services.scan_schedule import CADENCE_INTERVAL
from src.services.sweep_lock import try_acquire_sweep_slot
from src.services.token_resolution import SAVED_TOKEN_HINT, NoGitHubTokenAvailable, resolve_org_token

logger = logging.getLogger(__name__)


class AutomationRunFailed(RuntimeError):
    """A run that failed for some of its repositories. The text is ours, so it is safe to show to org admins."""


MAX_ORGS_PER_TICK = 3
MAX_REPOS_PER_RUN = 20
_GRACE = timedelta(hours=1)
FAILURE_RETRY = timedelta(hours=6)
IN_PROGRESS_WINDOW = timedelta(hours=1)
# A run that outlasts IN_PROGRESS_WINDOW would look dead to another replica and be started again, so a live run
# records `<name>.scheduled_running` this often (well inside the window) from a thread with its own session.
RUN_HEARTBEAT_INTERVAL = timedelta(minutes=20)
# An org that opts in while the instance cadence is off runs weekly, the gentlest setting.
_OPT_IN_DEFAULT = "weekly"


def instance_cadence(config_key: str) -> str:
    raw = (get_config(config_key, "off") or "off").strip().lower()
    return raw if raw in CADENCE_INTERVAL else "off"


def effective_cadence(override: bool | None, instance: str) -> str | None:
    """True = on, False = off, NULL = follow the instance; an opt-in with the instance off runs weekly."""
    if override is False:
        return None
    if instance in CADENCE_INTERVAL:
        return instance
    return _OPT_IN_DEFAULT if override is True else None


def _repo_parts(full_repo: str) -> tuple[str, str]:
    owner, _, name = full_repo.partition("/")
    return owner, name


# Deleted or no longer visible to the installation (404), or renamed/transferred (301, not followed).
_STALE_REPO_STATUSES = (301, 404)


def _is_stale_repo(exc: Exception, owner: str, name: str) -> bool:
    """Only the repo's PR listing failing says the repo is gone; a 404 on a later PR write is a real failure."""
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code in _STALE_REPO_STATUSES
        and exc.request.url.path.endswith(f"/repos/{owner}/{name}/pulls")
    )


def _run_pr_nudges(db: Session, client: GitHubClient, tenant_id: int, org_login: str, repos: list, actor: str) -> dict:
    mode = get_config(pr_nudge.MODE_KEY, pr_nudge.DEFAULT_MODE)
    stale_days = pr_nudge.configured_stale_days()
    nudged_total, failed, stale = 0, 0, 0
    for setting in repos:
        owner, name = _repo_parts(setting.repo)
        try:
            results = pr_nudge.run_nudge_sweep(client, owner, name, stale_days=stale_days, mode=mode)
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            payload = {"mode": mode, "stale_days": stale_days, "error": type(exc).__name__}
            if _is_stale_repo(exc, owner, name):
                stale += 1
                payload["stale_repo"] = exc.response.status_code
            else:
                failed += 1
            audit_repo.write(db, actor, "pr_nudge.sweep", setting.repo, payload, tenant_id=tenant_id)
            continue
        acted = [asdict(r) for r in results if r.action in ("commented", "labeled", "error")]
        if any(r["action"] == "error" for r in acted):
            failed += 1
        audit_repo.write(
            db, actor, "pr_nudge.sweep", setting.repo,
            {"mode": mode, "stale_days": stale_days, "results": acted}, tenant_id=tenant_id,
        )
        nudged = [r for r in acted if r["action"] in ("commented", "labeled")]
        nudged_total += len(nudged)
        try:
            notifications.notify_stale_prs(db, tenant_id, owner, name, nudged, actor=actor)
        except Exception:
            db.rollback()
            logger.exception("stale PR summary alert failed for %s", setting.repo)
        db.commit()  # the destination lookup may have begun a transaction; don't hold it over the next repo's GitHub calls
    if failed:
        raise AutomationRunFailed(f"{failed} of {len(repos)} repositories failed")
    return {"repos": len(repos), "nudged": nudged_total, "failed": failed, "stale": stale}


def _run_dependabot_triage(
    db: Session, client: GitHubClient, tenant_id: int, org_login: str, repos: list, actor: str
) -> dict:
    acted, failed, stale = 0, 0, 0
    for setting in repos:
        owner, name = _repo_parts(setting.repo)
        try:
            decisions = dependabot_triage.triage(
                client, owner, name, enabled=True,
                mode=setting.mode or dependabot_triage.MODE_APPROVE_ONLY,
                merge_method=(setting.extra or {}).get("merge_method", "squash"),
                dry_run=False,
                policy=dependabot_triage.Policy.from_extra(setting.extra),
            )
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            if _is_stale_repo(exc, owner, name):
                stale += 1
                audit_repo.write(
                    db, actor, "dependabot_triage.stale_repo", setting.repo,
                    {"reason": type(exc).__name__, "status": exc.response.status_code}, tenant_id=tenant_id,
                )
                continue
            failed += 1
            audit_repo.write(
                db, actor, "dependabot_triage.error", setting.repo, {"reason": type(exc).__name__}, tenant_id=tenant_id
            )
            continue
        if any(d.action in ("error", "merge_failed") for d in decisions):
            failed += 1
        acted += sum(d.action in ("approved", "merged") for d in decisions)
        dependabot_triage.audit_decisions(db, actor, setting.repo, decisions, tenant_id)
    if failed:
        raise AutomationRunFailed(f"{failed} of {len(repos)} repositories failed")
    return {"repos": len(repos), "acted": acted, "failed": failed, "stale": stale}


def _run_stale_cache_clear(
    db: Session, client: GitHubClient, tenant_id: int, org_login: str, repos: list, actor: str
) -> dict:
    deleted_total, kept_total, failed, stale = 0, 0, 0, 0
    for setting in repos:
        owner, name = _repo_parts(setting.repo)
        extra = setting.extra or {}
        idle_days = int(extra.get("idle_days", stale_cache_clear.DEFAULT_IDLE_DAYS))
        try:
            outcome = stale_cache_clear.clear_idle_caches(
                client, owner, name, idle_days, keep=stale_cache_clear.KeepRules.from_extra(extra)
            )
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            payload = {"idle_days": idle_days, "error": type(exc).__name__}
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in _STALE_REPO_STATUSES:
                stale += 1  # deleted, renamed or removed from the installation: a stale opt-in, not a failure
                payload["stale_repo"] = exc.response.status_code
            else:
                failed += 1
            audit_repo.write(db, actor, "stale_cache_clear.sweep", setting.repo, payload, tenant_id=tenant_id)
            continue
        deleted_total += outcome.deleted
        kept_total += outcome.kept
        audit_repo.write(
            db, actor, "stale_cache_clear.sweep", setting.repo,
            {"idle_days": idle_days, "deleted": outcome.deleted, "kept": outcome.kept}, tenant_id=tenant_id,
        )
    if failed:
        raise AutomationRunFailed(f"{failed} of {len(repos)} repositories failed")
    return {"repos": len(repos), "deleted": deleted_total, "kept": kept_total, "failed": failed, "stale": stale}


@dataclass(frozen=True)
class Automation:
    name: str  # audit-action prefix and advisory-lock key
    config_key: str  # instance cadence (app_config)
    override_column: str  # orgs column; a constant, never user input
    feature: str  # automation_repo_settings.feature
    run: Callable[[Session, GitHubClient, int, str, list, str], dict]
    # False while the automation is switched off instance-wide: nothing is selected, run or recorded.
    available: Callable[[], bool] = lambda: True

    @property
    def actor(self) -> str:
        return f"system:{self.name}"


def _pr_nudge_available() -> bool:
    return get_config(pr_nudge.MODE_KEY, pr_nudge.DEFAULT_MODE) in pr_nudge.MODES and get_config(pr_nudge.MODE_KEY, pr_nudge.DEFAULT_MODE) != "off"


AUTOMATIONS = (
    Automation("pr_nudge", "pr_nudge_cadence", "pr_nudge_schedule", "pr_nudge", _run_pr_nudges, _pr_nudge_available),
    Automation(
        "dependabot_triage", "dependabot_triage_cadence", "dependabot_triage_schedule", "dependabot_triage",
        _run_dependabot_triage,
    ),
    Automation(
        "stale_cache_clear", "stale_cache_clear_cadence", "stale_cache_clear_schedule", "stale_cache_clear",
        _run_stale_cache_clear,
    ),
)


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _last_action_at(db: Session, tenant_id: int, action: str) -> datetime | None:
    row = db.execute(
        text("SELECT MAX(created_at) FROM audit_logs WHERE tenant_id = :t AND action = :a"),
        {"t": tenant_id, "a": action},
    ).fetchone()
    return _aware(row[0]) if row else None


def _due_since(db: Session, auto: Automation, tenant_id: int, cadence: str, now: datetime) -> datetime | None:
    """None when the org is not due, else when it last ran (the epoch if never), to run the longest-waiting first."""
    last_run = _last_action_at(db, tenant_id, f"{auto.name}.scheduled")
    if last_run is not None and now - last_run < CADENCE_INTERVAL[cadence] - _GRACE:
        return None
    failed = _last_action_at(db, tenant_id, f"{auto.name}.scheduled_failed")
    if failed is not None and now - failed < FAILURE_RETRY:
        return None
    started = max(
        filter(
            None,
            (
                _last_action_at(db, tenant_id, f"{auto.name}.scheduled_started"),
                _last_action_at(db, tenant_id, f"{auto.name}.scheduled_running"),
            ),
        ),
        default=None,
    )
    if started is not None and now - started < IN_PROGRESS_WINDOW and (last_run is None or started > last_run):
        return None  # another replica (or an earlier tick) is running it right now
    return last_run or datetime.fromtimestamp(0, tz=timezone.utc)


def _has_installation(db: Session, org_id: int) -> bool:
    return (
        db.execute(
            text("SELECT 1 FROM github_installations WHERE org_id = :o AND installation_id IS NOT NULL LIMIT 1"),
            {"o": org_id},
        ).first()
        is not None
    )


def _enabled_rows(db: Session, tenant_id: int, feature: str) -> list:
    """Every saved row when at least one opts something in (a repo or a name pattern), else nothing. Disabled rows
    come along because an explicit per-repo opt-out wins over a pattern."""
    rows = [s for s in automation_settings_repo.list_for_feature(db, tenant_id, feature) if "/" in s.repo]
    return rows if any(s.enabled for s in rows) else []


def _targets(
    rows: list, client: GitHubClient, org_login: str, run_index: int = 0, errors: list | None = None
) -> list:
    """The repos for one run: the explicitly enabled ones plus the installation's repositories matching an enabled
    name pattern that have no row of their own. All of them, or, past MAX_REPOS_PER_RUN, the window ``run_index``
    selects. With ``errors`` given, a failed repository listing is added to it and the named repos still run."""
    patterns = [r for r in rows if r.enabled and automation_settings_repo.is_pattern(r.repo)]
    explicit = {r.repo: r for r in rows if not automation_settings_repo.is_pattern(r.repo)}
    matched: dict = {}
    if patterns:
        try:
            for repo in client.request_paginated("/installation/repositories", items_key="repositories"):
                name = str(repo.get("full_name", "")).lower()
                if repo.get("archived") or name in explicit or not name.startswith(f"{org_login.lower()}/"):
                    continue
                matching = [p for p in patterns if fnmatchcase(name, p.repo)]
                if matching:
                    # Several patterns: the longest idle threshold, so overlapping ones delete the least.
                    chosen = max(matching, key=lambda p: int((p.extra or {}).get("idle_days", 0)))
                    matched[name] = SimpleNamespace(repo=name, mode=chosen.mode, extra=chosen.extra)
        except Exception as exc:
            if errors is None or not any(r.enabled for r in explicit.values()):
                raise
            logger.warning("could not list repositories for %s's name patterns", org_login, exc_info=True)
            errors.append(exc)

    def window(repos: list, size: int) -> list:
        if len(repos) > size > 0:
            start = (run_index * size) % len(repos)
            repos = repos[start:] + repos[:start]
        return repos[:size]

    # Repos an admin named go first, so a broad pattern cannot push them out of most runs; a quarter of the run is
    # still kept for pattern matches, or enough named repos would mean no match is ever processed.
    reserved = min(len(matched), MAX_REPOS_PER_RUN // 4)
    named = window([explicit[n] for n in sorted(explicit) if explicit[n].enabled], MAX_REPOS_PER_RUN - reserved)
    return named + window([matched[n] for n in sorted(matched)], MAX_REPOS_PER_RUN - len(named))


def _failure_reason(exc: Exception) -> str:
    """The reason shown to org admins and sent to destinations. Only our own messages are passed on (redacted);
    anything else (a database error, say) could carry SQL or internals, so it stays the class name and the details
    are in the server log."""
    if isinstance(exc, (AutomationRunFailed, NoGitHubTokenAvailable)):
        # The alert and the feed put the reason inside a sentence of their own.
        # Scheduled runs never use a saved token, so don't suggest adding one.
        return sanitize_error(str(exc)).replace(SAVED_TOKEN_HINT, "").rstrip(".")
    return type(exc).__name__


def _record_failure(db: Session, auto: Automation, tenant_id: int, org_login: str, exc: Exception) -> bool:
    db.rollback()
    logger.exception("scheduled %s failed for %s", auto.name, org_login, exc_info=exc)
    set_session_tenant(db, tenant_id)
    audit_repo.write(
        db, actor=auto.actor, action=f"{auto.name}.scheduled_failed", target=org_login,
        payload={"error": _failure_reason(exc)}, tenant_id=tenant_id,
    )
    _alert_failure(db, auto, tenant_id, org_login)
    return False


def _alert_failure(db: Session, auto: Automation, tenant_id: int, org_login: str) -> None:
    """Tell ``automation_failed`` destinations a scheduled run failed, at most once a day per automation (a failing
    run is retried every FAILURE_RETRY, so unthrottled it would message every six hours). Best-effort: the failure
    is already recorded, and a problem here must not turn into a second failure of the run."""
    try:
        now = datetime.now(timezone.utc)
        # Held until the marker commits: a replica that loses the race skips, so the day's alert goes out once.
        if not try_acquire_sweep_slot(db, f"{auto.name}.failure_alert", tenant_id):
            return
        if not automation_failures.alert_due(db, tenant_id, auto.name, now):
            return
        failure = automation_failures.current_failure(db, tenant_id, auto.name)
        if failure is None:
            return
        # The marker first: a destination that hangs or errors must not make the next tick alert again.
        audit_repo.write(
            db, actor=auto.actor, action=f"{auto.name}.failure_alerted", target=org_login,
            payload={"consecutive_failures": failure.consecutive}, tenant_id=tenant_id,
        )
        notifications.notify_scheduled_automation_failed(
            db, tenant_id, org_login, failure.label, failure.consecutive, failure.reason, actor=auto.actor
        )
    except Exception:
        db.rollback()
        logger.exception("scheduled %s: could not send the failure alert for tenant %d", auto.name, tenant_id)


class _RunHeartbeat:
    """Context manager: while a scheduled run is going, records ``<name>.scheduled_running`` every
    RUN_HEARTBEAT_INTERVAL so another replica's due check (see _due_since) keeps seeing it as in progress."""

    def __init__(self, auto: "Automation", tenant_id: int, org_login: str):
        self._auto, self._tenant_id, self._org_login = auto, tenant_id, org_login
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"{auto.name}-run-heartbeat", daemon=True)

    def _loop(self) -> None:
        while not self._stop.wait(RUN_HEARTBEAT_INTERVAL.total_seconds()):
            try:
                with SessionLocal() as session:  # its own: a Session is not safe to share across threads
                    audit_repo.write(
                        session, actor=self._auto.actor, action=f"{self._auto.name}.scheduled_running",
                        target=self._org_login, payload={}, tenant_id=self._tenant_id,
                    )
            except Exception:
                logger.warning("scheduled %s: could not record the run heartbeat", self._auto.name, exc_info=True)

    def __enter__(self) -> "_RunHeartbeat":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()


def _run_one(db: Session, auto: Automation, org_id: int, tenant_id: int, org_login: str, cadence: str, now: datetime) -> bool:
    set_session_tenant(db, tenant_id)
    if not try_acquire_sweep_slot(db, auto.name, tenant_id):
        return False
    if _due_since(db, auto, tenant_id, cadence, now) is None:  # re-check under the lock
        db.commit()
        return False
    try:
        # One token backs the whole run (up to MAX_REPOS_PER_RUN repos): ask for one with the job TTL, not
        # whatever is cached, which may expire a minute into the run.
        token = resolve_org_token(db, org_id=org_id, account_login=org_login, client_token=None, for_job=True)
    except Exception as exc:
        # Includes NoGitHubTokenAvailable: record it so FAILURE_RETRY moves this org out of the candidates and
        # the next ones get their slot, instead of the same unmintable orgs being picked every tick.
        return _record_failure(db, auto, tenant_id, org_login, exc)
    # One window per cadence period, so a run after the previous one starts at the next repos.
    run_index = int(now.timestamp() // CADENCE_INTERVAL[cadence].total_seconds())
    rows = _enabled_rows(db, tenant_id, auto.feature)
    if not rows:
        db.commit()
        return False
    # Detach the loaded settings so the marker commit does not expire them: reading ``setting.repo`` afterwards
    # would otherwise begin a transaction that sits idle through the GitHub work.
    for setting in rows:
        db.expunge(setting)
    # Commit the marker (releasing the transaction-scoped lock) before the long GitHub work.
    audit_repo.write(db, actor=auto.actor, action=f"{auto.name}.scheduled_started", target=org_login, payload={}, tenant_id=tenant_id)
    try:
        with _RunHeartbeat(auto, tenant_id, org_login):
            client = GitHubClient(token)
            listing_errors: list = []
            repos = _targets(rows, client, org_login, run_index, listing_errors)
            summary = auto.run(db, client, tenant_id, org_login, repos, auto.actor)
        if listing_errors:  # recorded as a failed run, so it is retried and admins are told
            raise AutomationRunFailed(
                f"could not list repositories for name patterns ({type(listing_errors[0]).__name__}); "
                "repositories enabled by name were processed"
            )
        audit_repo.write(
            db, actor=auto.actor, action=f"{auto.name}.scheduled", target=org_login,
            payload={"cadence": cadence, **summary}, tenant_id=tenant_id,
        )
    except Exception as exc:
        return _record_failure(db, auto, tenant_id, org_login, exc)
    return True


def run_automation_sweep(db: Session) -> None:
    now = datetime.now(timezone.utc)
    for auto in AUTOMATIONS:
        if not auto.available():
            continue
        instance = instance_cadence(auto.config_key)
        # tenants has no RLS (identity table) -- read freely, then scope per tenant below.
        rows = db.execute(
            text(
                f"SELECT t.id, o.id, o.github_login, o.{auto.override_column} FROM tenants t "  # noqa: S608 (constant column)
                "JOIN orgs o ON o.id = t.org_id WHERE t.kind = 'org'"
            )
        ).fetchall()
        candidates: list[tuple[datetime, int, int, str, str]] = []
        for tenant_id, org_id, org_login, override in rows:
            cadence = effective_cadence(override, instance)
            if cadence is None:
                continue
            try:
                # github_installations and automation_repo_settings are tenant-isolated: read with the tenant set.
                set_session_tenant(db, tenant_id)
                if not _has_installation(db, org_id) or not _enabled_rows(db, tenant_id, auto.feature):
                    continue
                since = _due_since(db, auto, tenant_id, cadence, now)
            except Exception:
                db.rollback()
                logger.exception("scheduled %s: due check failed for tenant %d", auto.name, tenant_id)
                continue
            if since is not None:
                candidates.append((since, tenant_id, org_id, org_login, cadence))
        ordered = sorted(candidates)
        for _, tenant_id, org_id, org_login, cadence in ordered[:MAX_ORGS_PER_TICK]:
            try:
                _run_one(db, auto, org_id, tenant_id, org_login, cadence, now)
            except Exception:
                db.rollback()
                logger.exception("scheduled %s: iteration failed for tenant %d", auto.name, tenant_id)
        if len(ordered) > MAX_ORGS_PER_TICK:
            logger.info("scheduled %s: per-tick cap of %d reached; %d org(s) still due", auto.name, MAX_ORGS_PER_TICK, len(ordered) - MAX_ORGS_PER_TICK)
