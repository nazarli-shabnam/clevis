"""Unbounded request strings are refused at parsing (#1685)."""

import pytest
from pydantic import ValidationError

from src.routers.auth import (
    ChangeEmailRequest,
    ChangePasswordRequest,
    DeleteAccountRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    SetupRequest,
    VerifyEmailRequest,
)
from src.routers.tokens import UpsertTokenRequest

_HUGE = "x" * 1025


@pytest.mark.parametrize(
    "model, fields",
    [
        (SetupRequest, {"email": "a@b.com", "password": _HUGE}),
        (RegisterRequest, {"email": "a@b.com", "password": _HUGE}),
        (LoginRequest, {"email": "a@b.com", "password": _HUGE}),
        (ResetPasswordRequest, {"token": "t", "password": _HUGE}),
        (ChangePasswordRequest, {"current_password": _HUGE, "new_password": "supersecret1234"}),
        (ChangePasswordRequest, {"current_password": "supersecret1234", "new_password": _HUGE}),
        (ChangeEmailRequest, {"new_email": "a@b.com", "password": _HUGE}),
        (DeleteAccountRequest, {"confirm_email": "a@b.com", "password": _HUGE}),
        (DeleteAccountRequest, {"confirm_email": "a" * 321}),
        (VerifyEmailRequest, {"token": "t" * 2001, "password": "supersecret1234"}),
        (VerifyEmailRequest, {"token": "t", "password": _HUGE}),
        (UpsertTokenRequest, {"token": "ghp_x", "label": "l" * 201}),
        (UpsertTokenRequest, {"token": "g" * 1001}),
    ],
)
def test_oversized_fields_are_refused(model, fields):
    with pytest.raises(ValidationError):
        model(**fields)


def test_a_long_but_bounded_login_password_still_parses():
    # Over bcrypt's 72 bytes is the handler's call (a wrong password, same timing), not a parse error.
    assert LoginRequest(email="a@b.com", password="x" * 200).password == "x" * 200


def test_an_ordinary_saved_token_request_parses():
    body = UpsertTokenRequest(token="ghp_" + "a" * 36, label="acme")
    assert body.token.get_secret_value() == "ghp_" + "a" * 36 and body.label == "acme"
