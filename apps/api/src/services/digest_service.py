"""Build the leadership digest for one org tenant: a scheduled summary (security score
movement, open risk items, recent team activity) using only data Clevis already stores.
Delivery + scheduling live in digest_sweep.py / digest_loop.py.
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text, tuple_
from sqlalchemy.orm import Session

from src.core.db import Org, ScanResult, SecurityAlert
from src.repositories import scan_results_repo, waiver_repo, waiver_request_repo
from src.services import dependabot_burndown, waivers
from src.services.notifications import notifications_url
from src.services.scan_service import classify_check_change, comparable_scans
from src.services.sla_breach_sweep import breached_condition

logger = logging.getLogger(__name__)

_ACTIVITY_WINDOW_DAYS = 7
_MAX_RISK_ITEMS = 8
_BASELINE_LOOKBACK = 10  # Same history window as the score-drop alert and notification feed.


@dataclass
class DigestContent:
    org_login: str
    period_label: str
    latest_score: int | None
    previous_score: int | None
    scanned_at: datetime | None
    # False when the previous scan had an errored check or scored a different set of checks: the two scores are
    # not on the same basis, so no delta is shown (same rule as the score-drop alert).
    scores_comparable: bool = True
    failing_checks: list[str] = field(default_factory=list)
    # Checks that newly failed / recovered since the baseline scan (empty when the two scans are not comparable).
    newly_failing: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    push_events_7d: int = 0
    # How many of those came from bot accounts (Dependabot, Renovate, GitHub Actions): the rest is people.
    push_events_7d_bots: int = 0
    # Open Dependabot alerts past their SLA: how many in all, and the oldest few as display lines.
    sla_breach_total: int = 0
    sla_breaches: list[str] = field(default_factory=list)

    comparison_label: str | None = "the previous scan"
    fixed_count: int = 0
    fixed_critical: int = 0
    mttr_days: float = 0.0
    fixes_through: datetime | None = None

    # The score the org wants to stay at or above (None = none set).
    target_score: int | None = None
    # Waivers lapsing within the first expiry-warning window: how many, and the soonest few as display lines.
    waivers_expiring_total: int = 0
    waivers_expiring: list[str] = field(default_factory=list)
    # Only a count: a recipient need not be an admin, and members may not see other people's requests.
    waiver_requests_pending: int = 0

    @property
    def score_delta(self) -> int | None:
        if self.latest_score is None or self.previous_score is None or not self.scores_comparable:
            return None
        return self.latest_score - self.previous_score

    @property
    def is_empty(self) -> bool:
        """No scan has ever run for this org -- nothing worth emailing."""
        return self.latest_score is None


def _fixes_through(payload: str | None, fallback: datetime) -> datetime:
    """Older audit rows have no generation cutoff. Keep their original delivery boundary."""
    if payload:
        try:
            cutoff = datetime.fromisoformat(json.loads(payload)["fixes_through"])
            if cutoff.tzinfo is not None:
                return cutoff
        except (KeyError, TypeError, ValueError):
            pass
    return fallback


def build_digest(
    db: Session, *, tenant_id: int, org_login: str, period_label: str,
    last_sent: datetime | None = None, interval_days: int | None = None,
) -> DigestContent:
    """Assemble the digest for one org tenant. The caller must have set this tenant's
    RLS session context already (scan_results / repo_event_daily_counts are tenant-scoped)."""
    history = (
        db.query(ScanResult)
        .filter(scan_results_repo.org_scope_filter(org_login, tenant_id))
        .order_by(ScanResult.created_at.desc(), ScanResult.id.desc())
    )
    scans = history.limit(2).all()
    latest = scans[0] if scans else None
    previous = scans[1] if len(scans) > 1 else None

    comparison_label = "the previous scan"
    if last_sent is not None and latest is not None:
        comparison_label = None
        previous = None
        if latest.score is not None and _comparable(latest, latest):
            scored = history.filter(ScanResult.score.isnot(None))
            prior = scored.filter(ScanResult.created_at <= last_sent)
            within = scored.filter(ScanResult.created_at > last_sent, ScanResult.id != latest.id)
            if interval_days is not None:
                prior = prior.filter(ScanResult.created_at >= last_sent - timedelta(days=interval_days))

            def baseline(query):
                return next((row for row in query.yield_per(50) if _comparable(row, latest)), None)

            previous = baseline(prior)
            if previous is not None:
                comparison_label = "the previous digest"
            elif interval_days is not None:
                cutoff = datetime.now(timezone.utc) - timedelta(days=interval_days)
                if cutoff > last_sent:
                    previous = baseline(within.filter(ScanResult.created_at <= cutoff))
                    if previous is not None:
                        comparison_label = f"{interval_days} days ago"

            # A changed set of checks can make every earlier scan incomparable.
            # Preserve movement within this period without comparing the latest scan to itself.
            if previous is None:
                previous = baseline(within.order_by(None).order_by(ScanResult.created_at, ScanResult.id))
                if previous is not None:
                    comparison_label = f"{previous.created_at.astimezone(timezone.utc):%Y-%m-%d}"
    elif (
        latest is not None and latest.score is not None and previous is not None
        and (previous.score is None or not _comparable(previous, latest))
        and _comparable(latest, latest)
    ):
        # Without a prior digest, skip unusable scans for both the delta and check changes.
        # Start strictly before the previous scan, including when timestamps tie.
        older = history.filter(
            tuple_(ScanResult.created_at, ScanResult.id) < (previous.created_at, previous.id)
        ).limit(_BASELINE_LOOKBACK - 1)
        for candidate in older:
            if candidate.score is not None and _comparable(candidate, latest):
                previous = candidate
                comparison_label = "the last comparable scan"
                break

    failing: list[str] = []
    if latest is not None and latest.checks_json:
        try:
            checks = json.loads(latest.checks_json)
        except ValueError:
            checks = []
        if isinstance(checks, list):
            # "error" counts toward failed_checks / the score in analytics_service, so it
            # must show up as a risk item here too -- otherwise the digest can say
            # "score down 14" with "open risk items: none".
            # Only checks the scan actually scored; scans stored before the "scored" stamp predate
            # hygiene checks, so for them "scored" means "not informational".
            failing = [
                str(c.get("title") or c.get("id") or "unknown check")
                for c in checks
                if isinstance(c, dict)
                and c.get("status") in ("fail", "error")
                and c.get("scored", not c.get("informational"))
            ][:_MAX_RISK_ITEMS]

    comparable = comparison_label is not None and _comparable(previous, latest)
    newly_failing, recovered = _check_changes(previous, latest) if comparable else ([], [])

    # Inclusive lower bound: the window is _ACTIVITY_WINDOW_DAYS days counting today --
    # subtracting the full 7 would span 8 daily buckets and overreport.
    since = (datetime.now(timezone.utc) - timedelta(days=_ACTIVITY_WINDOW_DAYS - 1)).date()
    push_count, bot_push_count = db.execute(
        text(
            "SELECT COALESCE(SUM(count), 0), COALESCE(SUM(bot_count), 0) FROM repo_event_daily_counts "
            "WHERE tenant_id = :t AND event_type = 'push' AND day >= :since"
        ),
        {"t": tenant_id, "since": since},
    ).one()

    now = datetime.now(timezone.utc)
    # Once a recipient has received this period's digest, retries must not advance
    # its cutoff. Otherwise fixes during delivery disappear for earlier recipients.
    first = db.execute(
        text(
            "SELECT payload, created_at FROM audit_logs WHERE tenant_id = :t AND action = 'digest.recipient_sent' "
            "AND (CAST(:sent AS timestamptz) IS NULL OR created_at > :sent) ORDER BY created_at, id LIMIT 1"
        ),
        {"t": tenant_id, "sent": last_sent},
    ).first()
    fixes_through = _fixes_through(first.payload, first.created_at) if first is not None else now
    fixed_count = fixed_critical = 0
    mttr_days = 0.0
    if last_sent is not None:
        previous_payload = db.execute(
            text(
                "SELECT payload FROM audit_logs WHERE tenant_id = :t AND action = 'digest.sent' "
                "AND created_at = :sent ORDER BY id DESC LIMIT 1"
            ),
            {"t": tenant_id, "sent": last_sent},
        ).scalar()
        fixes_since = _fixes_through(previous_payload, last_sent)
        # As in the burn-down, updated_at stands in for the fix time. Average individual
        # lifetimes in SQL so a large backlog does not have to be loaded into the digest.
        lifetime = func.extract("epoch", SecurityAlert.updated_at - SecurityAlert.created_at)
        fixed_count, fixed_critical, mean_seconds = db.query(
            func.count(),
            func.count().filter(SecurityAlert.severity == "critical"),
            func.avg(func.greatest(lifetime, 0)),
        ).filter(
            SecurityAlert.tenant_id == tenant_id,
            SecurityAlert.kind.in_(dependabot_burndown.KINDS),
            SecurityAlert.state == "fixed",
            SecurityAlert.details["closed_by_sync"].as_boolean().isnot(True),
            SecurityAlert.updated_at > fixes_since,
            SecurityAlert.updated_at <= fixes_through,
        ).one()
        mttr_days = float(mean_seconds or 0) / 86400

    breach_filter = (
        SecurityAlert.tenant_id == tenant_id,
        SecurityAlert.state == "open",
        breached_condition(now),
    )
    breach_total = db.query(SecurityAlert).filter(*breach_filter).count()
    breach_rows = (
        db.query(SecurityAlert).filter(*breach_filter)
        .order_by(SecurityAlert.created_at, SecurityAlert.id).limit(_MAX_RISK_ITEMS).all()
    )

    window = max(waivers.WARNING_DAYS)
    expiring = waiver_repo.candidates_for_expiry_warning(db, tenant_id, now, window)
    titles = {c["id"]: c["title"] for c in waivers.waivable_checks()} if expiring else {}

    return DigestContent(
        target_score=db.query(Org.target_score).filter(Org.tenant_id == tenant_id).scalar(),
        waivers_expiring_total=len(expiring),
        waivers_expiring=[
            f"{titles.get(w.check_id, w.check_id)} ({', '.join(w.repos) if w.repos else 'whole organization'}), "
            f"owner {w.owner}, expires {w.expires_at.astimezone(timezone.utc):%Y-%m-%d}"
            for w in expiring[:_MAX_RISK_ITEMS]
        ],
        waiver_requests_pending=waiver_request_repo.count_pending(db, tenant_id),
        org_login=org_login,
        period_label=period_label,
        latest_score=latest.score if latest else None,
        previous_score=previous.score if previous else None,
        scores_comparable=comparable,
        comparison_label=comparison_label,
        scanned_at=latest.created_at if latest else None,
        failing_checks=failing,
        newly_failing=newly_failing,
        recovered=recovered,
        push_events_7d=int(push_count or 0),
        push_events_7d_bots=int(bot_push_count or 0),
        fixes_through=fixes_through,
        fixed_count=fixed_count,
        fixed_critical=fixed_critical,
        mttr_days=mttr_days,
        sla_breach_total=breach_total,
        sla_breaches=[
            f"{r.repo} #{r.number} ({r.severity}, "
            f"{'' if r.kind == 'dependabot' else dependabot_burndown.KIND_LABELS[r.kind].lower() + ', '}"
            f"open {(now - r.created_at).days} days)"
            for r in breach_rows
        ],
    )


def _checks(scan: ScanResult) -> list[dict]:
    return [c for c in scan_results_repo._parse_checks(scan.checks_json) if isinstance(c, dict)]


def _comparable(previous: ScanResult | None, latest: ScanResult | None) -> bool:
    """Whether the movement between two scans is real (no errored check, same set of scored checks), the rule the
    score-drop alert uses. Without a previous or latest scan there is nothing to compare, which is not a mismatch."""
    if previous is None or latest is None:
        return True
    return comparable_scans({"checks": _checks(previous)}, {"checks": _checks(latest)})


def _check_changes(previous: ScanResult | None, latest: ScanResult | None) -> tuple[list[str], list[str]]:
    """Titles of the checks that newly failed and that recovered between two comparable scans."""
    if previous is None or latest is None:
        return [], []
    old, new = _checks(previous), _checks(latest)
    old_by_id = {c.get("id"): c for c in old}
    out: dict[str, list[str]] = {"newly_failing": [], "newly_passing": []}
    for check in new:
        kind = classify_check_change(old_by_id.get(check.get("id")), check)
        if kind in out:
            out[kind].append(str(check.get("title") or check.get("id") or "unknown check"))
    return out["newly_failing"][:_MAX_RISK_ITEMS], out["newly_passing"][:_MAX_RISK_ITEMS]


def render_subject(content: DigestContent) -> str:
    score = "n/a" if content.latest_score is None else str(content.latest_score)
    return f"[Clevis] {content.org_login} {content.period_label} digest — security score {score}"


def render_text(content: DigestContent) -> str:
    lines = [
        f"Clevis {content.period_label} digest for {content.org_login}",
        "",
    ]
    if content.latest_score is not None:
        delta = content.score_delta
        if content.comparison_label is None:
            trend = " (no comparable scan for the previous digest)"
        elif not content.scores_comparable:
            trend = " (not comparable with the previous scan: it had an errored check or scored different checks)"
        elif delta is None:
            trend = " (first recorded scan)"
        elif delta > 0:
            trend = f" (up {delta} since {content.comparison_label})"
        elif delta < 0:
            trend = f" (down {abs(delta)} since {content.comparison_label})"
        else:
            trend = f" (no change since {content.comparison_label})"
        lines.append(f"Security score: {content.latest_score}/100{trend}")
        if content.scanned_at is not None:
            lines.append(f"Last scanned: {content.scanned_at.astimezone(timezone.utc):%Y-%m-%d %H:%M UTC}")
    if content.target_score is not None:
        gap = 0 if content.latest_score is None else content.target_score - content.latest_score
        status = "" if content.latest_score is None else f" ({gap} point{'s' if gap != 1 else ''} to go)" if gap > 0 else " (met)"
        lines.append(f"Target: {content.target_score}{status}")

    lines.append("")
    if content.failing_checks:
        lines.append(f"Open risk items ({len(content.failing_checks)}):")
        lines.extend(f"  - {title}" for title in content.failing_checks)
    else:
        lines.append("Open risk items: none in the latest scan.")

    if content.newly_failing or content.recovered:
        lines += ["", f"Changed since {content.comparison_label}:"]
        lines.extend(f"  - newly failing: {title}" for title in content.newly_failing)
        lines.extend(f"  - recovered: {title}" for title in content.recovered)

    if content.fixed_count:
        noun = "alert" if content.fixed_count == 1 else "alerts"
        lines += [
            "",
            f"Fixed since the last digest: {content.fixed_count} {noun} ({content.fixed_critical} critical), "
            f"mean time to remediate {content.mttr_days:.1f} days.",
        ]

    if content.sla_breach_total:
        lines += ["", f"Security alerts past their SLA ({content.sla_breach_total}):"]
        lines.extend(f"  - {item}" for item in content.sla_breaches)
        if content.sla_breach_total > len(content.sla_breaches):
            lines.append(f"  … and {content.sla_breach_total - len(content.sla_breaches)} more")
        sla_link = notifications_url(content.org_login, kind="sla_breach")
        if sla_link:
            lines.append(f"Review them: {sla_link}")

    if content.waivers_expiring_total or content.waiver_requests_pending:
        lines += ["", "Waivers:"]
        if content.waivers_expiring_total:
            lines.append(f"  Expiring within {max(waivers.WARNING_DAYS)} days ({content.waivers_expiring_total}):")
            lines.extend(f"  - {item}" for item in content.waivers_expiring)
            if content.waivers_expiring_total > len(content.waivers_expiring):
                lines.append(f"  … and {content.waivers_expiring_total - len(content.waivers_expiring)} more")
        if content.waiver_requests_pending:
            lines.append(f"  Requests waiting for an admin: {content.waiver_requests_pending}")

    lines += [
        "",
        f"Team activity: {content.push_events_7d} push events in the last {_ACTIVITY_WINDOW_DAYS} days"
        + (
            f" ({content.push_events_7d - content.push_events_7d_bots} by people, {content.push_events_7d_bots} by bots)."
            if content.push_events_7d_bots
            else "."
        ),
        "",
        "— Clevis. Org admins can adjust or disable this digest under Settings → Organization settings.",
    ]
    return "\n".join(lines)
