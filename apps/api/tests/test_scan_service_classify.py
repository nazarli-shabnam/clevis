"""classify_check_change decides which moves between two scans a reader is shown as a change."""

from src.services.scan_service import classify_check_change


def _check(status: str, waived: bool = False) -> dict:
    return {"status": status, "waived": waived}


def test_a_new_check_that_fails_is_newly_failing():
    assert classify_check_change(None, _check("fail")) == "newly_failing"


def test_a_check_that_keeps_failing_is_still_failing():
    assert classify_check_change(_check("fail"), _check("fail")) == "still_failing"


def test_a_check_that_fails_and_now_passes_is_newly_passing():
    assert classify_check_change(_check("fail"), _check("pass")) == "newly_passing"


def test_an_error_that_now_passes_is_not_a_remediation():
    assert classify_check_change(_check("error"), _check("pass")) is None


def test_a_waived_failing_check_is_left_out_of_the_change_list():
    assert classify_check_change(None, _check("fail", waived=True)) is None
    assert classify_check_change(_check("fail"), _check("fail", waived=True)) is None
