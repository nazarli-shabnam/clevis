import logging

from src.core import key_posture


def test_a_short_key_is_warned_about_not_refused(caplog):
    with caplog.at_level(logging.WARNING, logger="src.core.key_posture"):
        assert key_posture.warn_if_job_secret_key_short("short") is True
    assert "JOB_SECRET_KEY is only 5 characters" in caplog.text


def test_a_long_enough_key_is_silent(caplog):
    with caplog.at_level(logging.WARNING, logger="src.core.key_posture"):
        assert key_posture.warn_if_job_secret_key_short("k" * 32) is False
    assert caplog.text == ""
