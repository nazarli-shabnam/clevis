"""failing_since: dating the current failing streak from stored scans, newest first."""

from datetime import datetime, timedelta, timezone

from src.services.scan_service import failing_since

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _h(*statuses):
    """Scans newest first; entry i is i days before T0. A status of None means the check is absent."""
    return [(T0 - timedelta(days=i), {} if s is None else {"x": {"status": s}}) for i, s in enumerate(statuses)]


def test_streak_starts_at_the_oldest_scan_of_the_unbroken_run():
    assert failing_since(_h("fail", "fail", "pass", "fail"), "x") == (T0 - timedelta(days=1), False)


def test_errored_and_absent_scans_do_not_break_the_streak():
    assert failing_since(_h("fail", "error", None, "fail", "pass"), "x") == (T0 - timedelta(days=3), False)


def test_a_waiver_or_not_applicable_ends_the_streak():
    waived = [(T0, {"x": {"status": "fail"}}), (T0 - timedelta(days=1), {"x": {"status": "fail", "waived": {"until": "x"}}})]
    assert failing_since(waived, "x") == (T0, False)
    assert failing_since(_h("fail", "not_applicable", "fail"), "x") == (T0, False)


def test_a_streak_reaching_the_oldest_scan_is_flagged_as_capped():
    assert failing_since(_h("fail", "fail"), "x") == (T0 - timedelta(days=1), True)


def test_a_check_that_never_failed_has_no_start():
    assert failing_since(_h("pass", "pass"), "x") == (None, False)
