from cryptography.fernet import InvalidToken

from _sanitize import sanitize_error


def test_an_exception_without_a_message_still_gives_a_reason():
    # str(InvalidToken()) is '', which the UI showed as a failure with no reason (#1390).
    assert sanitize_error(InvalidToken()) == "InvalidToken"


def test_a_message_is_kept_and_redacted():
    assert sanitize_error(ValueError("bad Bearer abc123")) == "bad [redacted]"


def test_a_validation_error_does_not_echo_the_payload_or_the_encrypted_token():
    from pydantic import BaseModel, ValidationError

    class Payload(BaseModel):
        token: str
        tenant_id: int

    ciphertext = "v2:gAAAAABn" + "x" * 80 + "ciphertext1234567890=="
    try:
        Payload.model_validate({"token": ciphertext})
    except ValidationError as error:
        text = sanitize_error(error)
    assert "tenant_id: Field required" in text
    assert "gAAAA" not in text and "ciphertext1234567890" not in text and "input_value" not in text


def test_a_fernet_ciphertext_in_any_error_text_is_redacted():
    assert sanitize_error(ValueError("bad v2:" + "gAAAAABn" + "x" * 30 + "==")) == "bad [redacted]"
