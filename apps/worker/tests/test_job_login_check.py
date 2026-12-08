"""A job whose payload names an account other than the org that owns the job's tenant is refused (#1688 item 12),
and a spent GitHub quota that only resets after the job's token expires fails the job now instead of an hour later."""

import json
import time
import uuid
from unittest.mock import MagicMock, patch

import psycopg
import pytest

import worker
from config import plain_db_url, settings
from worker import process_job

_DB_URL = plain_db_url(settings.database_url.get_secret_value())


@pytest.fixture()
def org_tenant():
    """An org (with its tenant) whose GitHub login is 'Acme-<suffix>'; removed afterwards."""
    suffix = uuid.uuid4().hex[:8]
    login = f"Acme-{suffix}"
    conn = psycopg.connect(_DB_URL, autocommit=False)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO orgs (github_login) VALUES (%s) RETURNING id", (login,))
        org_id = cur.fetchone()[0]
        cur.execute("SELECT tenant_id FROM orgs WHERE id = %s", (org_id,))
        tenant_id = cur.fetchone()[0]
        if tenant_id is None:
            cur.execute("INSERT INTO tenants (kind, org_id) VALUES ('org', %s) RETURNING id", (org_id,))
            tenant_id = cur.fetchone()[0]
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")  # orgs is row-level secured: RLS needs the tenant
            cur.execute("UPDATE orgs SET tenant_id = %s WHERE id = %s", (tenant_id, org_id))
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
    conn.commit()
    try:
        yield conn, tenant_id, login
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute("UPDATE orgs SET tenant_id = NULL WHERE id = %s", (org_id,))
            cur.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))
            cur.execute("DELETE FROM orgs WHERE id = %s", (org_id,))
        conn.commit()
        conn.close()


def _run(conn, payload, tenant_id, job_type="github.backfill_repo_events"):
    handler = MagicMock()
    failed = MagicMock()
    with patch.dict("worker.JOB_HANDLERS", {job_type: handler}), patch("worker._mark_failed", failed):
        process_job(conn, 1, job_type, json.dumps(payload), 0, job_tenant_id=tenant_id)
    return handler, failed


def test_a_payload_for_another_account_than_the_jobs_org_is_failed_without_running(org_tenant):
    conn, tenant_id, _login = org_tenant
    handler, failed = _run(conn, {"tenant_id": tenant_id, "account_login": "someone-else"}, tenant_id)
    handler.assert_not_called()
    assert "does not match the job's tenant" in failed.call_args.args[2]


def test_the_reconcile_jobs_org_login_is_checked_too(org_tenant):
    conn, tenant_id, _login = org_tenant
    handler, failed = _run(
        conn, {"tenant_id": tenant_id, "org_login": "someone-else"}, tenant_id, "github.reconcile_org_membership"
    )
    handler.assert_not_called()
    failed.assert_called_once()


def test_the_login_is_compared_case_insensitively_like_github(org_tenant):
    conn, tenant_id, login = org_tenant
    handler, failed = _run(conn, {"tenant_id": tenant_id, "account_login": login.upper()}, tenant_id)
    handler.assert_called_once()
    failed.assert_not_called()


def test_a_personal_tenant_has_no_org_to_compare_against_and_still_runs():
    conn = psycopg.connect(_DB_URL, autocommit=False)
    try:
        handler, failed = _run(conn, {"tenant_id": 2_000_000_000, "account_login": "octocat"}, 2_000_000_000)
    finally:
        conn.close()
    handler.assert_called_once()
    failed.assert_not_called()


def test_a_missing_privilege_skips_the_check_instead_of_failing_the_job():
    """A worker started before the grant of migration 0100 cannot read orgs.github_login: that is "cannot verify"."""
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.execute.side_effect = psycopg.errors.InsufficientPrivilege("denied")
    handler = MagicMock()
    with patch.dict("worker.JOB_HANDLERS", {"github.backfill_repo_events": handler}):
        process_job(
            conn, 1, "github.backfill_repo_events", json.dumps({"tenant_id": 5, "account_login": "acme"}), 0, job_tenant_id=5
        )
    handler.assert_called_once()
    conn.rollback.assert_called()


def _spent_quota_response(resets_in):
    resp = MagicMock()
    resp.status_code = 403
    resp.text = ""
    resp.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + resets_in)}
    return resp


def test_a_quota_that_resets_after_the_token_expires_fails_the_job_now_when_nothing_can_refresh_it():
    conn = MagicMock()
    payload = json.dumps({"token_expires_at": time.time() + 600})
    with patch("worker._mark_failed") as failed, patch("worker._requeue_for_retry") as requeue, patch(
        "worker._refresh_configured", return_value=False
    ):
        assert worker._github_response_is_error(conn, 9, 0, _spent_quota_response(1800), payload) is True
    requeue.assert_not_called()
    assert failed.call_args.args[2] == worker.QUOTA_AFTER_TOKEN_EXPIRY_MESSAGE


def test_a_quota_that_resets_before_the_token_expires_is_still_held():
    conn = MagicMock()
    payload = json.dumps({"token_expires_at": time.time() + 3000})
    with patch("worker._mark_failed") as failed, patch("worker._requeue_for_retry") as requeue:
        assert worker._github_response_is_error(conn, 9, 0, _spent_quota_response(600), payload) is True
    failed.assert_not_called()
    assert requeue.call_args.kwargs["wait_seconds"] is not None


def test_a_pat_job_has_no_expiry_so_the_quota_wait_is_unchanged():
    conn = MagicMock()
    with patch("worker._mark_failed") as failed, patch("worker._requeue_for_retry") as requeue:
        worker._github_response_is_error(conn, 9, 0, _spent_quota_response(1800), json.dumps({}))
    failed.assert_not_called()
    requeue.assert_called_once()


@pytest.mark.parametrize("bad_tenant", ["8", 8.0, True, None, [8]])
def test_a_tenant_id_that_is_present_but_not_a_plain_integer_is_refused(bad_tenant):
    """The handlers' lenient validation would turn "8" or 8.0 into 8 and write under a tenant nobody compared."""
    handler = MagicMock()
    failed = MagicMock()
    with patch.dict("worker.JOB_HANDLERS", {"github.backfill_repo_events": handler}), patch("worker._mark_failed", failed):
        process_job(MagicMock(), 1, "github.backfill_repo_events", json.dumps({"tenant_id": bad_tenant}), 0, job_tenant_id=7)
    handler.assert_not_called()
    assert "tenant_id does not match" in failed.call_args.args[2]


def test_a_payload_with_conflicting_login_fields_is_refused_whichever_one_matches(org_tenant):
    conn, tenant_id, login = org_tenant
    for payload in (
        {"tenant_id": tenant_id, "org_login": login, "account_login": "another-org"},
        {"tenant_id": tenant_id, "org_login": "another-org", "account_login": login},
    ):
        handler, failed = _run(conn, payload, tenant_id, "github.reconcile_org_membership")
        handler.assert_not_called()
        failed.assert_called_once()


def test_each_job_type_is_checked_on_the_login_its_handler_uses(org_tenant):
    conn, tenant_id, login = org_tenant
    # reconcile acts on org_login: a wrong org_login is refused even though no account_login is present...
    handler, failed = _run(conn, {"tenant_id": tenant_id, "org_login": "someone-else"}, tenant_id, "github.reconcile_org_membership")
    handler.assert_not_called()
    # ...and the matching one runs.
    handler, failed = _run(conn, {"tenant_id": tenant_id, "org_login": login}, tenant_id, "github.reconcile_org_membership")
    handler.assert_called_once()


def test_the_quota_failure_message_is_one_the_sweeps_do_not_treat_as_a_blocking_failure():
    """api/services/sweep_lock.py's has_blocking_job ignores a failure whose result starts with this prefix."""
    assert worker.QUOTA_AFTER_TOKEN_EXPIRY_MESSAGE.startswith("installation token expired")
    assert worker.TOKEN_EXPIRED_MESSAGE.startswith("installation token expired")
