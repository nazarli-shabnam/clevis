"""Compliance evidence bundle: contents, range, tenant scoping, caps, formula defence, audit."""

import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import tenant_write, AuditLog, OrgMember, RepoCollaborator, ScanResult, SecurityAlert, User, get_db, set_session_tenant
from src.repositories import audit_repo, org_membership_repo, org_repo, scan_results_repo
from src.routers.evidence import router
from src.services import evidence_bundle

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def world(db):
    users = {}
    for name in ("admin", "member"):
        u = User(email=f"ev-{name}@e.com", name=None, password_hash=None, is_workspace_admin=False)
        db.add(u)
        users[name] = u
    db.commit()
    for u in users.values():
        db.refresh(u)
    acme = org_repo.get_or_create(db, github_login="acme-ev")
    other = org_repo.get_or_create(db, github_login="globex-ev")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["admin"].id, role="admin")
    org_membership_repo.get_or_create(db, org_id=acme.id, user_id=users["member"].id, role="member")
    return {"users": users, "acme": acme, "other": other}


def _client(db, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=user.id, email=user.email, name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def _scan(db, org, score, *, age_days=1, checks=None, owner=None):
    checks = checks or [
        {"id": "repository_license_present", "title": "License", "severity": "low", "status": "pass", "scored": True, "value": {}},
        {"id": "repository_default_branch_protection_enabled", "title": "Branch protection", "severity": "high",
         "status": "fail", "scored": True, "value": {"repos": ["api", "web"]}},
    ]
    scan_results_repo.insert(
        db, owner=owner or org.github_login, score=score, total_checks=len(checks), failed_checks=1,
        checks=checks, tenant_id=org.tenant_id,
    )
    row = db.query(ScanResult).order_by(ScanResult.id.desc()).first()
    row.created_at = NOW - timedelta(days=age_days)
    db.commit()


def _bundle(resp):
    z = zipfile.ZipFile(io.BytesIO(resp.content))
    return z, json.loads(z.read("manifest.json"))


def _rows(z, name):
    return list(csv.DictReader(io.StringIO(z.read(name).decode())))


def test_admin_downloads_a_zip_with_every_section_and_a_manifest(db, world):
    acme = world["acme"]
    _scan(db, acme, 90, age_days=3)
    _scan(db, acme, 50, age_days=1)
    db.add(OrgMember(tenant_id=acme.tenant_id, login="alice", avatar_url="", role="admin", added_at=NOW, two_factor_enabled=True))
    db.add(OrgMember(tenant_id=acme.tenant_id, login="bob", avatar_url="", role="member", added_at=NOW, two_factor_enabled=None))
    db.add(RepoCollaborator(tenant_id=acme.tenant_id, repo="acme-ev/api", login="contractor", permission="push",
                            is_outside_collaborator=True, granted_at=NOW))
    db.add(RepoCollaborator(tenant_id=acme.tenant_id, repo="acme-ev/api", login="alice", permission="admin",
                            is_outside_collaborator=False, granted_at=NOW))
    db.commit()
    audit_repo.write(db, actor="x@e.com", action="token.created", target="acme-ev", payload={"a": 1}, tenant_id=acme.tenant_id)

    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    assert resp.status_code == 200 and resp.headers["content-type"] == "application/zip"
    assert resp.headers["cache-control"] == "no-store" and resp.headers["x-evidence-truncated"] == "false"
    assert "clevis-evidence-acme-ev-" in resp.headers["content-disposition"]
    z, manifest = _bundle(resp)
    assert sorted(z.namelist()) == [
        "SHA256SUMS", "audit_log.csv", "clevis_access.csv", "control_mapping.csv", "failed_checks.csv", "manifest.json",
        "members.csv", "open_alerts_sla.csv", "outside_collaborators.csv", "scan_history.csv", "waivers.csv",
    ]
    assert manifest["org"] == "acme-ev" and manifest["generated_by"] == "ev-admin@e.com"
    assert manifest["clevis_version"] and manifest["truncated"] is False
    assert manifest["files"]["scan_history.csv"] == {"rows": 2, "truncated": False}

    assert [r["score"] for r in _rows(z, "scan_history.csv")] == ["50", "90"]  # newest first
    failed = _rows(z, "failed_checks.csv")
    assert {(r["check_id"], r["repos"]) for r in failed} == {("repository_default_branch_protection_enabled", "api; web")}
    assert {r["controls"] for r in failed} == {"SOC 2 CC8.1; CIS Controls 16.1; ISO/IEC 27001 A.8.32; ISO/IEC 27001 A.8.4"}
    mapping = _rows(z, "control_mapping.csv")
    assert {"check_id": "repository_secret_scanning_enabled", "framework": "ISO/IEC 27001", "control_id": "A.5.17",
            "control_name": "Authentication information", "supporting_file": ""} in mapping
    assert {r["check_id"] for r in mapping if r["supporting_file"] == "open_alerts_sla.csv"} == {
        "repository_dependabot_alerts_clear", "repository_code_scanning_alerts_clear",
    }
    assert not [r for r in mapping if r["check_id"] == "repository_license_present"]  # unmapped checks are not listed
    assert manifest["files"]["control_mapping.csv"] == {"rows": len(mapping), "truncated": False} and mapping
    members = {r["login"]: r for r in _rows(z, "members.csv")}
    assert members["alice"]["two_factor_enabled"] == "true" and members["bob"]["two_factor_enabled"] == ""
    assert [r["login"] for r in _rows(z, "outside_collaborators.csv")] == ["contractor"]
    assert any(r["action"] == "token.created" for r in _rows(z, "audit_log.csv"))
    assert manifest["files"]["waivers.csv"] == {"rows": 0, "truncated": False}


def test_waiver_register_lists_every_waiver_even_ones_masking_nothing_or_expired_and_ignores_the_range(db, world):
    from src.core.db import CheckWaiver, set_session_tenant

    acme, other = world["acme"], world["other"]

    def waiver(tenant, check, *, repos, expires, owner="platform", reason="legacy"):
        set_session_tenant(db, tenant.tenant_id)  # RLS: a row is only insertable under its own tenant
        db.add(CheckWaiver(tenant_id=tenant.tenant_id, check_id=check, repos=repos, reason=reason, owner=owner,
                           expires_at=expires, created_by="ev-admin@e.com"))
        db.flush()

    waiver(acme, "repository_license_present", repos=None, expires=NOW + timedelta(days=10))  # masks no failing check
    waiver(acme, "repository_secret_scanning_enabled", repos=["api", "web"], expires=NOW - timedelta(days=2), reason="=cmd|' /C calc'!A0")
    waiver(other, "repository_license_present", repos=None, expires=NOW + timedelta(days=5))  # another org's
    set_session_tenant(db, acme.tenant_id)
    db.add(CheckWaiver(tenant_id=acme.tenant_id, check_id="organization_members_mfa_required", reason="r", owner="o",
                       expires_at=NOW + timedelta(days=5), created_by="ev-admin@e.com", revoked_at=NOW,
                       revoked_by="other-admin@e.com"))
    db.flush()
    db.commit()

    # A range that excludes everything must not hide the register: it is the state as of the export.
    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence?since=2001-01-01&until=2001-01-02")
    z, manifest = _bundle(resp)

    rows = {r["check_id"]: r for r in _rows(z, "waivers.csv")}
    assert set(rows) == {"repository_license_present", "repository_secret_scanning_enabled",
                         "organization_members_mfa_required"}
    revoked = rows["organization_members_mfa_required"]
    assert (revoked["status"], revoked["revoked_by"]) == ("revoked", "other-admin@e.com") and revoked["revoked_at"]
    assert rows["repository_license_present"]["status"] == "active"
    assert rows["repository_license_present"]["repos"] == "whole organization"
    assert rows["repository_secret_scanning_enabled"]["status"] == "expired"
    assert rows["repository_secret_scanning_enabled"]["repos"] == "api; web"
    assert rows["repository_secret_scanning_enabled"]["reason"].startswith("'=")  # formula defence applies here too
    assert manifest["files"]["waivers.csv"] == {"rows": 3, "truncated": False}


def test_range_limits_scans_and_audit_rows(db, world):
    acme = world["acme"]
    _scan(db, acme, 90, age_days=30)
    _scan(db, acme, 50, age_days=2)
    since = (NOW - timedelta(days=5)).date().isoformat()
    until = (NOW - timedelta(days=1)).date()
    acme_tenant = acme.tenant_id

    def audit_at(action, when):
        with tenant_write(db, acme_tenant):  # dated at insert: the API role cannot update an audit row
            db.add(AuditLog(actor="x@e.com", action=action, target="acme-ev", payload="{}", tenant_id=acme_tenant, created_at=when))
            db.commit()

    start = datetime.combine(until, datetime.min.time(), tzinfo=timezone.utc)
    audit_at("t.before_since", NOW - timedelta(days=10))
    audit_at("t.inside", NOW - timedelta(days=3))
    audit_at("t.last_instant_of_until_day", start + timedelta(hours=23, minutes=59, seconds=59, microseconds=999999))
    audit_at("t.after_until", start + timedelta(days=1))

    resp = _client(db, world["users"]["admin"]).get(f"/orgs/acme-ev/evidence?since={since}&until={until.isoformat()}")
    z, manifest = _bundle(resp)
    assert [r["score"] for r in _rows(z, "scan_history.csv")] == ["50"]
    assert manifest["range"]["since"].startswith(since)
    in_range = {r["action"] for r in _rows(z, "audit_log.csv") if r["action"].startswith("t.")}
    assert in_range == {"t.inside", "t.last_instant_of_until_day"}  # the upper bound is inclusive
    assert _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence?since=2026-02-01&until=2026-01-01").status_code == 422


def test_an_until_at_the_largest_date_does_not_overflow(db, world):
    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence?until=9999-12-31")
    assert resp.status_code == 200


def test_it_contains_only_this_orgs_data(db, world):
    _scan(db, world["acme"], 90)
    _scan(db, world["other"], 12)
    db.add(OrgMember(tenant_id=world["other"].tenant_id, login="stranger", avatar_url="", role="member", added_at=NOW))
    db.commit()
    audit_repo.write(db, actor="y@e.com", action="other.secret", target="globex-ev", payload={}, tenant_id=world["other"].tenant_id)
    z, _ = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    blob = b"".join(z.read(n) for n in z.namelist())
    assert b"stranger" not in blob and b"other.secret" not in blob
    assert [r["score"] for r in _rows(z, "scan_history.csv")] == ["90"]


def test_the_access_list_matches_the_members_export_and_holds_only_this_orgs_people(db, world):
    from src.routers.org_memberships import router as members_router

    admin, member = world["users"]["admin"], world["users"]["member"]
    member.name = "=HYPERLINK(1)"
    stranger = User(email="ev-stranger@e.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(stranger)
    db.commit()
    org_membership_repo.get_or_create(db, org_id=world["other"].id, user_id=stranger.id, role="admin")

    client = _client(db, admin)
    client.app.include_router(members_router)
    z, manifest = _bundle(client.get("/orgs/acme-ev/evidence"))
    rows = {r["email"]: r for r in _rows(z, "clevis_access.csv")}
    assert {email: r["role"] for email, r in rows.items()} == {"ev-admin@e.com": "admin", "ev-member@e.com": "member"}
    assert rows["ev-member@e.com"]["name"] == "'=HYPERLINK(1)"
    assert manifest["files"]["clevis_access.csv"] == {"rows": 2, "truncated": False}
    assert z.read("clevis_access.csv") == client.get("/orgs/acme-ev/members/export.csv").content


def test_the_manifest_records_the_defaults_of_an_org_that_set_no_scoring_policy(db, world):
    _, manifest = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    assert manifest["scoring_policy"] == {"excluded_repos": [], "score_hygiene_checks": False, "target_score": None}
    assert any(n.startswith("scoring_policy is the org's policy at generated_at") for n in manifest["notes"])


def test_the_manifest_records_the_scoring_policy_the_org_set(db, world):
    acme = world["acme"]
    set_session_tenant(db, acme.tenant_id)  # RLS: an org row is only updatable under its own tenant
    acme.scoring_excluded_repos = ["sandbox-*", "docs"]
    acme.score_hygiene_checks = True
    acme.target_score = 85
    db.commit()
    _, manifest = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    assert manifest["scoring_policy"] == {
        "excluded_repos": ["sandbox-*", "docs"], "score_hygiene_checks": True, "target_score": 85,
    }


def test_the_scoring_policy_follows_the_instance_hygiene_setting_unless_the_org_overrides_it(db, world, monkeypatch):
    monkeypatch.setattr("src.services.analytics_service.instance_scores_hygiene", lambda: True)
    client = _client(db, world["users"]["admin"])
    _, manifest = _bundle(client.get("/orgs/acme-ev/evidence"))
    assert manifest["scoring_policy"]["score_hygiene_checks"] is True

    world["acme"].score_hygiene_checks = False
    db.commit()
    _, manifest = _bundle(client.get("/orgs/acme-ev/evidence"))
    assert manifest["scoring_policy"]["score_hygiene_checks"] is False


def _alert(db, org, repo, number, *, age_days, kind="dependabot", severity="critical", state="open"):
    db.execute(text(f"SET app.tenant_id = {org.tenant_id}"))
    db.add(SecurityAlert(tenant_id=org.tenant_id, repo=repo, kind=kind, number=number, state=state, severity=severity,
                         created_at=NOW - timedelta(days=age_days), updated_at=NOW))
    db.commit()


def test_open_alerts_are_summarized_per_repo_and_kind_against_their_sla(db, world):
    acme = world["acme"]
    _alert(db, acme, "acme-ev/api", 1, age_days=8)  # past the 7 day critical window
    _alert(db, acme, "acme-ev/api", 2, age_days=20, severity="high")  # older, but inside the 30 day high window
    _alert(db, acme, "acme-ev/api", 3, age_days=40, kind="code_scanning", severity="high")
    _alert(db, acme, "acme-ev/web", 4, age_days=2)
    # None of these count: closed, below high, a kind with no SLA, another org.
    _alert(db, acme, "acme-ev/api", 5, age_days=90, state="fixed")
    _alert(db, acme, "acme-ev/api", 6, age_days=90, severity="medium")
    _alert(db, acme, "acme-ev/api", 7, age_days=90, kind="secret_scanning")
    _alert(db, world["other"], "globex-ev/api", 8, age_days=90)

    # The range is far in the past: the snapshot ignores it.
    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence?since=2020-01-01&until=2020-01-02")
    z, manifest = _bundle(resp)
    assert [list(r.values()) for r in _rows(z, "open_alerts_sla.csv")] == [
        # repo, kind, critical, high, oldest age (the older high alert, not the breaching one), breaches, windows
        ["acme-ev/api", "dependabot", "1", "1", "20.0", "1", "7", "30"],
        ["acme-ev/web", "dependabot", "1", "0", "2.0", "0", "7", "30"],
        ["acme-ev/api", "code_scanning", "0", "1", "40.0", "1", "7", "30"],
    ]
    assert manifest["files"]["open_alerts_sla.csv"] == {"rows": 3, "truncated": False}


def test_the_alert_snapshot_uses_each_kinds_configured_windows_and_records_them_without_alerts(db, world, monkeypatch):
    configured = {"code_scanning_sla_critical_days": "3"}
    monkeypatch.setattr("src.services.dependabot_burndown.get_config", lambda key, default: configured.get(key, default))
    client = _client(db, world["users"]["admin"])
    z, manifest = _bundle(client.get("/orgs/acme-ev/evidence"))
    assert _rows(z, "open_alerts_sla.csv") == []
    assert manifest["alert_sla_days"] == {
        "dependabot": {"critical": 7, "high": 30}, "code_scanning": {"critical": 3, "high": 30},
    }

    _alert(db, world["acme"], "acme-ev/api", 1, age_days=5)
    _alert(db, world["acme"], "acme-ev/api", 1, age_days=5, kind="code_scanning")
    z, _ = _bundle(client.get("/orgs/acme-ev/evidence"))
    assert {r["kind"]: r["sla_breaches"] for r in _rows(z, "open_alerts_sla.csv")} == {"dependabot": "0", "code_scanning": "1"}


def test_the_alert_snapshot_is_capped_and_flagged_truncated(db, world, monkeypatch):
    monkeypatch.setattr(evidence_bundle, "ALERT_REPO_LIMIT", 1)
    _alert(db, world["acme"], "acme-ev/api", 1, age_days=1)
    _alert(db, world["acme"], "acme-ev/web", 2, age_days=1)
    z, manifest = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    assert len(_rows(z, "open_alerts_sla.csv")) == 1 and manifest["truncated"] is True
    assert manifest["files"]["open_alerts_sla.csv"] == {"rows": 1, "truncated": True}


def test_only_org_admins_can_export(db, world):
    assert _client(db, world["users"]["member"]).get("/orgs/acme-ev/evidence").status_code == 403


def test_the_export_is_audited_after_the_slice_is_taken(db, world):
    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    z, _ = _bundle(resp)
    assert not any(r["action"] == "evidence.export" for r in _rows(z, "audit_log.csv"))
    row = db.query(AuditLog).filter(AuditLog.action == "evidence.export").one()
    assert row.actor == "ev-admin@e.com" and row.tenant_id == world["acme"].tenant_id
    assert json.loads(row.payload)["rows"]["scan_history.csv"] == 0


def test_hashes_cover_every_file_and_the_audit_row_pins_the_manifest(db, world):
    acme = world["acme"]
    _scan(db, acme, 50)
    db.add(OrgMember(tenant_id=acme.tenant_id, login="zoë", avatar_url="", role="member", added_at=NOW))
    db.commit()

    z, manifest = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    actual = {n: hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()}

    assert manifest["sha256"] == {n: h for n, h in actual.items() if n.endswith(".csv")}
    assert set(manifest["sha256"]) == set(manifest["files"])
    sums = dict(reversed(line.split("  ", 1)) for line in z.read("SHA256SUMS").decode().splitlines())
    assert sums == {n: h for n, h in actual.items() if n != "SHA256SUMS"}

    row = db.query(AuditLog).filter(AuditLog.action == "evidence.export").one()
    payload = json.loads(row.payload)
    assert payload["manifest_sha256"] == actual["manifest.json"]
    assert row.actor == "ev-admin@e.com" and payload["range"] == manifest["range"]


def test_a_csv_edited_together_with_sha256sums_is_caught_by_the_manifest_hashes(db, world):
    z, manifest = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    files = {n: z.read(n) for n in z.namelist()}
    original = hashlib.sha256(files["members.csv"]).hexdigest()
    files["members.csv"] += b"mallory,admin,true,\r\n"
    forged = hashlib.sha256(files["members.csv"]).hexdigest()
    files["SHA256SUMS"] = files["SHA256SUMS"].replace(original.encode(), forged.encode())

    # SHA256SUMS agrees with the edited CSV, and the untouched manifest still matches the audit row...
    assert f"{forged}  members.csv" in files["SHA256SUMS"].decode().splitlines()
    row = db.query(AuditLog).filter(AuditLog.action == "evidence.export").one()
    assert hashlib.sha256(files["manifest.json"]).hexdigest() == json.loads(row.payload)["manifest_sha256"]
    # ...so only the manifest's own map exposes the edit, and the notes must send auditors there.
    assert manifest["sha256"]["members.csv"] != forged
    note = next(n for n in manifest["notes"] if "manifest_sha256" in n)
    assert "entry under sha256 here" in note and "SHA256SUMS is only a quick check for accidental corruption" in note


def test_spreadsheet_formulas_in_cells_are_defanged(db, world):
    acme = world["acme"]
    audit_repo.write(db, actor="=HYPERLINK(\"http://evil\")", action="@cmd", target="+1+1", payload={}, tenant_id=acme.tenant_id)
    z, _ = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    row = next(r for r in _rows(z, "audit_log.csv") if r["action"].endswith("cmd"))
    assert row["actor"].startswith("'=") and row["action"] == "'@cmd" and row["target"] == "'+1+1"
    assert evidence_bundle.csv_cell("-12.5") == "-12.5"  # plain numbers are left alone
    assert evidence_bundle.csv_cell(True) == "true" and evidence_bundle.csv_cell(None) == ""


def test_lists_are_capped_and_flagged_truncated(db, world, monkeypatch):
    acme = world["acme"]
    monkeypatch.setattr(evidence_bundle, "SCAN_LIMIT", 2)
    monkeypatch.setattr(evidence_bundle, "ROSTER_LIMIT", 1)
    for i in range(3):
        _scan(db, acme, 60 + i, age_days=i + 1)
    for login in ("a", "b"):
        db.add(OrgMember(tenant_id=acme.tenant_id, login=login, avatar_url="", role="member", added_at=NOW))
    db.commit()
    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    z, manifest = _bundle(resp)
    assert resp.headers["x-evidence-truncated"] == "true" and manifest["truncated"] is True
    assert manifest["files"]["scan_history.csv"] == {"rows": 2, "truncated": True}
    assert manifest["files"]["members.csv"] == {"rows": 1, "truncated": True}
    assert manifest["files"]["clevis_access.csv"] == {"rows": 1, "truncated": True}
    assert len(_rows(z, "clevis_access.csv")) == 1
    assert len(_rows(z, "scan_history.csv")) == 2
    assert manifest["files"]["failed_checks.csv"]["truncated"] is True
    assert manifest["files"]["failed_checks.csv"]["repos_truncated"] is False


def test_waived_checks_are_reported_with_their_waiver(db, world):
    waived = {"id": "repository_license_present", "title": "License", "severity": "low", "status": "fail", "scored": False,
              "value": {}, "waived": {"until": "2030-01-01T00:00:00+00:00", "owner": "platform", "reason": "legacy"}}
    _scan(db, world["acme"], 100, checks=[waived])
    z, _ = _bundle(_client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence"))
    row = _rows(z, "failed_checks.csv")[0]
    assert (row["scored"], row["waived_owner"], row["waived_reason"]) == ("false", "platform", "legacy")


def test_evidence_reports_confirmed_and_unknown_repo_truncation(db, world):
    names = [f"repo-{i:02d}" for i in range(25)]

    def check(check_id, value):
        return {"id": check_id, "status": "fail", "scored": True, "value": value}

    checks = [
        check("repository_license_present", {}),
        check("repository_secret_scanning_enabled", {"repos": ["+repo", "web"]}),
        check(
            "repository_default_branch_protection_enabled",
            {"repos": names, "affected_repo_count": 25},
        ),
        check(
            "repository_default_branch_no_force_push",
            {"repos": names[:24], "affected_repo_count": 26},
        ),
        check(
            "repository_code_scanning_alerts_clear",
            {"repos": names, "affected_repo_count": 60},
        ),
        check("repository_dependabot_alerts_clear", {"repos": names, "critical": 60}),
    ]
    _scan(db, world["acme"], 50, checks=checks)

    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    z, manifest = _bundle(resp)
    assert resp.headers["x-evidence-truncated"] == "true"
    assert manifest["truncated"] is True
    assert manifest["files"]["scan_history.csv"] == {"rows": 1, "truncated": False}
    assert manifest["files"]["failed_checks.csv"] == {
        "rows": 6,
        "truncated": True,
        "repos_truncated": True,
        "repos_truncation_unknown_rows": 2,
    }
    assert any(
        "unknown" in note and "repos_truncated" in note for note in manifest["notes"]
    )

    rows = _rows(z, "failed_checks.csv")
    assert list(rows[0]) == [
        "scan_id",
        "scanned_at",
        "check_id",
        "title",
        "severity",
        "status",
        "scored",
        "repos",
        "waived_until",
        "waived_owner",
        "waived_reason",
        "controls",
        "repos_truncated",
    ]
    assert [r["repos_truncated"] for r in rows] == [
        "false",
        "unknown",
        "false",
        "true",
        "true",
        "unknown",
    ]
    complete_list = "; ".join(names)
    assert [r["repos"] for r in rows] == [
        "",
        "'+repo; web",
        complete_list,
        "; ".join(names[:24]),
        complete_list,
        complete_list,
    ]


@pytest.mark.parametrize(
    ("check_id", "counters", "expected"),
    [
        (
            "repository_default_branch_protection_enabled",
            {"checked": 63, "protected": 2, "unknown": 1},
            "unknown",
        ),
        (
            "repository_default_branch_protection_enabled",
            {"checked": 24, "protected": 0, "unknown": 0},
            "unknown",
        ),
        (
            "repository_secret_scanning_enabled",
            {"total": 30, "enabled": 5, "unknown": 10},
            "false",
        ),
        (
            "repository_default_branch_no_force_push",
            {"force_push_allowed": 26},
            "unknown",
        ),
        ("repository_code_scanning_alerts_clear", {"repos_with_alerts": 60}, "unknown"),
        ("repository_dependabot_alerts_clear", {"high": 60}, "unknown"),
    ],
)
def test_evidence_treats_legacy_repo_counts_as_upper_bounds(
    db, world, check_id, counters, expected
):
    names = [f"repo-{i:02d}" for i in range(25)]
    check = {"id": check_id, "status": "fail", "value": {"repos": names, **counters}}
    _scan(db, world["acme"], 50, checks=[check])

    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    z, manifest = _bundle(resp)
    assert _rows(z, "failed_checks.csv")[0]["repos_truncated"] == expected
    assert resp.headers["x-evidence-truncated"] == "false"
    assert manifest["truncated"] is False
    assert manifest["files"]["failed_checks.csv"] == {
        "rows": 1,
        "truncated": False,
        "repos_truncated": False,
        "repos_truncation_unknown_rows": int(expected == "unknown"),
    }


@pytest.mark.parametrize(
    "confirmed", [False, True], ids=["legacy-duplicate", "explicit-omission"]
)
def test_evidence_distinguishes_legacy_duplicates_from_confirmed_omissions(
    db, world, confirmed
):
    names = [f"r{i:02d}" for i in range(25)]
    # The legacy duplicate sits where the cap keeps it, and the counter matches the distinct names,
    # so only the duplicate guard can answer "unknown".
    affected = [*names, "r25"] if confirmed else ["r00", *names[:-1]]
    value = {
        "repos": sorted(affected)[:25],
        "checked": len(set(affected)),
        "protected": 0,
        "unknown": 0,
    }
    if confirmed:
        value["affected_repo_count"] = len(set(affected))
    check = {
        "id": "repository_default_branch_protection_enabled",
        "status": "fail",
        "value": value,
    }
    _scan(db, world["acme"], 50, checks=[check])

    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    z, manifest = _bundle(resp)
    row = _rows(z, "failed_checks.csv")[0]
    assert row["repos"] == "; ".join(value["repos"])
    assert row["repos_truncated"] == ("true" if confirmed else "unknown")
    assert resp.headers["x-evidence-truncated"] == ("true" if confirmed else "false")
    assert manifest["truncated"] is confirmed
    assert manifest["files"]["failed_checks.csv"] == {
        "rows": 1,
        "truncated": confirmed,
        "repos_truncated": confirmed,
        "repos_truncation_unknown_rows": int(not confirmed),
    }


@pytest.mark.parametrize(
    ("repos", "repo_cell", "confirmed"),
    [
        pytest.param(["+repo", "web"], "'+repo; web", False, id="rejected-name"),
        pytest.param(["api", "API"], "api; API", True, id="duplicate-name"),
    ],
)
def test_evidence_distinguishes_rejected_names_from_duplicates(
    db, world, repos, repo_cell, confirmed
):
    check = {
        "id": "repository_default_branch_protection_enabled",
        "status": "fail",
        "value": {"repos": repos, "affected_repo_count": 2},
    }
    _scan(db, world["acme"], 50, checks=[check])

    resp = _client(db, world["users"]["admin"]).get("/orgs/acme-ev/evidence")
    z, manifest = _bundle(resp)
    row = _rows(z, "failed_checks.csv")[0]
    assert row["repos"] == repo_cell
    assert row["repos_truncated"] == ("true" if confirmed else "unknown")
    assert resp.headers["x-evidence-truncated"] == ("true" if confirmed else "false")
    assert manifest["truncated"] is confirmed
    assert manifest["files"]["failed_checks.csv"] == {
        "rows": 1,
        "truncated": confirmed,
        "repos_truncated": confirmed,
        "repos_truncation_unknown_rows": int(not confirmed),
    }


@pytest.mark.parametrize(
    ("check_id", "value", "expected"),
    [
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": 60},
            True,
        ),
        (
            "dependabot_alerts_clear",
            {"repos": ["api", "API"], "affected_repo_count": 2},
            True,
        ),
        (
            "dependabot_alerts_clear",
            {"repos": [None, ""], "affected_repo_count": 25},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": "api", "affected_repo_count": 26},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": None, "affected_repo_count": 26},
            "unknown",
        ),
        ("dependabot_alerts_clear", {"repos": [], "affected_repo_count": 26}, True),
        (
            "dependabot_alerts_clear",
            {"repos": ["api", "API"], "affected_repo_count": 1},
            "unknown",
        ),
        ("dependabot_alerts_clear", {"affected_repo_count": 26}, True),
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": 1},
            False,
        ),
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": 0},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": True},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": -1},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": "26"},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": ["api"], "affected_repo_count": 26.5},
            "unknown",
        ),
        (
            "dependabot_alerts_clear",
            {"repos": [None], "affected_repo_count": 0},
            "unknown",
        ),
        ("dependabot_alerts_clear", {"repos": ["api", "API"]}, "unknown"),
        ("dependabot_alerts_clear", {"high": 5}, "unknown"),
        (
            "code_scanning_alerts_clear",
            {"repos": ["api"], "repos_with_alerts": 26, "total_repos": 25},
            "unknown",
        ),
        (
            "code_scanning_alerts_clear",
            {"repos": ["api"], "repos_with_alerts": 26, "open": 25},
            "unknown",
        ),
        (
            "default_branch_no_force_push",
            {"repos": ["api"], "force_push_allowed": 26, "repos_checked": 25},
            "unknown",
        ),
        (
            "default_branch_no_force_push",
            {"repos": ["api"], "affected_repo_count": 26, "repos_checked": 25},
            "unknown",
        ),
        (
            "default_branch_protection_enabled",
            {"repos": ["api"], "checked": 25, "protected": 25, "unknown": 1},
            "unknown",
        ),
        (
            "default_branch_protection_enabled",
            {"repos": ["api"], "checked": 0, "protected": 1},
            "unknown",
        ),
        (
            "secret_scanning_enabled",
            {"repos": ["api"], "total": 25, "enabled": 0, "affected_repo_count": 26},
            "unknown",
        ),
    ],
)
def test_evidence_repo_truncation_validates_retained_names_and_counters(
    check_id, value, expected
):
    assert evidence_bundle._repos_truncated(f"repository_{check_id}", value) == expected


@pytest.mark.parametrize("missing, expected", [(0, False), (3, "unknown")])
def test_evidence_repo_truncation_for_checks_that_only_count_misses(missing, expected):
    value = {"checked": 5, "missing": missing}
    assert evidence_bundle._repos_truncated("repository_default_branch_ruleset_required", value) == expected


def test_csv_cell_defangs_formula_prefixes_and_leaves_plain_numbers():
    for written in ("=cmd", "+1+1", "@cmd", "\tcmd", "\rcmd"):
        assert evidence_bundle.csv_cell(written) == "'" + written
    # A leading minus is only dangerous when what follows is not a plain number.
    assert evidence_bundle.csv_cell("-12.5") == "-12.5"
    assert evidence_bundle.csv_cell("-3") == "-3"
    assert evidence_bundle.csv_cell("-1+1") == "'-1+1"


def test_to_csv_defangs_the_header_row_too():
    written = evidence_bundle.to_csv(["=check", "+target"], [["=value", "ok"]])

    assert written.splitlines() == ["'=check,'+target", "'=value,ok"]
