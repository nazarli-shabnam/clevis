"""Compliance evidence bundle: one dated zip tying together what an auditor asks for.

Contents (all scoped to one org's tenant, over an optional date range):
- ``scan_history.csv`` and ``failed_checks.csv``: every scan, and per scan each failing/erroring check
  (with any waiver that excluded it from the score);
- ``control_mapping.csv``: which SOC 2, CIS v8 and ISO 27001 controls each check gives evidence for (a static table,
  ``services/control_mapping.py``); ``failed_checks.csv`` carries the same controls per failing check;
- ``open_alerts_sla.csv``: per repo and kind (Dependabot, code scanning), the open critical and high alerts Clevis
  has stored, the oldest one's age and how many are past their SLA window, with the windows in force at export time;
- ``members.csv`` and ``outside_collaborators.csv``: the org roster with role and 2FA status, and the
  repository access held by outside collaborators;
- ``clevis_access.csv``: who can open the org in Clevis, with role and source, the same rows as the members export
  (``services/access_review.py``);
- ``waivers.csv``: the waiver (accepted-risk) register as it stands, whether or not a waiver currently masks a
  failing check, revoked waivers included, with who revoked each and when;
- ``audit_log.csv``: the org's audit slice, read server-side with the same tenant filter as
  ``GET /orgs/{org}/audit`` (not whatever rows a browser happened to load);
- ``manifest.json``: when, for whom, what range, which Clevis version, the scoring policy in force, row counts,
  truncation flags and the SHA-256 of every CSV;
- ``SHA256SUMS``: the SHA-256 of every other file, manifest included, for ``sha256sum -c SHA256SUMS``. It only
  catches accidental corruption: whoever edits a CSV can edit its line here too.

To detect tampering, the caller records the manifest's own hash in the ``evidence.export`` audit row. Match
``manifest.json`` to that row first, then each CSV to the manifest's ``sha256`` map (never to ``SHA256SUMS``, which
nothing outside the zip vouches for).

Known omissions due to a list cap are flagged ``truncated`` in the manifest.
``failed_checks.csv`` marks repository-list completeness as ``unknown`` when the stored evidence is
insufficient or contradictory.
The roster comes from Clevis's ingested copy (webhooks plus the membership reconciliation poll), not a
live GitHub call, so an export needs no GitHub token; the manifest says how fresh that copy is.
CSV cells get the same spreadsheet formula-injection defence as ``apps/ui/lib/csv.ts``.
"""

import csv
import hashlib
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
from src.core.db import OrgMember, OrgMembershipSyncCursor, RepoCollaborator, SecurityAlert
from src.repositories import audit_repo, scan_results_repo, waiver_repo
from src.services import access_review, control_mapping, dependabot_burndown

SCAN_LIMIT = 5000
AUDIT_LIMIT = 10000
ROSTER_LIMIT = 10000
ALERT_REPO_LIMIT = 10000

# Checks whose controls another file in the bundle also gives evidence for, named in control_mapping.csv.
_SUPPORTING_FILES = {
    "repository_dependabot_alerts_clear": "open_alerts_sla.csv",
    "repository_code_scanning_alerts_clear": "open_alerts_sla.csv",
}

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
        history.append([s["id"], s["created_at"], s["owner"], s["score"], s["total_checks"], s["failed_checks"],
                        "; ".join(s["excluded_repos"] or [])])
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
        to_csv(["scan_id", "scanned_at", "owner", "score", "total_checks", "failed_checks", "excluded_repos"], history),
        to_csv(
            ["scan_id", "scanned_at", "check_id", "title", "severity", "status", "scored", "repos",
             "waived_until", "waived_owner", "waived_reason", "controls", "repos_truncated"],
            failing,
        ),
        len(failing),
        any_repos_truncated,
        unknown_rows,
    )


def _open_alert_rows(alerts: list, now: datetime, sla: dict[str, dict[str, int | None]]) -> list[list[object]]:
    """One row per (kind, repo) with open critical/high alerts; counts and breaches as the burn-down page has them."""
    rows: list[list[object]] = []
    for kind, windows in sla.items():
        of_kind = [a for a in alerts if a.kind == kind]
        # by_repo's own "oldest" prefers a breaching alert (it is a link target), so it can be younger than the oldest.
        opened: dict[str, datetime] = {}
        for a in of_kind:
            opened[a.repo] = min(a.created_at, opened.get(a.repo, a.created_at))
        for r in dependabot_burndown.by_repo(of_kind, now, windows):
            age = max((now - opened[r["repo"]]).total_seconds() / 86400, 0.0)
            rows.append([
                r["repo"], kind, r["open"]["critical"], r["open"]["high"], round(age, 1), r["breaches"],
                windows["critical"], windows["high"],
            ])
    return rows


def build_bundle(
    db: Session,
    *,
    org_login: str,
    tenant_id: int,
    generated_by: str,
    since: datetime | None,
    until: datetime | None,
    scoring_policy: dict,
) -> tuple[bytes, dict, str]:
    """The zip bytes, the manifest dict and the SHA-256 of manifest.json as written. `until` is an inclusive
    end-of-day instant; `scoring_policy` is the org's current one, recorded in the manifest as given. The caller must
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
    contents["scan_history.csv"] = history_csv
    contents["failed_checks.csv"] = failed_csv
    files["scan_history.csv"] = {"rows": len(scans), "truncated": scans_truncated}
    files["failed_checks.csv"] = {
        "rows": failing_rows,
        "truncated": scans_truncated or repos_truncated,
        "repos_truncated": repos_truncated,
        "repos_truncation_unknown_rows": unknown_rows,
    }

    mapping_rows = [
        [cid, control_mapping.framework_name(r["framework"]), r["id"], r["name"], _SUPPORTING_FILES.get(cid, "")]
        for cid in control_mapping.CHECK_CONTROLS
        for r in control_mapping.controls_for(cid)
    ]
    contents["control_mapping.csv"] = to_csv(
        ["check_id", "framework", "control_id", "control_name", "supporting_file"], mapping_rows
    )
    files["control_mapping.csv"] = {"rows": len(mapping_rows), "truncated": False}

    # The alert table keeps the current state only, so like the roster this ignores the date range.
    sla = dependabot_burndown.sla_by_kind()
    alerts = (
        db.query(SecurityAlert.repo, SecurityAlert.number, SecurityAlert.kind, SecurityAlert.state,
                 SecurityAlert.severity, SecurityAlert.created_at)
        .filter(
            SecurityAlert.tenant_id == tenant_id,
            SecurityAlert.kind.in_(dependabot_burndown.KINDS),
            SecurityAlert.state == "open",
            SecurityAlert.severity.in_(tuple(dependabot_burndown.SLA_DEFAULTS)),
        )
        .all()
    )
    alert_rows = _open_alert_rows(alerts, now, sla)
    alerts_truncated = len(alert_rows) > ALERT_REPO_LIMIT
    alert_rows = alert_rows[:ALERT_REPO_LIMIT]
    contents["open_alerts_sla.csv"] = to_csv(
        ["repo", "kind", "open_critical", "open_high", "oldest_open_age_days", "sla_breaches",
         "sla_critical_days", "sla_high_days"],
        alert_rows,
    )
    files["open_alerts_sla.csv"] = {"rows": len(alert_rows), "truncated": alerts_truncated}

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

    access, access_truncated = access_review.access_rows(db, tenant_id, limit=ROSTER_LIMIT)
    contents["clevis_access.csv"] = to_csv(access_review.COLUMNS, access)
    files["clevis_access.csv"] = {"rows": len(access), "truncated": access_truncated}

    # The register is the current state, revoked waivers included, so the date range does not apply and nothing
    # is truncated.
    waivers = waiver_repo.list_for_tenant(db, tenant_id)
    contents["waivers.csv"] = to_csv(
        ["check_id", "repos", "reason", "owner", "created_by", "created_at", "expires_at", "status", "revoked_by", "revoked_at"],
        [
            [
                w.check_id, "; ".join(w.repos) if w.repos else "whole organization", w.reason, w.owner,
                w.created_by, _iso(w.created_at), _iso(w.expires_at),
                "revoked" if w.revoked_at else "active" if w.expires_at > now else "expired",
                w.revoked_by or "", _iso(w.revoked_at) if w.revoked_at else "",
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
        "clear counterpart are not listed. supporting_file names a file here with more evidence for the same control.",
        "open_alerts_sla.csv is a snapshot at generated_at, regardless of the date range, of the open critical and high "
        "Dependabot and code scanning alerts Clevis has stored (GitHub webhooks plus a periodic sync). A repository that "
        "is not listed has no such alert on record, which is not proof that it has none on GitHub. Ages count from when "
        "GitHub opened the alert; alert_sla_days holds the windows, in days, that breaches were measured against.",
        "members.csv and outside_collaborators.csv are Clevis's ingested copy (GitHub webhooks plus the "
        "membership reconciliation poll), not a live GitHub read; see roster_last_synced_at.",
        "two_factor_enabled is empty when the reconciliation poll has not read it yet (unknown, not off).",
        "clevis_access.csv lists who can open the organization in Clevis as of generated_at, regardless of the date "
        "range; members.csv is the GitHub roster. last_sign_in is the newest session still on record: "
        "sessions are dropped on sign-out, revocation and expiry, so it can be earlier than the real last sign-in, or "
        "empty; two_factor is the GitHub status and is empty when unknown.",
        "waivers.csv is the register as of generated_at, regardless of the date range, revoked waivers included "
        "(status, revoked_by, revoked_at). Waivers revoked before Clevis kept them were deleted and appear only as "
        "waiver.revoke rows in the audit log.",
        "scoring_policy is the org's policy at generated_at, not necessarily the one each scan in scan_history.csv ran "
        "under. A null target_score means the org has set none.",
        "audit_log.csv lists the rows that existed when this export was generated; the export itself is "
        "recorded as an evidence.export row afterwards.",
        "To check that the bundle was not edited after export, first compare the SHA-256 of manifest.json with "
        "manifest_sha256 in the evidence.export audit row in Clevis, then compare the SHA-256 of every CSV with its "
        "entry under sha256 here. SHA256SUMS is only a quick check for accidental corruption: someone who edits a "
        "CSV can edit that file to match.",
    ]
    if unclassified:
        notes.append(
            f"{unclassified} collaborator grant(s) are not yet classified as outside or member and are not listed."
        )
    encoded = {name: text.encode("utf-8") for name, text in contents.items()}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in encoded.items()}
    manifest = {
        "generated_at": now.isoformat(),
        "generated_by": generated_by,
        "org": org_login,
        "range": {"since": _iso(since) or None, "until": _iso(until) or None},
        "clevis_version": VERSION,
        "scoring_policy": scoring_policy,
        "roster_last_synced_at": _iso(cursor.last_synced_at) if cursor and cursor.last_synced_at else None,
        "alert_sla_days": sla,
        "truncated": any(f["truncated"] for f in files.values()),
        "files": files,
        "sha256": hashes,
        "notes": notes,
    }

    manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    sums = "".join(f"{digest}  {name}\n" for name, digest in {"manifest.json": manifest_sha256, **hashes}.items())

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", manifest_bytes)
        z.writestr("SHA256SUMS", sums)
        for name, data in encoded.items():
            z.writestr(name, data)
    return buf.getvalue(), manifest, manifest_sha256
