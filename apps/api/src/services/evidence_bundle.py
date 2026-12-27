"""Compliance evidence bundle: one dated zip tying together what an auditor asks for.

Contents (all scoped to one org's tenant, over an optional date range):
- ``scan_history.csv`` and ``failed_checks.csv``: every scan, and per scan each failing/erroring check
  (with any waiver that excluded it from the score);
- ``remediation_timeline.csv``: one row per check failure episode (first fail to pass/not_applicable/stop);
- ``control_mapping.csv``: which SOC 2, CIS v8 and ISO 27001 controls each check gives evidence for (a static table,
  ``services/control_mapping.py``); ``failed_checks.csv`` carries the same controls per failing check;
- ``members.csv`` and ``outside_collaborators.csv``: the org roster with role and 2FA status, and the
  repository access held by outside collaborators;
- ``waivers.csv``: the waiver (accepted-risk) register as it stands, whether or not a waiver currently masks a
  failing check; a revoked waiver is deleted, so its revocation is in ``audit_log.csv`` instead;
- ``audit_log.csv``: the org's audit slice, read server-side with the same tenant filter as
  ``GET /orgs/{org}/audit`` (not whatever rows a browser happened to load);
- ``manifest.json``: when, for whom, what range, which Clevis version, row counts and truncation flags.

Known omissions due to a list cap are flagged ``truncated`` in the manifest.
``failed_checks.csv`` marks repository-list completeness as ``unknown`` when the stored evidence is
insufficient or contradictory.
The roster comes from Clevis's ingested copy (webhooks plus the membership reconciliation poll), not a
live GitHub call, so an export needs no GitHub token; the manifest says how fresh that copy is.
CSV cells get the same spreadsheet formula-injection defence as ``apps/ui/lib/csv.ts``.
"""

import csv
import io
import json
import re
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from checks.github_checks import MAX_AFFECTED_REPOS
from sqlalchemy.orm import Session

from src.core.path_params import REPO_NAME_RE
from src.core.version import VERSION
from src.core.db import OrgMember, OrgMembershipSyncCursor, RepoCollaborator
from src.repositories import audit_repo, scan_results_repo, waiver_repo
from src.services import control_mapping

SCAN_LIMIT = 5000
AUDIT_LIMIT = 10000
ROSTER_LIMIT = 10000

_FORMULA_PREFIX = re.compile(r"^[=+\-@\t\r]")
_PLAIN_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def csv_cell(value: object) -> str:
    """One CSV field value, defanged against spreadsheet formula injection: a leading =, +, -, @, tab or
    CR (other than a plain number) gets a single quote prepended. Quoting itself is left to csv.writer."""
    if value is None:
        text = ""
    elif isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    if _FORMULA_PREFIX.match(text) and not _PLAIN_NUMBER.match(text):
        text = "'" + text
    return text


def to_csv(header: list[str], rows: list[list[object]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow([csv_cell(h) for h in header])
    for row in rows:
        writer.writerow([csv_cell(v) for v in row])
    return out.getvalue()


def _iso(value: datetime | None) -> str:
    return value.isoformat() if value else ""


# Historical checks with repo-entry counters. Dependabot counters count alerts, not repo entries.
# For each tuple, subtract the remaining counters from the first to get affected entries.
_LEGACY_REPO_COUNTERS = {
    "repository_default_branch_protection_enabled": ("checked", "protected", "unknown"),
    "repository_secret_scanning_enabled": ("total", "enabled"),
    "repository_secret_scanning_push_protection": ("total", "enabled"),
    "repository_code_scanning_alerts_clear": ("repos_with_alerts",),
    "repository_default_branch_no_force_push": ("force_push_allowed",),
}


_LEGACY_REPO_UPPER_BOUNDS = {
    "repository_code_scanning_alerts_clear": ("total_repos", "open"),
    "repository_default_branch_no_force_push": ("repos_checked",),
}


def _valid_repo_count(count: object) -> bool:
    return type(count) is int and count >= 0


def _normalize_repo_name(name: str) -> str | None:
    return name.casefold() if REPO_NAME_RE.fullmatch(name) else None


def _repos_truncated(
    check_id: str,
    value: dict,
    normalize_name: Callable[[str], str | None] = _normalize_repo_name,
) -> bool | str:
    repos = value.get("repos", [])
    if not isinstance(repos, list):
        return "unknown"
    retained = {
        normalize_name(name) if isinstance(name, str) else None for name in repos
    }
    # A rejected entry makes the evidence uncertain even when an explicit count is available.
    if None in retained:
        return "unknown"
    has_duplicates = len(retained) != len(repos)

    # Historical counters measure evaluated entries and can overcount duplicates.
    # They are upper bounds on an explicit count of distinct repositories.
    fields = _LEGACY_REPO_COUNTERS.get(check_id, ())
    counters = [value[key] for key in fields if key in value]
    bounds = [
        value[key]
        for key in _LEGACY_REPO_UPPER_BOUNDS.get(check_id, ())
        if key in value
    ]
    if any(not _valid_repo_count(count) for count in (*counters, *bounds)):
        return "unknown"
    if counters and len(counters) != len(fields):
        return "unknown"
    historical = counters[0] - sum(counters[1:]) if counters else None
    if historical is not None:
        if historical < 0 or any(historical > bound for bound in bounds):
            return "unknown"
        bounds.append(historical)

    if "affected_repo_count" in value:
        affected = value["affected_repo_count"]
        if not _valid_repo_count(affected) or any(affected > bound for bound in bounds):
            return "unknown"
        if affected > len(retained):
            return True
        return "unknown" if has_duplicates or affected < len(retained) else False

    if has_duplicates or any(len(retained) > bound for bound in bounds):
        return "unknown"
    if historical is not None:
        return False if historical == len(retained) else "unknown"
    if len(retained) >= MAX_AFFECTED_REPOS:
        return "unknown"
    # Aggregate-only checks (repo hygiene, outside-collaborator admins) count misses without naming them.
    if not retained and (fields or check_id == "repository_dependabot_alerts_clear" or value.get("missing")):
        return "unknown"
    return False


def _scan_files(scans: list[dict]) -> tuple[str, str, int, bool, int]:
    history, failing = [], []
    any_repos_truncated = False
    unknown_rows = 0
    # Names recur across checks and scans. Keep the cache bounded and local to this export.
    normalize_name = lru_cache(maxsize=4096)(_normalize_repo_name)
    control_labels = {
        check_id: "; ".join(control_mapping.control_label(row) for row in control_mapping.controls_for(check_id))
        for check_id in control_mapping.CHECK_CONTROLS
    }
    for s in scans:
        history.append([s["id"], s["created_at"], s["owner"], s["score"], s["total_checks"], s["failed_checks"]])
        for c in s["checks"]:
            if c.get("status") not in ("fail", "error"):
                continue
            check_id = str(c.get("id"))
            raw_value = c.get("value")
            value = raw_value if isinstance(raw_value, dict) else {}
            repos = value.get("repos")
            if isinstance(repos, list):
                try:
                    repo_cell = "; ".join(repos)
                except TypeError:
                    # Preserve the existing rendering of unexpected historical values.
                    repo_cell = "; ".join(str(repo) for repo in repos)
            else:
                repo_cell = ""
            repos_truncated = _repos_truncated(check_id, value, normalize_name)
            unknown_rows += repos_truncated == "unknown"
            any_repos_truncated = any_repos_truncated or repos_truncated is True
            waived = c.get("waived") or {}
            failing.append([
                s["id"], s["created_at"], c.get("id"), c.get("title"), c.get("severity"), c.get("status"),
                c.get("scored"), repo_cell,
                waived.get("until"), waived.get("owner"), waived.get("reason"),
                control_labels.get(check_id, ""),
                repos_truncated,
            ])
    return (
        to_csv(["scan_id", "scanned_at", "owner", "score", "total_checks", "failed_checks"], history),
        to_csv(
            ["scan_id", "scanned_at", "check_id", "title", "severity", "status", "scored", "repos",
             "waived_until", "waived_owner", "waived_reason", "controls", "repos_truncated"],
            failing,
        ),
        len(failing),
        any_repos_truncated,
        unknown_rows,
    )


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _remediation_timeline(
    scans: list[dict],
    as_of: datetime,
    *,
    window_start_clipped: bool = False,
) -> tuple[str, int]:
    """Derive one row per check failure episode from oldest to newest loaded scan."""
    open_episodes: dict[str, dict[str, object]] = {}
    episodes: list[dict[str, object]] = []
    # list_for_export returns scans newest-first; walk chronologically to pair failures with fixes.
    chronological = list(reversed(scans))
    last_idx = len(chronological) - 1
    for idx, scan in enumerate(chronological):
        scanned_at = scan.get("created_at") or ""
        for check in scan.get("checks", []):
            raw_id = check.get("id")
            if not raw_id:
                continue
            check_id = str(raw_id)
            status = check.get("status")
            waived = bool(check.get("waived"))
            if status == "fail":
                if check_id not in open_episodes:
                    episode: dict[str, object] = {
                        "check_id": check_id,
                        "status": "open",
                        "first_failed_scan_at": scanned_at,
                        "closed_at": "",
                        "last_seen_scan_at": scanned_at,
                        "last_seen_idx": idx,
                        "waived": waived,
                        "first_scan_in_window": idx == 0 and window_start_clipped,
                    }
                    open_episodes[check_id] = episode
                    episodes.append(episode)
                else:
                    open_episodes[check_id]["last_seen_scan_at"] = scanned_at
                    open_episodes[check_id]["last_seen_idx"] = idx
                    open_episodes[check_id]["waived"] = waived
            elif status in ("pass", "not_applicable"):
                episode = open_episodes.pop(check_id, None)
                if episode is not None:
                    episode["closed_at"] = scanned_at
                    episode["last_seen_scan_at"] = scanned_at
                    episode["last_seen_idx"] = idx
                    episode["status"] = "passed" if status == "pass" else "not_applicable"
            elif check_id in open_episodes:
                # Transient errors (or other non-closing states) keep the episode open and evaluated.
                open_episodes[check_id]["last_seen_scan_at"] = scanned_at
                open_episodes[check_id]["last_seen_idx"] = idx

    for episode in open_episodes.values():
        if int(episode["last_seen_idx"]) < last_idx:
            episode["status"] = "no_longer_evaluated"

    rows: list[list[object]] = []
    for episode in episodes:
        start_ts = str(episode["first_failed_scan_at"])
        closed_ts = str(episode["closed_at"])
        last_seen_ts = str(episode["last_seen_scan_at"])
        start_dt = _parse_utc(start_ts)
        if episode["status"] == "no_longer_evaluated":
            end_dt = _parse_utc(last_seen_ts) or as_of
        else:
            end_dt = _parse_utc(closed_ts) or as_of
        days_open: object = (
            round(max((end_dt - start_dt).total_seconds() / 86400, 0.0), 2)
            if start_dt is not None
            else ""
        )
        rows.append([
            episode["check_id"],
            episode["status"],
            start_ts,
            closed_ts,
            last_seen_ts,
            days_open,
            episode["waived"],
            episode["first_scan_in_window"],
        ])

    return (
        to_csv(
            [
                "check_id",
                "status",
                "first_failed_scan_at",
                "closed_at",
                "last_seen_scan_at",
                "days_open",
                "waived",
                "first_scan_in_window",
            ],
            rows,
        ),
        len(rows),
    )


def build_bundle(
    db: Session,
    *,
    org_login: str,
    tenant_id: int,
    generated_by: str,
    since: datetime | None,
    until: datetime | None,
) -> tuple[bytes, dict]:
    """The zip bytes and the manifest dict. `until` is an inclusive end-of-day instant; the caller must
    have set the tenant session context (the roster tables are row-level secured)."""
    now = datetime.now(timezone.utc)
    files: dict[str, dict] = {}
    contents: dict[str, str] = {}

    scans = scan_results_repo.list_for_export(
        db, owner=org_login, since=since, until=until, limit=SCAN_LIMIT, org_tenant_id=tenant_id
    )
    scans_truncated = len(scans) > SCAN_LIMIT
    scans = scans[:SCAN_LIMIT]
    history_csv, failed_csv, failing_rows, repos_truncated, unknown_rows = _scan_files(scans)
    until_utc = _as_utc(until)
    timeline_as_of = min(until_utc, now) if until_utc is not None else now
    timeline_csv, timeline_rows = _remediation_timeline(
        scans,
        timeline_as_of,
        window_start_clipped=(since is not None) or scans_truncated,
    )
    contents["scan_history.csv"] = history_csv
    contents["failed_checks.csv"] = failed_csv
    contents["remediation_timeline.csv"] = timeline_csv
    files["scan_history.csv"] = {"rows": len(scans), "truncated": scans_truncated}
    files["failed_checks.csv"] = {
        "rows": failing_rows,
        "truncated": scans_truncated or repos_truncated,
        "repos_truncated": repos_truncated,
        "repos_truncation_unknown_rows": unknown_rows,
    }
    files["remediation_timeline.csv"] = {"rows": timeline_rows, "truncated": scans_truncated}

    mapping_rows = [
        [cid, control_mapping.framework_name(r["framework"]), r["id"], r["name"]]
        for cid in control_mapping.CHECK_CONTROLS
        for r in control_mapping.controls_for(cid)
    ]
    contents["control_mapping.csv"] = to_csv(["check_id", "framework", "control_id", "control_name"], mapping_rows)
    files["control_mapping.csv"] = {"rows": len(mapping_rows), "truncated": False}

    members = (
        db.query(OrgMember).filter(OrgMember.tenant_id == tenant_id).order_by(OrgMember.login).limit(ROSTER_LIMIT + 1).all()
    )
    members_truncated = len(members) > ROSTER_LIMIT
    members = members[:ROSTER_LIMIT]
    contents["members.csv"] = to_csv(
        ["login", "role", "two_factor_enabled", "added_at"],
        [[m.login, m.role, m.two_factor_enabled, _iso(m.added_at)] for m in members],
    )
    files["members.csv"] = {"rows": len(members), "truncated": members_truncated}

    outside_q = db.query(RepoCollaborator).filter(RepoCollaborator.tenant_id == tenant_id)
    outside = (
        outside_q.filter(RepoCollaborator.is_outside_collaborator.is_(True))
        .order_by(RepoCollaborator.repo, RepoCollaborator.login)
        .limit(ROSTER_LIMIT + 1)
        .all()
    )
    outside_truncated = len(outside) > ROSTER_LIMIT
    outside = outside[:ROSTER_LIMIT]
    unclassified = outside_q.filter(RepoCollaborator.is_outside_collaborator.is_(None)).count()
    contents["outside_collaborators.csv"] = to_csv(
        ["login", "repo", "permission", "granted_at"],
        [[c.login, c.repo, c.permission, _iso(c.granted_at)] for c in outside],
    )
    files["outside_collaborators.csv"] = {"rows": len(outside), "truncated": outside_truncated}

    # The register is the current state, so the date range does not apply. A tenant is capped at a handful of
    # waivers, so it is never truncated.
    waivers = waiver_repo.list_for_tenant(db, tenant_id)
    contents["waivers.csv"] = to_csv(
        ["check_id", "repos", "reason", "owner", "created_by", "created_at", "expires_at", "status"],
        [
            [
                w.check_id, "; ".join(w.repos) if w.repos else "whole organization", w.reason, w.owner,
                w.created_by, _iso(w.created_at), _iso(w.expires_at), "active" if w.expires_at > now else "expired",
            ]
            for w in waivers
        ],
    )
    files["waivers.csv"] = {"rows": len(waivers), "truncated": False}

    # list_for_tenant treats `until` as exclusive, so step past the inclusive end-of-day instant.
    try:
        audit_until = until + timedelta(microseconds=1) if until else None
    except OverflowError:  # until is the largest representable instant: effectively no upper bound
        audit_until = None
    audit = audit_repo.list_for_tenant(db, tenant_id, since=since, until=audit_until, limit=AUDIT_LIMIT + 1)
    audit_truncated = len(audit) > AUDIT_LIMIT
    audit = audit[:AUDIT_LIMIT]
    contents["audit_log.csv"] = to_csv(
        ["id", "created_at", "actor", "action", "target", "payload"],
        [[a.id, _iso(a.created_at), a.actor, a.action, a.target, a.payload] for a in audit],
    )
    files["audit_log.csv"] = {"rows": len(audit), "truncated": audit_truncated}

    cursor = db.get(OrgMembershipSyncCursor, tenant_id)
    notes = [
        "failed_checks.csv repos_truncated marks whether affected repository names are missing from the stored "
        "list. Rows with insufficient or contradictory evidence show unknown and are counted in "
        "repos_truncation_unknown_rows. Only confirmed omissions set the manifest truncation flag.",
        "control_mapping.csv is Clevis's static, indicative mapping of checks to SOC 2 (2017 TSC), CIS Controls v8 and "
        "ISO/IEC 27001:2022 Annex A controls: evidence toward a control, not proof that it is met. Checks with no "
        "clear counterpart are not listed.",
        "members.csv and outside_collaborators.csv are Clevis's ingested copy (GitHub webhooks plus the "
        "membership reconciliation poll), not a live GitHub read; see roster_last_synced_at.",
        "two_factor_enabled is empty when the reconciliation poll has not read it yet (unknown, not off).",
        "waivers.csv is the register as of generated_at, regardless of the date range; a revoked waiver is "
        "deleted from it. Its waiver.revoke audit row is recorded in the audit log and appears in audit_log.csv only "
        "when the date range and row limit include it.",
        "audit_log.csv lists the rows that existed when this export was generated; the export itself is "
        "recorded as an evidence.export row afterwards.",
        "remediation_timeline.csv records one row per failure episode derived from loaded scans in the exported "
        "date range (first_failed_scan_at to closed_at, empty when open or no_longer_evaluated). Open episodes "
        "age to min(until, generated_at); checks absent from later scans are marked no_longer_evaluated and stop "
        "aging at last_seen_scan_at. When since is set or truncated is true, a check already failing earlier starts "
        "at the earliest in-window scan (first_scan_in_window=true). waived reflects the last failing scan of the "
        "episode; transient error scans keep an episode open, and pass or not_applicable closes it.",
    ]
    if unclassified:
        notes.append(
            f"{unclassified} collaborator grant(s) are not yet classified as outside or member and are not listed."
        )
    manifest = {
        "generated_at": now.isoformat(),
        "generated_by": generated_by,
        "org": org_login,
        "range": {"since": _iso(since) or None, "until": _iso(until) or None},
        "clevis_version": VERSION,
        "roster_last_synced_at": _iso(cursor.last_synced_at) if cursor and cursor.last_synced_at else None,
        "truncated": any(f["truncated"] for f in files.values()),
        "files": files,
        "notes": notes,
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        for name, text in contents.items():
            z.writestr(name, text)
    return buf.getvalue(), manifest
