"""A check that errors every scan must not switch score-drop alerting off (#2146)."""

from unittest.mock import patch

from src.repositories import org_repo
from src.services.scan_service import persist_scan_and_alert


def _scan(x="error", y="pass", z="pass"):
    checks = [{"id": i, "status": s, "scored": True} for i, s in (("x", x), ("y", y), ("z", z))]
    failed = sum(s in ("fail", "error") for s in (x, y, z))
    score = 100 - -(-failed * 100 // 3)
    return {"owner": "errs", "score": score, "total_checks": 3, "failed_checks": failed, "repo_count": 1, "checks": checks}


def _alerts(db, *scans):
    org = org_repo.get_or_create(db, github_login="errs")
    with patch("src.services.scan_service.notifications.notify_score_drop") as notify:
        for scan in scans:
            persist_scan_and_alert(db, org, scan, org.tenant_id)
    return [call.args[3:5] for call in notify.call_args_list if call.args[3] > call.args[4]]


def test_a_permanently_errored_check_does_not_hide_a_real_drop(db):
    assert _alerts(db, _scan(), _scan(), _scan(y="fail", z="fail"), _scan(y="fail", z="fail")) == [(100, 0)]


def test_a_check_that_newly_errors_does_not_alert(db):
    assert _alerts(db, _scan(x="pass"), _scan(x="error")) == []


def test_a_drop_right_after_a_transient_error_is_still_reported_once(db):
    assert _alerts(db, _scan(x="pass"), _scan(x="pass", y="error"), _scan(x="pass", y="fail"), _scan(x="pass", y="fail")) == [(100, 66)]
