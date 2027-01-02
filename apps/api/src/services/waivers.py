"""Check waivers: accepted-risk exceptions that keep a failing check out of the score.

A waiver covers one check, for the whole org or for named repos, and always expires. While it is active
the check is stamped ``waived`` and ``scored=False`` (excluded from numerator and denominator, like
``not_applicable``) but stays in the scan, so nothing is hidden. Applying happens in one place,
``scan_service.persist_scan``, which every org scan path (session, API token, scheduled, a member's
personal scan) goes through, so the dashboard, badge, score API and alerts all see the same score.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from checks.github_checks import (
    BranchProtectionEnabled,
    CodeScanningCheck,
    DefaultBranchNoForcePushCheck,
    DependabotAlertsCheck,
    MAX_AFFECTED_REPOS,
    OrgMFARequired,
    SecretScanningEnabled,
)
from checks.hygiene_checks import DependabotAlertsEnabled, HYGIENE_CHECKS, SecretScanningPushProtection
from checks.identity_checks import MembersWithout2FA, OutsideCollaboratorsWithAdmin

from src.core.db import CheckWaiver
from src.repositories import waiver_repo
from src.services.analytics_service import tally

# A waiver is a temporary exception, not a permanent opt-out.
MAX_WAIVER_DAYS = 90
MAX_WAIVERS_PER_TENANT = 100
# How long before a waiver lapses admins are warned, widest first. Each window is announced once.
WARNING_DAYS = (7, 1)


def warning_stage(expires_at: datetime, now: datetime) -> int:
    """How many of the ``WARNING_DAYS`` windows ``expires_at`` is already inside (0 = none, 1 = within the
    first, 2 = within both). A waiver's ``expiry_warning_stage`` below this is a warning still to announce."""
    remaining = expires_at - now
    return sum(remaining <= timedelta(days=days) for days in WARNING_DAYS)

# Checks whose result never names the failing repos (org-level MFA; the hygiene checks only report counters,
# except the ones that name the repos they flag), so a repo-scoped waiver for one can never match and would
# silently do nothing: only org-wide ones are accepted.
_NAMES_REPOS = (SecretScanningPushProtection, DependabotAlertsEnabled)
ORG_WIDE_ONLY_CHECK_IDS = frozenset(
    cls.metadata.check_id
    for cls in (OrgMFARequired, *HYGIENE_CHECKS, MembersWithout2FA, OutsideCollaboratorsWithAdmin)
    if cls not in _NAMES_REPOS
)

# Every check an admin can waive, in the order the UI offers them.
WAIVABLE_CHECKS = (
    OrgMFARequired,
    BranchProtectionEnabled,
    SecretScanningEnabled,
    DependabotAlertsCheck,
    CodeScanningCheck,
    DefaultBranchNoForcePushCheck,
    *HYGIENE_CHECKS,
    MembersWithout2FA,
    OutsideCollaboratorsWithAdmin,
)

KNOWN_CHECK_IDS = frozenset(cls.metadata.check_id for cls in WAIVABLE_CHECKS)


def waivable_checks() -> list[dict]:
    """The catalog the waiver form offers; the same sets ``_validate`` enforces, so they cannot drift."""
    return [
        {"id": cls.metadata.check_id, "title": cls.metadata.title, "org_wide_only": cls.metadata.check_id in ORG_WIDE_ONLY_CHECK_IDS}
        for cls in WAIVABLE_CHECKS
    ]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def max_expiry(now: datetime) -> datetime:
    return now + timedelta(days=MAX_WAIVER_DAYS)


def _stamp(waivers: list[CheckWaiver], until: datetime, repos: list[str] | None) -> dict:
    def distinct(values: list[str]) -> str:
        return "; ".join(dict.fromkeys(values))

    return {
        "waiver_ids": [w.id for w in waivers],
        "until": _aware(until).isoformat(),
        "reason": distinct([w.reason for w in waivers]),
        "owner": distinct([w.owner for w in waivers]),
        "repos": repos,
    }


def _waiver_for(check: dict, waivers: list[CheckWaiver]) -> dict | None:
    """The ``waived`` stamp for `check`, or None when no waiver covers what is failing.

    Only a check that is *failing* is waived. A passing one would shrink the denominator and make the
    score worse; an errored one means Clevis could not evaluate it (missing scope, rate limit), which an
    accepted-risk waiver must not hide, so it stays scored. A repo-scoped waiver needs the check's own
    list of failing repos, which is capped; if that list may be truncated, or the check failed without
    naming repos, the waiver does not apply rather than guess."""
    if check.get("status") != "fail":
        return None
    mine = [w for w in waivers if w.check_id == check.get("id")]
    org_wide = [w for w in mine if w.repos is None]
    if org_wide:
        best = max(org_wide, key=lambda w: _aware(w.expires_at))
        return _stamp([best], best.expires_at, None)
    value = check.get("value")
    if not isinstance(value, dict):
        return None
    failing = value.get("repos")
    # The count is recorded when the original list reached the cap, even if deduplication
    # brought it below the cap. Keep those checks ineligible for repo-scoped waivers.
    if not failing or len(failing) >= MAX_AFFECTED_REPOS or "affected_repo_count" in value:
        return None
    scoped = [w for w in mine if w.repos]
    covered = {r.lower() for w in scoped for r in w.repos}
    if not {str(r).lower() for r in failing} <= covered:
        return None
    used = [w for w in scoped if {r.lower() for r in w.repos} & {str(r).lower() for r in failing}]
    return _stamp(used, min(_aware(w.expires_at) for w in used), sorted(str(r) for r in failing))


def _apply_stamp(check: dict, stamp: dict) -> None:
    # Waiving hides whether this failure counted. Keep that bit even if every informational check was waived.
    if check.get("informational") and isinstance(check.get("scored"), bool):
        stamp["scored_before_waiver"] = check["scored"]
    check["waived"] = stamp
    check["scored"] = False


def _scan_scores_hygiene(checks: list[dict], *, fallback: bool) -> bool:
    """All applicable informational checks share one policy. Older stamps need an unwaived peer, if any."""
    for check in checks:
        if not isinstance(check, dict) or not check.get("informational") or check.get("status") == "not_applicable":
            continue
        stamp = check.get("waived")
        scored = stamp.get("scored_before_waiver") if isinstance(stamp, dict) else check.get("scored")
        if isinstance(scored, bool):
            return scored
    return fallback


def rescored(checks: list[dict], *, score_hygiene: bool, waivers: list[CheckWaiver]) -> list[dict]:
    """Copies of stored `checks` re-stamped the way a scan under this policy would stamp them: ``scored`` from the
    hygiene setting, ``waived`` from `waivers`. Pure (nothing is saved); used to preview a policy without a rescan."""
    out = []
    for check in checks:
        check = {k: v for k, v in check.items() if k != "waived"}
        check["scored"] = check.get("status") != "not_applicable" and (score_hygiene or not check.get("informational"))
        stamp = _waiver_for(check, waivers)
        if stamp is not None:
            _apply_stamp(check, stamp)
        out.append(check)
    return out


def apply_to_result(db: Session, tenant_id: int, result: dict, now: datetime | None = None) -> None:
    """Stamp waived checks into a scan result and recompute its counts and score, in place."""
    now = now or datetime.now(timezone.utc)
    # RLS WITH CHECK/USING is strict equality on app.tenant_id, which the personal routes never set;
    # SET LOCAL to the tenant being scored is safe (same as scan_results_repo.insert).
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))
    waivers = waiver_repo.active_for_tenant(db, tenant_id, now)
    if not waivers:
        return
    changed = False
    for check in result["checks"]:
        stamp = _waiver_for(check, waivers)
        if stamp is not None:
            _apply_stamp(check, stamp)
            changed = True
    if changed:
        result["total_checks"], result["failed_checks"], result["score"] = tally(result["checks"])


def refresh_lapsed(
    db: Session, tenant_id: int, scan: dict, *, score_hygiene: bool, now: datetime | None = None
) -> dict:
    """Recheck existing waiver stamps against current coverage without modifying the stored scan.

    A waiver can change scope without changing its ID. Reapply active waivers only to previously
    waived checks so a newly covered failure still counts until the next scan. Return the original
    scan if no stamp changed.
    """
    checks = scan.get("checks") or []
    if not any(isinstance(c, dict) and isinstance(c.get("waived"), dict) for c in checks):
        return scan
    now = now or datetime.now(timezone.utc)
    db.execute(text(f"SET LOCAL app.tenant_id = {int(tenant_id)}"))  # check_waivers is RLS-scoped; see apply_to_result
    active = waiver_repo.active_for_tenant(db, tenant_id, now)
    scan_hygiene = _scan_scores_hygiene(checks, fallback=score_hygiene)
    out, changed = [], False
    for check in checks:
        if isinstance(check, dict) and isinstance(check.get("waived"), dict):
            current = rescored([check], score_hygiene=scan_hygiene, waivers=active)[0]
            # A refresh can change coverage, but cannot recover a missing historical scoring flag.
            if "waived" in current and "scored_before_waiver" not in check["waived"]:
                current["waived"].pop("scored_before_waiver", None)
            if current != check:
                check = current
                changed = True
        out.append(check)
    if not changed:
        return scan
    normalized = [{**c, "scored": c.get("scored", not c.get("informational"))} for c in out]
    total, failed, score = tally(normalized)
    return {**scan, "checks": out, "total_checks": total, "failed_checks": failed, "score": score}


def score_without_waivers(checks: list[dict], waiver_ids: set[int] | None = None) -> int | None:
    """The score of a stored scan's `checks` if waivers did not apply: every check carrying a ``waived`` stamp (or,
    with `waiver_ids`, only those whose stamp involves one of these waivers) counts again, via the same ``tally``
    the scan uses. A waived check was failing, so it comes back scored unless it is informational and hygiene
    scoring was off at the scan."""
    hygiene_scored = _scan_scores_hygiene(checks, fallback=False)
    restored = []
    for check in checks:
        stamp = check.get("waived")
        if isinstance(stamp, dict) and (waiver_ids is None or waiver_ids & set(stamp.get("waiver_ids") or [])):
            check = {k: v for k, v in check.items() if k != "waived"}
            check["scored"] = check.get("status") != "not_applicable" and (hygiene_scored or not check.get("informational"))
        restored.append({**check, "scored": check.get("scored", not check.get("informational"))})
    return tally(restored)[2]


def waiver_lift(scan: dict, waiver_ids: set[int] | None = None) -> int | None:
    """Points the waivers (all, or just `waiver_ids`) add to a stored scan's score; None when there is no score, 0
    when none applies. Negative-safe: a waiver never lowers a score, so a tiny rounding difference reads as 0."""
    if scan.get("score") is None:
        return None
    without = score_without_waivers(scan.get("checks") or [], waiver_ids)
    return 0 if without is None else max(0, scan["score"] - without)


def shared_expiry(waiver: CheckWaiver, active: list[CheckWaiver]) -> bool:
    """A single check loses coverage once, even if several waivers lapse together."""
    return any(
        w.id != waiver.id and w.check_id == waiver.check_id and _aware(w.expires_at) == _aware(waiver.expires_at)
        for w in active
    )


def expiry_score_drop(
    scan: dict, waiver: CheckWaiver, active: list[CheckWaiver], *, score_hygiene: bool,
    expiring_checks: set[str] | None = None,
) -> int | None:
    """Compare coverage at one expiry, for a single feed item or all checks warned about together."""
    if scan.get("score") is None:
        return None
    checks = scan.get("checks") or []
    score_hygiene = _scan_scores_hygiene(checks, fallback=score_hygiene)
    expires_at = _aware(waiver.expires_at)
    before = [w for w in active if _aware(w.expires_at) >= expires_at]
    # Each restored failure changes the denominator, so independent drops are not additive.
    losing = expiring_checks or {waiver.check_id}
    after = [w for w in before if w.check_id not in losing or _aware(w.expires_at) > expires_at]
    # Like refresh_lapsed, only revisit checks waived by the stored scan. A later
    # waiver can replace that coverage but cannot change an unstamped check.
    stamped, unchanged = [], []
    for check in checks:
        if isinstance(check.get("waived"), dict):
            stamped.append(check)
        else:
            unchanged.append({**check, "scored": check.get("scored", not check.get("informational"))})
    covered = tally(unchanged + rescored(stamped, score_hygiene=score_hygiene, waivers=before))[2]
    expired = tally(unchanged + rescored(stamped, score_hygiene=score_hygiene, waivers=after))[2]
    if covered is None or expired is None:
        return 0
    return max(0, covered - expired)
