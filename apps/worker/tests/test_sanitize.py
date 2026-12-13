from cryptography.fernet import InvalidToken

from _sanitize import sanitize_error


def test_an_exception_without_a_message_still_gives_a_reason():
    # str(InvalidToken()) is '', which the UI showed as a failure with no reason (#1390).
    assert sanitize_error(InvalidToken()) == "InvalidToken"


def test_a_message_is_kept_and_redacted():
    assert sanitize_error(ValueError("bad Bearer abc123")) == "bad [redacted]"
