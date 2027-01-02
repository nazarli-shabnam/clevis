"""In-app notification center for one org: what changed that a person opening Clevis should see.

Nothing is stored per notification. The feed is derived on demand, tenant-scoped, from data Clevis
already keeps: new critical Dependabot and code-scanning alerts (``security_alerts``; secret-scanning ones for
org admins), score drops between comparable
scans (``scan_results``), and, for org admins only, failed background jobs (``jobs``) and GitHub App
permission drift (``github_installations``). The one piece of stored state is each user's "read up
to" time (``notification_reads``) and the individual items they dismissed (``notification_dismissals``), so
read status follows them across devices.
"""

import json
import re
from urllib.parse import quote
from collections.abc import Sequence
from typing import Literal, get_args
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import DateTime, and_, case, func, or_, true, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Bundle, Session

from src.core._sanitize import sanitize_error
from src.core.auth import UserOut, require_auth
from src.core.db import (
    ApiToken, AuditLog, AutomationRepoSetting, NotificationDestination, CheckWaiver, Job, SavedToken, ScanResult,
    SecurityAlert, WaiverRequest, get_db,
)
from src.core.rbac import OrgContext, require_org_role
from src.repositories import (
    repo_move_repo,
    api_token_repo,
    installation_repo,
    notification_dismissal_repo,
    notification_preference_repo,
    notification_read_repo,
    notification_snooze_repo,
    scan_results_repo,
    waiver_repo,
    waiver_request_repo,
)
from src.schemas.notification_feed import (
    NotificationFeed,
    NotificationItem,
    NotificationKind,
    NotificationPreferences,
    SnoozeIn,
    SnoozeOut,
)
from src.services import app_permissions, automation_failures, automation_sweep, dependabot_burndown
from src.services import waivers as waiver_service
from src.services.analytics_service import org_scores_hygiene
from src.services.scan_service import alert_scores

router = APIRouter()

# Older changes are history, not notifications. The bell uses these defaults; the full notifications
# page asks for a longer window and more items (up to the caps) through ``days`` and ``limit``.
WINDOW_DAYS = 14
MAX_WINDOW_DAYS = 90
MAX_ITEMS = 50
MAX_LIMIT = 200
_PER_SOURCE = 40
# The stable ids the feed hands out: a kind plus the source row's integer id.
_MAX_SCANS_IN_WINDOW = 1000
# How many scans back the alert looks (scan_results_repo.recent_with_checks).
_BASELINE_LOOKBACK = 10
_ITEM_ID = re.compile(r"^(critical_alert|score_drop|job_failed|permission_drift|waiver_expired|waiver_expiring|waiver_request|below_target|sla_breach|api_token_expiring|saved_token_health|automation_failed|destination_paused|repo_made_public|app_access):[0-9]{1,18}$")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# The feed is ordered by (at, kind, row id) descending. The cursor is the last item already loaded, so rows
# that share its timestamp are neither skipped nor repeated on the next page.
Cursor = tuple[datetime, str, int]


def _item_key(item: dict) -> Cursor:
    """The (time, kind, row id) sort key of a feed item, the same order the cursor uses."""
    kind, _, row_id = item["id"].partition(":")
    return (_aware(item["at"]), kind, int(row_id))


def _after_cursor(at_col, id_col, kind: str, cursor: Cursor | None) -> list:
    """SQL conditions keeping the rows of ``kind`` that sort after ``cursor`` in the feed order."""
    if cursor is None:
        return []
    at, cursor_kind, cursor_id = cursor
    if kind == cursor_kind:
        return [or_(at_col < at, and_(at_col == at, id_col < cursor_id))]
    # At the same instant, kinds sort descending: a smaller kind comes after the cursor's kind.
    return [at_col <= at] if kind < cursor_kind else [at_col < at]


def _repo_not_snoozed(skip_repos: Sequence[str]) -> list:
    # Case-insensitive, as GitHub names are: a snooze moved by a rename may not carry GitHub's casing.
    return [func.lower(SecurityAlert.repo).notin_([r.lower() for r in skip_repos])] if skip_repos else []


def _critical_alert_filters(
    tenant_id: int, since: datetime, skip_repos: Sequence[str] = (), secrets: bool = False
) -> list:
    """``secrets`` adds secret-scanning alerts, which carry no severity and are an org-admin read."""
    critical = and_(SecurityAlert.kind.in_(dependabot_burndown.KINDS), SecurityAlert.severity == "critical")
    return [
        *_repo_not_snoozed(skip_repos),
        SecurityAlert.tenant_id == tenant_id,
        or_(critical, SecurityAlert.kind == "secret_scanning") if secrets else critical,
        SecurityAlert.state == "open",
        SecurityAlert.ingested_at >= since,
    ]


def _failed_job_filters(tenant_id: int, since: datetime) -> list:
    return [Job.tenant_id == tenant_id, Job.status == "failed", Job.updated_at >= since]


def _alert_detail(row) -> str:
    """One line on what the alert is. The worker stores GitHub's advisory under ``security_advisory`` for
    Dependabot and the rule under ``rule`` for code scanning (event_consumer._normalize_security_alert)."""
    details = row.details or {}
    if row.kind == "secret_scanning":
        return str(details.get("secret_type_display_name") or details.get("secret_type") or "")
    if row.kind == "code_scanning":
        return str((details.get("rule") or {}).get("description") or "")
    return str((details.get("security_advisory") or {}).get("summary") or "")


def _burndown_href(repo: str, kind: str) -> str:
    """Link to the burn-down view for an alert's kind; the page defaults to Dependabot without ``kind``."""
    href = f"/security/burndown?repo={quote(repo, safe='')}"
    return href + ("&kind=code_scanning" if kind == "code_scanning" else "")


def _critical_alert_items(
    db: Session,
    tenant_id: int,
    since: datetime,
    per_source: int,
    cursor: Cursor | None = None,
    skip_repos: Sequence[str] = (),
    secrets: bool = False,
) -> list[dict]:
    """New critical Dependabot and code-scanning (and, with ``secrets``, secret-scanning) alerts, newest first."""
    q = db.query(SecurityAlert).filter(
        *_critical_alert_filters(tenant_id, since, skip_repos, secrets),
        *_after_cursor(SecurityAlert.ingested_at, SecurityAlert.id, "critical_alert", cursor),
    )
    rows = q.order_by(SecurityAlert.ingested_at.desc(), SecurityAlert.id.desc()).limit(per_source).all()
    return [
        {
            "id": f"critical_alert:{r.id}",
            "kind": "critical_alert",
            "at": r.ingested_at,
            **(
                {
                    "title": f"New secret-scanning alert in {r.repo}",
                    "href": f"/security?secrets={quote(r.repo, safe='')}",
                }
                if r.kind == "secret_scanning"
                else {
                    "title": f"New critical {dependabot_burndown.KIND_LABELS[r.kind]} alert in {r.repo}",
                    "href": _burndown_href(r.repo, r.kind),
                }
            ),
            "detail": _alert_detail(r),
        }
        for r in rows
    ]


def _score_drop_items(
    db: Session, org_login: str, tenant_id: int, since: datetime, per_source: int, cursor: Cursor | None = None
) -> list[dict]:
    # Only the cheap columns are read for every scan; ``checks_json`` is loaded below for scans that
    # actually dropped, since that is the only place it is needed.
    """Score drops between comparable scans in the window, newest first, after the cursor."""
    q = db.query(
        ScanResult.id, ScanResult.score, ScanResult.created_at, ScanResult.failed_checks, ScanResult.total_checks,
        ScanResult.checks_json.contains('"error"').label("errored"),
    ).filter(func.lower(ScanResult.owner) == org_login.lower(), ScanResult.tenant_id == tenant_id)
    if cursor is not None:
        # Ties on the cursor's instant are settled on the drops below; a drop is dated by its newer scan,
        # so each remaining pair is still compared with the scan before it.
        q = q.filter(ScanResult.created_at <= cursor[0])
    ordered = q.order_by(ScanResult.created_at.desc(), ScanResult.id.desc())
    # Every scan in the window, so a drop is not hidden behind many non-dropping scans. _BASELINE_LOOKBACK extra
    # rows past the cap are the predecessors of the last candidates; when the window is exhausted instead, the
    # newest scans before it are (enough to find the baseline of the oldest scan in the window).
    # ponytail: capped so an org scanning every minute can't load a quarter of scans; drops older than the cap need the cursor.
    rows = ordered.filter(ScanResult.created_at >= since).limit(_MAX_SCANS_IN_WINDOW + _BASELINE_LOOKBACK).all()
    if len(rows) < _MAX_SCANS_IN_WINDOW + _BASELINE_LOOKBACK:
        rows += ordered.filter(ScanResult.created_at < since).limit(_BASELINE_LOOKBACK).all()
    # rows are newest first. Like the alert (scan_service.persist_scan_and_alert), a scan is compared with the
    # scan before it, errored checks filled from the last _BASELINE_LOOKBACK (scan_service.alert_scores).
    # A drop needs a higher score somewhere in that lookback, or an errored check in this scan or the one before
    # (which makes the stored scores incomparable), so checks_json is only read for those scans.
    suspects = [
        (i, newer)
        for i, newer in enumerate(rows)
        if i < _MAX_SCANS_IN_WINDOW  # rows past the cap are only there as baselines
        and _aware(newer.created_at) >= since
        and newer.score is not None
        and (cursor is None or (_aware(newer.created_at), "score_drop", newer.id) < cursor)
        and (
            any(o.score is not None and o.score > newer.score for o in rows[i + 1 : i + 1 + _BASELINE_LOOKBACK])
            or newer.errored
            or any(o.errored for o in rows[i + 1 : i + 2])
        )
    ]
    if not suspects:
        return []
    ids = {r.id for i, newer in suspects for r in (newer, *rows[i + 1 : i + 1 + _BASELINE_LOOKBACK])}
    checks = dict(db.query(ScanResult.id, ScanResult.checks_json).filter(ScanResult.id.in_(ids)).all())

    parsed: dict[int, dict] = {}  # lookbacks overlap: each row is parsed once

    def stored(r) -> dict:
        if r.id not in parsed:
            parsed[r.id] = {"score": r.score, "checks": scan_results_repo._parse_checks(checks[r.id]),
                            "checks_parseable": scan_results_repo._parse_checks_strict(checks[r.id]) is not None}
        return parsed[r.id]

    items: list[dict] = []
    for i, newer in suspects:
        older = rows[i + 1 : i + 1 + _BASELINE_LOOKBACK]
        newer_stored = stored(newer)
        if not all(isinstance(c, dict) for c in newer_stored["checks"]):  # same shape rule as the older scans'
            continue
        # Same rule as the score-drop alert.
        scores = alert_scores([stored(r) for r in older], newer_stored)
        if not scores or None in scores or scores[1] >= scores[0]:
            continue
        # Compare with the newest earlier scan that actually evaluated what fails now: against one where it
        # errored, the Security page would show nothing newly failing.
        failing = {c.get("id") for c in newer_stored["checks"] if c.get("status") == "fail"}
        baseline = next(
            (
                o for o in older
                if stored(o)["checks_parseable"]
                and not any(c.get("id") in failing and c.get("status") == "error" for c in stored(o)["checks"] if isinstance(c, dict))
            ),
            older[0],
        )
        items.append(
            {
                "id": f"score_drop:{newer.id}",
                "kind": "score_drop",
                "at": newer.created_at,
                "title": f"Security score dropped from {scores[0]} to {scores[1]}",
                "detail": f"{newer.failed_checks} of {newer.total_checks} checks failing",
                # The Security page opens a stored scan from ?scan, compared with ?compare; ?owner names the org.
                "href": f"/security?scan={newer.id}&owner={quote(org_login, safe='')}&compare={baseline.id}",
            }
        )
        if len(items) == per_source:
            break
    return items


def _failed_job_items(
    db: Session, org_login: str, tenant_id: int, since: datetime, per_source: int, cursor: Cursor | None = None
) -> list[dict]:
    """Failed background jobs after the cursor, newest first."""
    q = db.query(Job).filter(
        *_failed_job_filters(tenant_id, since),
        *_after_cursor(Job.updated_at, Job.id, "job_failed", cursor),
    )
    rows = q.order_by(Job.updated_at.desc(), Job.id.desc()).limit(per_source).all()
    return [
        {
            "id": f"job_failed:{r.id}",
            "kind": "job_failed",
            "at": r.updated_at,
            "title": f"Background job failed: {r.job_type}",
            # The stored result is an error string; keep the line short, the activity log has the rest.
            "detail": sanitize_error(r.result or "")[:140],
            "href": f"/settings/org/{quote(org_login, safe='')}/activity?job={r.id}",
        }
        for r in rows
    ]


def _row_event_at():
    """The row's GitHub event time when its payload saved one (``event_at``), else its insert time. Repository-move
    edges are dated by when GitHub made the move, so comparing them with insert times skews by delivery delay."""
    payload = func.nullif(AuditLog.payload, "")
    return func.coalesce(
        func.cast(func.cast(payload, JSONB).op("->>")("event_at"), DateTime(timezone=True)),
        AuditLog.created_at,
    )


def _public_repo_items(db: Session, org_login: str, filters: list, per_source: int, cursor: Cursor | None) -> list[dict]:
    rows = (
        db.query(AuditLog)
        .filter(*filters, *_after_cursor(AuditLog.created_at, AuditLog.id, "repo_made_public", cursor))
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(per_source)
        .all()
    )
    return [
        {
            "id": f"repo_made_public:{row.id}",
            "kind": "repo_made_public",
            "at": row.created_at,
            "title": f"{row.target} was made public",
            "detail": f"Changed by {row.actor} on GitHub",
            "href": f"/settings/org/{quote(org_login, safe='')}/activity",
        }
        for row in rows
    ]


def _permission_drift_items(db: Session, ctx: OrgContext, org_login: str, since: datetime) -> list[dict]:
    install = installation_repo.get_for_org(db, org_id=ctx.org.id, account_login=org_login)
    changed_at = install.permissions_changed_at if install is not None else None
    if install is None or changed_at is None or _aware(changed_at) < since:
        return []
    blocked = app_permissions.blocked_features(install.granted_permissions)
    if not blocked:
        return []
    labels = ", ".join(b.label for b in blocked)
    return [
        {
            "id": f"permission_drift:{install.id}",
            "kind": "permission_drift",
            "at": changed_at,
            "title": f"{len(blocked)} automation{'s' if len(blocked) != 1 else ''} need extra GitHub access",
            "detail": labels,
            "href": "/settings",
        }
    ]


_APP_ACCESS_ACTIONS = ("installation.suspended", "installation.unsuspended", "installation.deleted")


def _app_access_items(db: Session, ctx: OrgContext, org_login: str, since: datetime) -> list[dict]:
    """The App is suspended (stands until unsuspended), or was uninstalled within the window and nothing has been
    connected since. Keyed by the audit row of that change."""
    row = (
        db.query(AuditLog)
        .filter(AuditLog.tenant_id == ctx.org.tenant_id, AuditLog.action.in_(_APP_ACCESS_ACTIONS))
        .order_by(AuditLog.id.desc())
        .first()
    )
    if row is None or row.action == "installation.unsuspended":
        return []
    installs = installation_repo.list_for_org(db, org_id=ctx.org.id)
    if row.action == "installation.suspended":
        if not any(i.suspended_at for i in installs):
            return []
        title = "The GitHub App is suspended"
    else:
        if installs or _aware(row.created_at) < since:
            return []
        # Reconnected, or deliberately disconnected, since that uninstall: nothing left to tell.
        # The disconnect route and the uninstall webhook write their rows in either order, so a deliberate
        # disconnect is matched by installation id, not by which row came later.
        later = db.query(AuditLog.id).filter(
            AuditLog.tenant_id == ctx.org.tenant_id,
            or_(
                and_(AuditLog.action == "installation.connected", AuditLog.id > row.id),
                and_(
                    AuditLog.action == "installation.disconnected",
                    or_(AuditLog.id > row.id, AuditLog.payload.like(f'%"installation_id": {int(row.target)},%')),
                ),
            ),
        )
        if later.first() is not None:
            return []
        title = "The GitHub App was uninstalled"
    return [
        {
            "id": f"app_access:{row.id}",
            "kind": "app_access",
            "at": _aware(row.created_at),
            "title": title,
            "detail": "Scans, automations and backfills that need it have stopped.",
            "href": "/settings",
        }
    ]


def _waiver_expired_items(db: Session, org_login: str, tenant_id: int, since: datetime) -> list[dict]:
    """Waivers that lapsed inside the window: the check counts toward the score again from the next scan."""
    now = datetime.now(timezone.utc)
    return [
        {
            "id": f"waiver_expired:{w.id}",
            "kind": "waiver_expired",
            "at": w.expires_at,
            "title": f"Waiver expired: {w.check_id}",
            "detail": f"Owner {w.owner}: {w.reason}"[:140],
            # The Waivers card lives on the Members page; ?waiver highlights this one.
            "href": f"/settings/org/{quote(org_login, safe='')}/members?waiver={w.id}",
        }
        for w in waiver_repo.list_for_tenant(db, tenant_id)
        if w.revoked_at is None and since <= _aware(w.expires_at) <= now
    ]


def _waiver_expiring_items(db: Session, org_login: str, tenant_id: int, org) -> list[dict]:
    """Waivers inside their last warning window (the widest of ``WARNING_DAYS``). Dated by the moment each entered
    its narrowest warning window so far (never before the waiver itself existed, so a new one is not born already
    read): marking the feed read or dismissing the item clears it, and reaching the next window (7 days, then 1)
    dates it later, so it is unread again. A standing warning until the waiver is renewed or lapses (then
    ``waiver_expired`` takes over), so it is not cut by the feed's ``days``."""
    now = datetime.now(timezone.utc)
    items: list[dict] = []
    candidates = waiver_repo.candidates_for_expiry_warning(db, tenant_id, now, max(waiver_service.WARNING_DAYS))
    # Use the latest scan findings with the coverage expected at each expiry, including replacements.
    scan = scan_results_repo.latest_for_org(db, org_login, tenant_id) if candidates else None
    active = waiver_repo.active_for_tenant(db, tenant_id, now) if scan else []
    hygiene = org_scores_hygiene(org) if scan else False
    for w in candidates:
        drop = waiver_service.expiry_score_drop(scan, w, active, score_hygiene=hygiene) if scan else None
        cost = f", score {-drop:+d}" if drop else ""
        if drop and waiver_service.shared_expiry(w, active):
            cost = f", shared score impact -{drop}"
        expires_at = _aware(w.expires_at)
        days_left = max(1, -(-int((expires_at - now).total_seconds()) // 86400))
        window = timedelta(days=min(d for d in waiver_service.WARNING_DAYS if expires_at - now <= timedelta(days=d)))
        items.append(
            {
                "id": f"waiver_expiring:{w.id}",
                "kind": "waiver_expiring",
                "at": max(expires_at - window, _aware(w.created_at)),
                "title": f"Waiver for {w.check_id} expires in {days_left} day{'s' if days_left != 1 else ''}{cost}",
                "detail": f"Owner {w.owner}: {w.reason}"[:140],
                "href": f"/settings/org/{quote(org_login, safe='')}/members?waiver={w.id}",
            }
        )
    return items


def _waiver_request_items(db: Session, org_login: str, tenant_id: int) -> list[dict]:
    """Waiver requests still waiting for an admin. A standing item (not cut by the feed's ``days``), dated by when it
    was made; it disappears once approved or denied."""
    return [
        {
            "id": f"waiver_request:{r.id}",
            "kind": "waiver_request",
            "at": _aware(r.created_at),
            "title": f"{r.requested_by} asked to waive {r.check_id}",
            "detail": r.reason[:140],
            "href": f"/settings/org/{quote(org_login, safe='')}/settings?waiver_request={r.id}",
        }
        for r in waiver_request_repo.list_for_tenant(db, tenant_id, status="pending")
    ]


def _below_target_run(db: Session, org_login: str, tenant_id: int, target: int):
    """``(latest, start, at)`` of the current stretch of scored scans under ``target``, or None when the newest
    scored scan has reached it (or there is none). ``start`` is the oldest scan of that stretch: it keys the item,
    so daily scans that stay under the target are one standing item, not a new unread one each day. ``at`` dates
    it: ``start``'s time, or when the target was last set or raised if that came later."""
    # The most recent set/raise dates the warning. At most 99 consecutive
    # reductions can follow it (targets range from 1 to 100).
    changes = (
        db.query(AuditLog.created_at, AuditLog.payload)
        .filter(AuditLog.tenant_id == tenant_id, AuditLog.action == "target_score.updated")
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(100)
        .all()
    )
    raised_at = None
    reductions = []  # (changed_at, target before it), newest first
    for changed_at, payload in changes:
        change = json.loads(payload)
        if change.get("target") is None:
            break  # A clear ends the prior target history.
        previous = change.get("previous")
        if previous is None or change["target"] > previous:
            raised_at = _aware(changed_at)
            break
        reductions.append((_aware(changed_at), previous))

    filters = (
        func.lower(ScanResult.owner) == org_login.lower(),
        ScanResult.tenant_id == tenant_id,
        ScanResult.score.isnot(None),
    )
    scans = db.query(ScanResult.id, ScanResult.score, ScanResult.created_at).filter(*filters)
    newest = scans.order_by(ScanResult.created_at.desc(), ScanResult.id.desc())
    # One statement gives both ends the same snapshot, even if a backdated scan arrives.
    # The lateral lookup only needs the oldest scored scan after the last recovery
    # (or the first ever if there was none), and only when the latest score is low.
    latest = newest.limit(1).subquery()
    # A scan recovers the stretch if it met the target in force until the next scan replaced it: a reduction
    # made since then does not turn an older scan into a recovery.
    ranked = scans.add_columns(
        func.lead(ScanResult.created_at).over(order_by=(ScanResult.created_at, ScanResult.id)).label("next_at")
    ).subquery()
    in_force = (
        case(*[(ranked.c.next_at <= at, previous) for at, previous in reversed(reductions)], else_=target)
        if reductions
        else target
    )
    last_met = (
        db.query(ranked.c.id, ranked.c.created_at)
        .filter(ranked.c.score >= in_force)
        .order_by(ranked.c.created_at.desc(), ranked.c.id.desc())
        .limit(1)
        .subquery()
    )
    start = (
        scans.outerjoin(last_met, true())
        .filter(
            latest.c.score < target,
            or_(
                last_met.c.id.is_(None),
                tuple_(ScanResult.created_at, ScanResult.id) > tuple_(last_met.c.created_at, last_met.c.id),
            ),
        )
        .order_by(ScanResult.created_at, ScanResult.id)
        .limit(1)
        .correlate(latest)
        .subquery()
        .lateral()
    )
    run = (
        db.query(Bundle("latest", *latest.c), Bundle("start", *start.c))
        .select_from(latest)
        .join(start, true())
        .first()
    )
    if run is None:
        return None
    at = _aware(run.start.created_at)
    return run.latest, run.start, max(at, raised_at) if raised_at else at


def _below_target_items(db: Session, org_login: str, org, tenant_id: int) -> list[dict]:
    """Key the item by the start of the current below-target stretch so dismissals survive later low scans.
    A newly configured target can make an old scan actionable after the member marked the feed read."""
    target = org.target_score
    if target is None:
        return []
    run = _below_target_run(db, org_login, tenant_id, target)
    if run is None:
        return []
    latest, start, at = run
    gap = target - latest.score
    return [
        {
            "id": f"below_target:{start.id}",
            "kind": "below_target",
            "at": at,
            "title": f"Security score {latest.score} is below the target of {target}",
            "detail": f"{gap} point{'s' if gap != 1 else ''} to go.",
            "href": "/security",
        }
    ]


def _api_token_expiring_items(db: Session, org_login: str, tenant_id: int) -> list[dict]:
    """Active API tokens that expire within the warning window. Dated by the moment each entered the
    window (expiry minus WINDOW_DAYS), so marking the feed read clears it and it does not reappear;
    it is a standing warning, so it is not cut by the feed's ``days``. Gone once revoked or expired."""
    now = datetime.now(timezone.utc)
    items: list[dict] = []
    for t in api_token_repo.list_for_tenant(db, tenant_id):
        if t.revoked_at is not None or t.expires_at is None:
            continue
        expires_at = _aware(t.expires_at)
        if not now < expires_at <= now + timedelta(days=WINDOW_DAYS):
            continue
        days_left = max(1, -(-int((expires_at - now).total_seconds()) // 86400))
        items.append(
            {
                "id": f"api_token_expiring:{t.id}",
                "kind": "api_token_expiring",
                # Not before the token existed: a token whose whole lifetime is shorter than the window would
                # otherwise be dated before the admin's read marker and arrive already "read".
                "at": max(expires_at - timedelta(days=WINDOW_DAYS), _aware(t.created_at)),
                "title": f"API token \"{t.name}\" expires in {days_left} day{'s' if days_left != 1 else ''}",
                "detail": "Rotate it before CI jobs using it start failing.",
                # The API tokens card lives on the Members page; ?token highlights this one.
                "href": f"/settings/org/{quote(org_login, safe='')}/members?token={t.id}",
            }
        )
    return items


def _dismissed_retry(
    db: Session, tenant_id: int, failure: automation_failures.AutomationFailure, marks: dict[int, datetime]
) -> datetime | None:
    """Older versions keyed dismissals by the latest attempt. Other automations can fail between retries."""
    candidates = [row_id for row_id in marks if failure.audit_id < row_id <= failure.latest_id]
    if not candidates:
        return None
    matches = db.query(AuditLog.id).filter(
        AuditLog.tenant_id == tenant_id,
        AuditLog.action == f"{failure.name}.scheduled_failed",
        AuditLog.id.in_(candidates),
    )
    return max((marks[row_id] for (row_id,) in matches), default=None)


def _automation_failed_items(db: Session, ctx: OrgContext, dismissed: dict[str, datetime]) -> list[dict]:
    """One item per failing schedule, keyed and dated by its first failure until a success clears it."""
    items: list[dict] = []
    tenant_id = ctx.org.tenant_id
    marks = {
        int(key.split(":")[1]): at
        for key, at in dismissed.items()
        if key.startswith("automation_failed:") and _ITEM_ID.fullmatch(key)
    }
    for auto in automation_sweep.AUTOMATIONS:
        f = automation_failures.current_failure(db, tenant_id, auto.name)
        if f is None or not auto.available():
            continue
        override = getattr(ctx.org, auto.override_column)
        if automation_sweep.effective_cadence(override, automation_sweep.instance_cadence(auto.config_key)) is None:
            continue
        # Match the sweep's opt-ins, including owner/glob patterns, without loading every saved repo.
        enabled = db.query(AutomationRepoSetting.repo).filter(
            AutomationRepoSetting.tenant_id == tenant_id,
            AutomationRepoSetting.feature == auto.feature,
            AutomationRepoSetting.enabled.is_(True),
            AutomationRepoSetting.repo.contains("/"),
        ).first()
        if enabled is None:
            continue
        item_id = f"automation_failed:{f.audit_id}"
        if item_id not in dismissed and f.consecutive > 1:
            dismissed_at = _dismissed_retry(db, tenant_id, f, marks)
            if dismissed_at is not None:
                dismissed[item_id] = dismissed_at  # This response only. No write on a feed read.
        reason = f": {f.reason}" if f.reason else ""
        items.append(
            {
                "id": item_id,
                "kind": "automation_failed",
                "at": f.at,
                "title": f"{f.label} has failed {f.consecutive} time{'s' if f.consecutive != 1 else ''}{reason}",
                "detail": "Scheduled runs are retried automatically; see the audit log for each attempt.",
                "href": "/automation",
            }
        )
    return items


def _destination_paused_items(db: Session, org_login: str, tenant_id: int) -> list[dict]:
    """Destinations switched off after repeated failed sends. Standing items dated at the last attempt (the one that
    paused it), which clear when an admin re-enables or deletes the destination."""
    rows = (
        db.query(NotificationDestination)
        .filter(
            NotificationDestination.tenant_id == tenant_id,
            NotificationDestination.enabled.is_(False),
            NotificationDestination.last_status == "paused",
        )
        .order_by(NotificationDestination.id)
        .all()
    )
    return [
        {
            "id": f"destination_paused:{d.id}",
            "kind": "destination_paused",
            "at": _aware(d.last_attempt_at or d.created_at),
            "title": f"{d.name} ({d.kind}) failed {d.consecutive_failures} times and was paused",
            "detail": (d.last_error or "Alerts to it are not being delivered.")[:200],
            "href": f"/settings/org/{quote(org_login, safe='')}/settings#notifications",
        }
        for d in rows
    ]


def _saved_token_health_items(db: Session, tenant_id: int) -> list[dict]:
    """Saved PATs linked to this org that GitHub rejected, or that expire within the warning window (or already
    have). Standing warnings, so not cut by the feed's ``days``: an invalid token is dated when it turned invalid
    and an expiring one when it entered the window, so marking the feed read clears it and it does not reappear.
    The fix (Settings -> Saved tokens) belongs to a workspace admin; org admins see it so they can ask for it."""
    now = datetime.now(timezone.utc)
    items: list[dict] = []
    for t in db.query(SavedToken).filter(SavedToken.tenant_id == tenant_id).order_by(SavedToken.id).all():
        expires_at = _aware(t.expires_at) if t.expires_at is not None else None
        if t.health_status == "invalid" or (expires_at is not None and expires_at <= now):
            at = _aware(t.health_changed_at or t.health_checked_at or t.updated_at)
            if expires_at is not None and expires_at <= now:
                title, at = f"Saved token for {t.org} has expired", max(at, expires_at)
            else:
                title = f"Saved token for {t.org} no longer works"
            detail = "Scans and jobs that fall back to it will fail until a new token is saved."
        elif expires_at is not None and expires_at <= now + timedelta(days=WINDOW_DAYS):
            days_left = max(1, -(-int((expires_at - now).total_seconds()) // 86400))
            title = f"Saved token for {t.org} expires in {days_left} day{'s' if days_left != 1 else ''}"
            detail = "Save a replacement before scans and jobs that fall back to it start failing."
            # updated_at moves when the token is re-saved, so a replacement's warning is newer than any read
            # marker or dismissal made for the token it replaced; health_changed_at is when an expiry was first
            # learned, so one discovered inside the window is not dated before the admin's last read.
            at = max(
                expires_at - timedelta(days=WINDOW_DAYS),
                _aware(t.updated_at),
                _aware(t.health_changed_at) if t.health_changed_at is not None else _aware(t.updated_at),
            )
        else:
            continue
        items.append(
            {"id": f"saved_token_health:{t.id}", "kind": "saved_token_health", "at": at, "title": title, "detail": detail, "href": "/settings"}
        )
    return items


def _sla_windows() -> list[tuple[str, str, int]]:
    """(kind, severity, days) for every SLA window that is set, across the SLA-tracked alert kinds."""
    return [
        (kind, severity, days)
        for kind, windows in dependabot_burndown.sla_by_kind().items()
        for severity, days in windows.items()
        if days is not None
    ]


def _sla_breach_items(
    db: Session, tenant_id: int, since: datetime, per_source: int, cursor: Cursor | None = None, skip_repos: Sequence[str] = ()
) -> list[dict]:
    """Open Dependabot and code-scanning alerts that passed their SLA window inside the feed window, dated by
    the breach moment (opened + window), so each is one item that appears when it crosses the line."""
    now = datetime.now(timezone.utc)
    items: list[dict] = []
    for kind, severity, days in _sla_windows():
        window = timedelta(days=days)
        rows = (
            db.query(SecurityAlert)
            .filter(
                SecurityAlert.tenant_id == tenant_id,
                SecurityAlert.kind == kind,
                SecurityAlert.state == "open",
                SecurityAlert.severity == severity,
                SecurityAlert.created_at >= since - window,
                SecurityAlert.created_at <= now - window,
                *_repo_not_snoozed(skip_repos),
                # Dated by the breach moment (opened + window), so the cursor applies to that, per severity.
                *_after_cursor(SecurityAlert.created_at + window, SecurityAlert.id, "sla_breach", cursor),
            )
            .order_by(SecurityAlert.created_at.desc(), SecurityAlert.id.desc())
            .limit(per_source)
            .all()
        )
        items += [
            {
                "id": f"sla_breach:{r.id}",
                "kind": "sla_breach",
                "at": _aware(r.created_at) + window,
                "title": f"{severity.capitalize()} {dependabot_burndown.KIND_LABELS[kind]} alert past its {days}-day SLA in {r.repo}",
                "detail": f"Alert #{r.number}",
                "href": _burndown_href(r.repo, r.kind),
            }
            for r in rows
        ]
    return items


def _sla_unread_beyond_limit(
    db: Session, tenant_id: int, since: datetime, last_read, items: list, dismissed, skip_repos: Sequence[str] = ()
) -> int:
    """Unread SLA breaches the per-source LIMIT kept out of ``items``, with the same windows and dismissal rule."""
    now = datetime.now(timezone.utc)
    # Keyed by the integer id: a stored key may be zero-padded ("sla_breach:00042"), which the list path also matches.
    dismissed_at: dict[int, datetime] = {}
    for key, at in dismissed.items():
        if key.startswith("sla_breach:"):
            row_id = int(key[len("sla_breach:"):])
            dismissed_at[row_id] = max(at, dismissed_at.get(row_id, at))
    dismissed_ids = list(dismissed_at)
    total = 0
    for kind, severity, days in _sla_windows():
        window = timedelta(days=days)
        q = db.query(func.count()).select_from(SecurityAlert).filter(
            SecurityAlert.tenant_id == tenant_id,
            SecurityAlert.kind == kind,
            SecurityAlert.state == "open",
            SecurityAlert.severity == severity,
            SecurityAlert.created_at >= since - window,
            SecurityAlert.created_at <= now - window,
            *_repo_not_snoozed(skip_repos),
        )
        if dismissed_ids:
            # A dismissal made before the breach does not count as reading it (same rule as the list's `read`).
            read_ids = [
                row_id
                for row_id, created_at in db.query(SecurityAlert.id, SecurityAlert.created_at).filter(
                    SecurityAlert.id.in_(dismissed_ids), SecurityAlert.kind == kind, SecurityAlert.severity == severity
                )
                if _aware(dismissed_at[row_id]) >= _aware(created_at) + window
            ]
            if read_ids:
                q = q.filter(SecurityAlert.id.notin_(read_ids))
        if last_read is not None:
            q = q.filter(SecurityAlert.created_at + window > last_read)
        total += q.scalar() or 0
    listed = sum(
        1
        for i in items
        if i.kind == "sla_breach"
        and not (i.id in dismissed and _aware(dismissed[i.id]) >= _aware(i.at))
        and (last_read is None or _aware(i.at) > _aware(last_read))
    )
    return max(0, total - listed)


def _unread_beyond_limit(db: Session, filters: list, at_column, last_read, items: list, kind: str, dismissed) -> int:
    """Unread rows of one source past the read cursor that the per-source LIMIT kept out of ``items``.

    Rows the user dismissed are left out of both sides, so a dismissed row the limit cut is not counted
    as unread and a dismissed row that is listed does not make a cut row look listed."""
    model = at_column.class_
    prefix = f"{kind}:"
    dismissed_ids = [int(d[len(prefix):]) for d in dismissed if d.startswith(prefix)]
    q = db.query(func.count()).select_from(model).filter(*filters)
    if dismissed_ids:
        q = q.filter(model.id.notin_(dismissed_ids))
    if last_read is not None:
        q = q.filter(at_column > last_read)
    past_cursor_total = q.scalar() or 0
    past_cursor_listed = sum(
        1
        for i in items
        if i.kind == kind and i.id not in dismissed and (last_read is None or _aware(i.at) > _aware(last_read))
    )
    return max(0, past_cursor_total - past_cursor_listed)


@router.get("/orgs/{org_login}/notifications", response_model=NotificationFeed)
def get_notifications(
    org_login: str,
    days: int = Query(default=WINDOW_DAYS, ge=1, le=MAX_WINDOW_DAYS, description="How far back to look"),
    limit: int = Query(default=MAX_ITEMS, ge=1, le=MAX_LIMIT, description="Most items to return"),
    before: datetime | None = Query(
        default=None,
        description="Cursor: only items dated before this time (the `at` of the last item already loaded). "
        "`unread_count` is 0 on such a page; take it from the first page.",
    ),
    before_id: str | None = Query(
        default=None,
        pattern=_ITEM_ID.pattern,
        description="With `before`: the `id` of the last item already loaded, so items sharing its `at` "
        "are neither skipped nor repeated.",
    ),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """The caller's notification feed for this org, newest first, paged with the `before`/`before_id` cursor."""
    tenant_id = ctx.org.tenant_id
    since = datetime.now(timezone.utc) - timedelta(days=days)
    if before_id is not None and before is None:
        raise HTTPException(status_code=422, detail="before_id needs before")
    # Without before_id the cursor is strict: an empty kind sorts before every real one, so nothing at
    # `before` itself is kept.
    cursor: Cursor | None = None
    if before is not None:
        cursor_kind, _, cursor_row = (before_id or ":0").partition(":")
        cursor = (_aware(before), cursor_kind, int(cursor_row))
    per_source = max(_PER_SOURCE, limit)
    last_read = notification_read_repo.get_last_read(db, user.id, tenant_id)
    dismissed = notification_dismissal_repo.get_dismissed(db, user.id, tenant_id)
    # Muted kinds are left out of the list and of the unread count here, once, so the bell badge and the
    # Overview "since last visit" card (both read this feed) always agree.
    # A snoozed kind is muted until its snooze ends; a snoozed repo drops that repo's alert items (SQL-side, so
    # the unread count below agrees with the list).
    snoozed_kinds, snoozed_repos = notification_snooze_repo.active(db, user.id, tenant_id)
    muted = notification_preference_repo.get_muted(db, user.id, tenant_id) | snoozed_kinds
    is_admin = ctx.membership.role == "admin"

    raw: list[dict] = []
    if "critical_alert" not in muted:
        raw += _critical_alert_items(db, tenant_id, since, per_source, cursor, snoozed_repos, secrets=is_admin)
    if "score_drop" not in muted:
        raw += _score_drop_items(db, org_login, tenant_id, since, per_source, cursor)
    if is_admin and "job_failed" not in muted:
        raw += _failed_job_items(db, org_login, tenant_id, since, per_source, cursor)
    public_filters = [AuditLog.tenant_id == tenant_id, AuditLog.action == "repository.made_public", AuditLog.created_at >= since]
    if snoozed_repos:
        # The audit row keeps the name of the day: match it by repo name alone (an org rename changes the owner),
        # and by the names a snoozed repo had before it was renamed.
        public_filters.append(
            func.lower(func.split_part(AuditLog.target, "/", 2)).notin_([r.split("/")[-1].lower() for r in snoozed_repos])
        )
        public_filters += [
            # A row that still names the old repo after it moved is a different repo reusing the name, so the
            # row's own GitHub time is compared with the move's (both event times), not its insert time.
            or_(func.lower(AuditLog.target) != old, _row_event_at() >= moved_at)
            for old, moved_at in repo_move_repo.former_names(db, tenant_id, snoozed_repos)
        ]
    if is_admin and "repo_made_public" not in muted:
        raw += _public_repo_items(db, org_login, public_filters, per_source, cursor)
    if is_admin and "permission_drift" not in muted:
        raw += _permission_drift_items(db, ctx, org_login, since)
    if is_admin and "app_access" not in muted:
        raw += _app_access_items(db, ctx, org_login, since)
    if is_admin and "waiver_expired" not in muted:
        raw += _waiver_expired_items(db, org_login, tenant_id, since)
    if is_admin and "waiver_expiring" not in muted:
        raw += _waiver_expiring_items(db, org_login, tenant_id, ctx.org)
    if is_admin and "waiver_request" not in muted:
        raw += _waiver_request_items(db, org_login, tenant_id)
    if is_admin and "api_token_expiring" not in muted:
        raw += _api_token_expiring_items(db, org_login, tenant_id)
    if is_admin and "saved_token_health" not in muted:
        raw += _saved_token_health_items(db, tenant_id)
    if is_admin and "automation_failed" not in muted:
        raw += _automation_failed_items(db, ctx, dismissed)
    if is_admin and "destination_paused" not in muted:
        raw += _destination_paused_items(db, org_login, tenant_id)
    if "below_target" not in muted:
        raw += _below_target_items(db, org_login, ctx.org, tenant_id)
    if "sla_breach" not in muted:
        raw += _sla_breach_items(db, tenant_id, since, per_source, cursor, snoozed_repos)

    if cursor is not None:
        # permission drift, waivers and token expiries are not row-limited, so they are cut here instead of in a query.
        raw = [i for i in raw if _item_key(i) < cursor]
    raw.sort(key=_item_key, reverse=True)
    items = [
        NotificationItem(
            **i,
            # Publication IDs identify immutable audit events. Clock skew cannot make one recur.
            read=(i["id"] in dismissed and (
                i["kind"] == "repo_made_public" or _aware(dismissed[i["id"]]) >= _aware(i["at"])
            ))
            or (last_read is not None and _aware(i["at"]) <= _aware(last_read)),
        )
        for i in raw
    ]
    # Counted before the list is cut to MAX_ITEMS, and (for the sources that are cut to _PER_SOURCE
    # rows) including the unread rows that cut left out, so a long list never under-reports.
    unread_count = sum(1 for i in items if not i.read)
    if cursor is not None:
        # A later page lists older items only; the unread badge is the first page's job.
        return NotificationFeed(org=org_login, unread_count=0, items=items[:limit], last_read_at=last_read)
    if "critical_alert" not in muted:
        unread_count += _unread_beyond_limit(db, _critical_alert_filters(tenant_id, since, snoozed_repos, is_admin), SecurityAlert.ingested_at, last_read, items, "critical_alert", dismissed)
    if is_admin and "job_failed" not in muted:
        unread_count += _unread_beyond_limit(db, _failed_job_filters(tenant_id, since), Job.updated_at, last_read, items, "job_failed", dismissed)
    if is_admin and "repo_made_public" not in muted:
        unread_count += _unread_beyond_limit(db, public_filters, AuditLog.created_at, last_read, items, "repo_made_public", dismissed)
    if "sla_breach" not in muted:
        unread_count += _sla_unread_beyond_limit(db, tenant_id, since, last_read, items, dismissed, snoozed_repos)
    return NotificationFeed(
        org=org_login,
        unread_count=unread_count,
        items=items[:limit],
        last_read_at=last_read,
    )


@router.get("/orgs/{org_login}/notifications/preferences", response_model=NotificationPreferences)
def get_notification_preferences(
    org_login: str,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return NotificationPreferences(muted_kinds=sorted(notification_preference_repo.get_muted(db, user.id, ctx.org.tenant_id)))


@router.put("/orgs/{org_login}/notifications/preferences", response_model=NotificationPreferences)
def set_notification_preferences(
    org_login: str,
    body: NotificationPreferences,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Replace the caller's muted kinds for this org. Per user: it never changes what anyone else sees."""
    stored = notification_preference_repo.set_muted(db, user.id, ctx.org.tenant_id, body.muted_kinds)
    return NotificationPreferences(muted_kinds=stored)


_REPO_TARGET = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


@router.get("/orgs/{org_login}/notifications/snoozes", response_model=list[SnoozeOut])
def list_notification_snoozes(
    org_login: str,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """The caller's active snoozes (kinds and repositories) for this org."""
    return notification_snooze_repo.list_active(db, user.id, ctx.org.tenant_id)


@router.put("/orgs/{org_login}/notifications/snoozes", response_model=SnoozeOut)
def snooze_notifications(
    org_login: str,
    body: SnoozeIn,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Hide a notification kind, or one repository's alert items, from the caller's feed for ``days`` days.
    Per user; snoozing the same target again moves its end."""
    if body.scope == "kind" and body.target not in get_args(NotificationKind):
        raise HTTPException(status_code=422, detail="Unknown notification kind")
    if body.scope == "repo" and not _REPO_TARGET.match(body.target):
        raise HTTPException(status_code=422, detail="A repository is named owner/repo")
    return notification_snooze_repo.snooze(db, user.id, ctx.org.tenant_id, body.scope, body.target, body.days)


@router.delete("/orgs/{org_login}/notifications/snoozes", status_code=204)
def cancel_notification_snooze(
    org_login: str,
    scope: Literal["kind", "repo"],
    target: str = Query(min_length=1, max_length=200),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """End a snooze early; ending one that does not exist is a no-op."""
    notification_snooze_repo.cancel(db, user.id, ctx.org.tenant_id, scope, target)


_MAX_ROW_ID = 2_147_483_647  # the source tables use 32-bit integer ids


def _item_exists(db: Session, ctx: OrgContext, org_login: str, kind: str, row_id: int) -> bool:
    """Whether ``kind:row_id`` names a row this caller's feed can show, so dismissals only ever hold real items
    (not arbitrary ids a client invents, or admin-only ones a member cannot see)."""
    if row_id > _MAX_ROW_ID:
        return False
    tenant_id = ctx.org.tenant_id
    is_admin = ctx.membership.role == "admin"
    if kind == "critical_alert":  # shown to members, except the secret-scanning ones (an admin read)
        readable = [] if is_admin else [SecurityAlert.kind != "secret_scanning"]
        return db.query(SecurityAlert.id).filter(
            SecurityAlert.id == row_id, SecurityAlert.tenant_id == tenant_id, *readable
        ).first() is not None
    elif kind == "score_drop":
        model = ScanResult
    elif kind == "sla_breach":  # shown to every member; the feed only builds these from SLA-tracked alert kinds
        return db.query(SecurityAlert.id).filter(
            SecurityAlert.id == row_id,
            SecurityAlert.tenant_id == tenant_id,
            SecurityAlert.kind.in_(dependabot_burndown.KINDS),
        ).first() is not None
    elif kind == "below_target":  # shown to every member; the item is keyed by the first scan of the current stretch
        target = ctx.org.target_score
        run = None if target is None else _below_target_run(db, org_login, tenant_id, target)
        return run is not None and run[1].id == row_id
    elif not is_admin:
        return False
    elif kind == "job_failed":
        return db.query(Job.id).filter(Job.id == row_id, *_failed_job_filters_any_age(tenant_id)).first() is not None
    elif kind == "repo_made_public":
        return db.query(AuditLog.id).filter(
            AuditLog.id == row_id, AuditLog.tenant_id == tenant_id, AuditLog.action == "repository.made_public",
        ).first() is not None
    elif kind == "app_access":
        return db.query(AuditLog.id).filter(
            AuditLog.id == row_id, AuditLog.tenant_id == tenant_id, AuditLog.action.in_(_APP_ACCESS_ACTIONS),
        ).first() is not None
    elif kind == "permission_drift":
        install = installation_repo.get_for_org(db, org_id=ctx.org.id, account_login=org_login)
        return install is not None and install.id == row_id
    elif kind == "api_token_expiring":
        model = ApiToken
    elif kind == "saved_token_health":
        model = SavedToken
    elif kind == "automation_failed":
        return db.query(AuditLog.id).filter(
            AuditLog.id == row_id,
            AuditLog.tenant_id == tenant_id,
            AuditLog.action.in_([f"{n}.scheduled_failed" for n in automation_failures.AUTOMATION_LABELS]),
        ).first() is not None
    elif kind == "destination_paused":  # only a destination that is paused right now has a feed item
        return db.query(NotificationDestination.id).filter(
            NotificationDestination.id == row_id,
            NotificationDestination.tenant_id == tenant_id,
            NotificationDestination.last_status == "paused",
        ).first() is not None
    elif kind == "waiver_request":
        return db.query(WaiverRequest.id).filter(
            WaiverRequest.id == row_id, WaiverRequest.tenant_id == tenant_id, WaiverRequest.status == "pending"
        ).first() is not None
    else:  # waiver_expired, waiver_expiring: the only kinds left, both admin-only
        model = CheckWaiver
    return db.query(model.id).filter(model.id == row_id, model.tenant_id == tenant_id).first() is not None


def _failed_job_filters_any_age(tenant_id: int) -> list:
    return [Job.tenant_id == tenant_id, Job.status == "failed"]


@router.post("/orgs/{org_login}/notifications/{item_id}/dismiss", status_code=204)
def dismiss_notification(
    org_login: str,
    item_id: str,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Mark one notification read for the caller only, without moving the read-up-to marker. ``item_id`` is
    an id from the feed; anything else is rejected so the table only ever holds ids the feed can produce."""
    if not _ITEM_ID.fullmatch(item_id):
        raise HTTPException(status_code=422, detail="Not a notification id")
    kind, _, raw_id = item_id.partition(":")
    if raw_id != str(int(raw_id)):
        raise HTTPException(status_code=422, detail="Not a notification id")
    if not _item_exists(db, ctx, org_login, kind, int(raw_id)):
        raise HTTPException(status_code=404, detail="No such notification")
    notification_dismissal_repo.dismiss(db, user.id, ctx.org.tenant_id, item_id)


class MarkKindReadBody(BaseModel):
    kind: NotificationKind


# Bounds one read-kind request to this many feed pages (MAX_LIMIT items each), so it cannot scan without limit.
_MAX_READ_KIND_PAGES = 10


@router.post("/orgs/{org_login}/notifications/read-kind", status_code=204)
def mark_kind_read(
    org_login: str,
    body: MarkKindReadBody,
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Mark every unread notification of one kind read for the caller only, by dismissing each (the read-up-to
    marker is untouched). Covers what the caller's own feed lists (widest window), paged newest first, so
    already-read items of other kinds never crowd it out; a kind the caller cannot see (admin-only ones,
    muted ones) is a no-op."""
    ids: list[str] = []
    before: datetime | None = None
    before_id: str | None = None
    for _ in range(_MAX_READ_KIND_PAGES):
        feed = get_notifications(
            org_login=org_login, days=MAX_WINDOW_DAYS, limit=MAX_LIMIT, before=before, before_id=before_id, ctx=ctx, user=user, db=db
        )
        ids += [i.id for i in feed.items if i.kind == body.kind and not i.read]
        if len(feed.items) < MAX_LIMIT:
            break
        before, before_id = feed.items[-1].at, feed.items[-1].id
    notification_dismissal_repo.dismiss_many(db, user.id, ctx.org.tenant_id, ids)


class MarkReadBody(BaseModel):
    # The newest item the client has shown. Only items up to here are marked read, so one that arrived
    # after the feed was loaded is not silently swallowed. Omitted = everything up to now.
    up_to: datetime | None = None


@router.post("/orgs/{org_login}/notifications/read", status_code=204)
def mark_notifications_read(
    org_login: str,
    body: MarkReadBody = Body(default_factory=MarkReadBody),
    ctx: OrgContext = Depends(require_org_role(min_role="member")),
    user: UserOut = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Mark notifications read for the caller only, up to ``up_to`` (clamped to now)."""
    now = datetime.now(timezone.utc)
    at = min(_aware(body.up_to), now) if body.up_to else now
    notification_read_repo.mark_read(db, user.id, ctx.org.tenant_id, at)
