"""#1384: a scan whose scored checks all errored is never stored, whichever route ran it."""

from contextlib import nullcontext
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.db import Job, ScanResult, User
from src.main import _scan_all_errored_handler
from src.repositories import org_repo
from src.services import api_job_runner
from src.services.analytics_service import get_overview
from src.services.scan_service import ScanAllErrored, persist_scan, persist_scan_and_alert


def _result(statuses):
    checks = [{"id": f"c{i}", "title": "C", "status": s, "value": {}, "scored": True} for i, s in enumerate(statuses)]
    failed = sum(s in ("fail", "error") for s in statuses)
    return {"owner": "acme", "score": 0, "total_checks": len(checks), "failed_checks": failed, "checks": checks}


def test_persist_scan_and_alert_refuses_an_all_errored_scan(db):
    org = org_repo.get_or_create(db, github_login="acme-errored")
    before = db.query(ScanResult).count()
    with pytest.raises(ScanAllErrored):
        persist_scan_and_alert(db, org, _result(["error", "error"]), org.tenant_id)
    assert db.query(ScanResult).count() == before


def test_persist_scan_refuses_an_all_errored_scan_for_a_personal_owner(db):
    before = db.query(ScanResult).count()
    with pytest.raises(ScanAllErrored):
        persist_scan(db, _result(["error"]), tenant_id=None)
    assert db.query(ScanResult).count() == before


def test_a_scan_with_one_real_result_is_still_stored(db):
    org = org_repo.get_or_create(db, github_login="acme-mixed")
    persist_scan_and_alert(db, org, _result(["error", "fail"]), org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).count() == 1


def test_the_app_answers_502_with_a_reason_for_an_all_errored_scan():
    app = FastAPI()
    app.add_exception_handler(ScanAllErrored, _scan_all_errored_handler)

    @app.post("/scan")
    def scan():
        raise ScanAllErrored("all 2 scored checks errored")

    resp = TestClient(app).post("/scan")
    assert resp.status_code == 502 and "not stored" in resp.json()["detail"]


@pytest.mark.parametrize("score_hygiene", [False, True])
def test_a_scan_whose_repository_list_failed_is_not_stored_although_some_checks_passed(db, score_hygiene):
    """#2201: org MFA and the stored-identity checks succeed without the list, so not every check errors."""
    org = org_repo.get_or_create(db, github_login="acme-unlisted")
    identity = {"members": [{"login": "a", "two_factor_enabled": True}], "collaborators": []}
    with (
        patch("checks.runner._get_all_pages", side_effect=RuntimeError("timeout")),
        patch("checks.github_checks._get", return_value={"two_factor_requirement_enabled": True}),
    ):
        result = get_overview("acme-unlisted", "tok", score_hygiene=score_hygiene, stored_identity=identity)
    assert any(c["status"] == "pass" and c["scored"] for c in result["checks"])

    with pytest.raises(ScanAllErrored):
        persist_scan_and_alert(db, org, result, org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).count() == 0


def test_an_async_scan_job_reports_why_the_scan_was_refused(db):
    """The UI scans through ?async=1, where the app's 502 handler never runs."""
    user = User(email="refused-job@test.local", name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    job = Job(job_type=api_job_runner.JOB_TYPE_ANALYTICS, payload="{}", status="running")
    db.add(job)
    db.commit()

    def work(_session):
        raise ScanAllErrored("could not list the repositories")

    with patch.object(api_job_runner, "_open_session", lambda: nullcontext(db)):
        api_job_runner._run(job.id, None, user.id, work, lambda: None)

    db.refresh(job)
    assert (job.status, job.result) == ("failed", ScanAllErrored.detail)


_REPOS = [
    {"name": name, "default_branch": "main", "security_and_analysis": {"secret_scanning": {"status": "enabled"}}}
    for name in ("one", "two")
]


def _scan_reading(readable: set[str], failure: Exception):
    """A scan whose repository listing works, where only the repos in `readable` can then be read."""

    def check(url: str) -> None:
        if "/repos/acme/" in url and url.split("/repos/acme/")[1].split("/")[0] not in readable:
            raise failure

    def get(url, token):
        check(url)
        return {"two_factor_requirement_enabled": True, "protected": True, "allow_force_pushes": {"enabled": False}}

    def get_all(base_url, path, token, items_key=None):
        check(path)
        return []

    with (
        patch("checks.runner._get_all_pages", return_value=_REPOS),
        patch("checks.github_checks._get", side_effect=get),
        patch("checks.github_checks._get_all_pages", side_effect=get_all),
    ):
        return get_overview("acme", "tok", score_hygiene=False)


def _refused(status: int = 403) -> Exception:
    request = httpx.Request("GET", "https://api.github.com")
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status, request=request))


@pytest.mark.parametrize(
    "failure", [_refused(), _refused(404), httpx.ConnectError("down")], ids=["403", "404", "network"]
)
def test_a_scan_that_listed_repositories_but_could_read_none_is_not_stored(db, failure):
    """#2201: org MFA and secret scanning need no per-repository read, so not every check errors."""
    org = org_repo.get_or_create(db, github_login="acme-unreadable")
    result = _scan_reading(set(), failure)
    assert any(c["status"] == "pass" and c["scored"] for c in result["checks"])

    with pytest.raises(ScanAllErrored):
        persist_scan_and_alert(db, org, result, org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).count() == 0


def test_a_scan_that_could_read_some_repositories_is_stored(db):
    org = org_repo.get_or_create(db, github_login="acme-partly-read")
    persist_scan_and_alert(db, org, _scan_reading({"one"}, _refused()), org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).count() == 1


def test_a_scan_of_empty_repositories_is_stored(db):
    """An empty repository answers 404 for its branch and for code scanning, but its alert list is readable."""
    org = org_repo.get_or_create(db, github_login="acme-empty")

    def get(url, token):
        if "/repos/" in url:
            raise _refused(404)
        return {"two_factor_requirement_enabled": True}

    def get_all(base_url, path, token, items_key=None):
        if "code-scanning" in path or "/rules/" in path:
            raise _refused(404)
        return []

    with (
        patch("checks.runner._get_all_pages", return_value=_REPOS),
        patch("checks.github_checks._get", side_effect=get),
        patch("checks.github_checks._get_all_pages", side_effect=get_all),
    ):
        result = get_overview("acme", "tok", score_hygiene=False)

    persist_scan_and_alert(db, org, result, org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).count() == 1


def test_one_network_error_does_not_discard_the_repositories_already_read(db):
    org = org_repo.get_or_create(db, github_login="acme-blip")

    def get(url, token):
        if "/repos/" in url:
            raise _refused()
        return {"two_factor_requirement_enabled": True}

    def get_all(base_url, path, token, items_key=None):
        if "/two/" in path:
            raise httpx.ConnectError("blip")
        return []

    with (
        patch("checks.runner._get_all_pages", return_value=_REPOS),
        patch("checks.github_checks._get", side_effect=get),
        patch("checks.github_checks._get_all_pages", side_effect=get_all),
    ):
        result = get_overview("acme", "tok", score_hygiene=False)

    persist_scan_and_alert(db, org, result, org.tenant_id)
    assert db.query(ScanResult).filter(ScanResult.tenant_id == org.tenant_id).count() == 1
