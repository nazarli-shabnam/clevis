"""Each stored scan keeps the repositories it left out (#2148)."""

from src.repositories import org_repo, scan_results_repo
from src.services import evidence_bundle
from src.services.scan_service import persist_scan


def _result(**extra):
    checks = [{"id": "a", "status": "pass", "scored": True}]
    return {"owner": "excl", "score": 100, "total_checks": 1, "failed_checks": 0, "repo_count": 1, "checks": checks, **extra}


def test_stored_scans_return_and_export_their_excluded_repos(db):
    org = org_repo.get_or_create(db, github_login="excl")
    persist_scan(db, _result(), tenant_id=org.tenant_id)  # like a row from before the column: unknown
    persist_scan(db, _result(excluded_repos=["sandbox-1", "sandbox-2"]), tenant_id=org.tenant_id)

    assert scan_results_repo.latest_for_org(db, "excl", org.tenant_id)["excluded_repos"] == ["sandbox-1", "sandbox-2"]
    rows = scan_results_repo.list_for_export(db, "excl", org_tenant_id=org.tenant_id)
    assert [r["excluded_repos"] for r in rows] == [["sandbox-1", "sandbox-2"], None]

    history = evidence_bundle._scan_files(rows)[0].splitlines()
    assert history[0].endswith("excluded_repos")
    assert "sandbox-1; sandbox-2" in history[1]
