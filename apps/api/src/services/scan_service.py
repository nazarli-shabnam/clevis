"""Storing a scan and alerting on a score drop, shared by the session scan routes, the API-token scan
route and the periodic scheduled-scan sweep (so all three apply exactly the same rules)."""

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from src.repositories import scan_results_repo
from src.services import notifications, waivers

logger = logging.getLogger(__name__)

_FAILING = {"fail", "error"}


class ScanAllErrored(Exception):
    """GitHub could not be read (expired token, rate limit, outage): every scored check errored, the repository list
    failed, or no repository could be read. The result is not stored, because the badge, score API and CI gate would publish its score."""

    # Shown to the caller: by the app's 502 handler, and as the result of an async scan job.
    detail = (
        "GitHub could not be read: the repository list failed, no repository could be read, or every scored check "
        "errored (expired or revoked token, missing permissions, rate limit, a GitHub outage or more than 5,000 "
        "repositories). The scan was not stored and the previous score stays. Check the GitHub token and try again "
        "later."
    )


def _assert_assessed(result: dict) -> None:
    # Checks that don't read the list (org MFA, stored identity) can still pass, so "all errored" misses this.
    if result.get("repo_list_failed"):
        raise ScanAllErrored("could not list the repositories")
    if result.get("repo_reads_failed"):
        raise ScanAllErrored("could not read any repository")
    scored = [c for c in result["checks"] if c.get("scored")]
    if scored and all(c["status"] == "error" for c in scored):
        raise ScanAllErrored(f"all {len(scored)} scored checks errored")


def persist_scan(
    db: Session,
    result: dict,
    tenant_id: int | None,
    scanned_by_user_id: int | None = None,
    owner: str | None = None,
) -> None:
    _assert_assessed(result)  # before waivers rewrite `scored`
    if tenant_id is not None:
        # Mutates `result`, so the caller's response, the stored row and the alert comparison all agree.
        waivers.apply_to_result(db, tenant_id, result)
    scan_results_repo.insert(
        db,
        owner=owner or result["owner"],
        score=result["score"],
        total_checks=result["total_checks"],
        failed_checks=result["failed_checks"],
        checks=result["checks"],
        tenant_id=tenant_id,
        scanned_by_user_id=scanned_by_user_id,
    )


def comparable_scans(previous: dict, result: dict) -> bool:
    """Whether a score drop between two scans reflects a real change worth alerting on.

    An errored check (GitHub hiccup, missing permission) lowers the score without the org getting
    worse, and a different set of scored checks (e.g. ``score_hygiene_checks`` toggled) means the two
    scores aren't on the same basis. Rows stored before the ``scored`` stamp count as scored unless informational.

    A waiver is not a different basis: it only hides a failure from the score, so a waived (real, non-informational)
    check counts as scored here. Otherwise a waiver that lapses or is revoked between two scans would make them
    incomparable and swallow the resulting score drop (#1326)."""
    def scored_ids(checks: list[dict]) -> set[str]:
        return {
            c.get("id")
            for c in checks
            if c.get("scored", not c.get("informational"))
            or (c.get("waived") and c.get("status") != "not_applicable" and not c.get("informational"))
        }

    if scan_results_repo.has_errored_check([*previous["checks"], *result["checks"]]):
        return False
    return scored_ids(previous["checks"]) == scored_ids(result["checks"])


def classify_check_change(old: dict | None, new: dict) -> str | None:
    """How one check moved between two scans; None when it did not change in a way worth showing."""
    # A waived check is an accepted risk, not a regression to chase: it is left out of the change list
    # (it keeps its "waived" badge on the Security page).
    was_failing = old is not None and old.get("status") in _FAILING and not old.get("waived")
    is_failing = new.get("status") in _FAILING and not new.get("waived")
    if is_failing and not was_failing:
        return "newly_failing"
    if is_failing and was_failing:
        return "still_failing"
    # Only a real failure that now passes counts as fixed: an earlier transient error is not a remediation.
    if old is not None and old.get("status") == "fail" and new.get("status") == "pass":
        return "newly_passing"
    return None


def failing_since(history: list[tuple[datetime, dict[str, dict]]], check_id: str) -> tuple[datetime | None, bool]:
    """When the check's current uninterrupted failing streak began, from scans newest first (each one is its
    created_at and its checks by id). Errored scans are skipped rather than ending the streak, a scan that lacks
    the check says nothing, and a pass, a not-applicable result or a waiver ends it. The bool is True when the
    streak reaches the oldest scan given, so the real start may be earlier. (None, False) when it never failed."""
    since = None
    for created_at, checks in history:
        check = checks.get(check_id)
        if check is None or (check.get("status") == "error" and not check.get("waived")):
            continue
        if check.get("status") != "fail" or check.get("waived"):
            return since, False
        since = created_at
    return since, since is not None


def persist_scan_and_alert(
    db: Session,
    org,
    result: dict,
    tenant_id: int,
    *,
    actor: str = "system",
    scanned_by_user_id: int | None = None,
    owner: str | None = None,
) -> dict | None:
    """Store an org scan and alert if it dropped from the org's previous one.

    The baseline matches on tenant and case-insensitive owner, so scans typed in different casing (UI
    vs CI token) see each other. Used by both the session and API-token scan paths. `actor` is who the
    alert is audited as ("system" for a session scan, the token for a CI scan). Returns the previous scan
    (or None) so callers can record it.

    The alert compares against the newest scan *without* errored checks, not simply the newest: otherwise a
    real drop that lands right after an errored scan would never be reported (the errored scan is not
    comparable, and the next scan compares against the already-lowered one)."""
    previous = scan_results_repo.latest_with_checks(db, org.github_login, tenant_id)
    baseline = previous
    if previous and not scan_results_repo.is_clean_baseline(previous):
        baseline = scan_results_repo.latest_without_errors(db, org.github_login, tenant_id)
    persist_scan(db, result, tenant_id=tenant_id, scanned_by_user_id=scanned_by_user_id, owner=owner)
    if baseline and comparable_scans(baseline, result):
        notify_score_drop_best_effort(db, org, baseline["score"], result["score"], actor=actor)
    return previous


def notify_score_drop_best_effort(db: Session, org, previous: int | None, current: int | None, *, actor: str = "system") -> None:
    # A chat-webhook problem must never fail or slow-fail the scan the user actually asked for.
    try:
        notifications.notify_score_drop(db, org.tenant_id, org.github_login, previous, current, actor=actor)
    except Exception:
        db.rollback()
        logger.exception("score-drop notification failed for %s", org.github_login)
