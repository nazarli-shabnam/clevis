"""TOTP two-factor sign-in with recovery codes (#1509)."""

import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from fastapi.testclient import TestClient

from src.core.db import AuditLog, User, get_db
from src.core.rate_limit import _account_buckets, _buckets
from src.routers.auth import router as auth_router
from src.routers.auth_mfa import router as mfa_router
from src.services import totp

PASSWORD = "supersecret1234"
EMAIL = "owner@example.com"


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _buckets.clear()
    _account_buckets.clear()
    yield
    _buckets.clear()
    _account_buckets.clear()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.include_router(mfa_router, prefix="/auth")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _code(secret, offset=0):
    """A valid code for the step ``offset`` away from now (the verifier accepts one either side)."""
    return totp._code_at(secret, totp.current_step() + offset)


@pytest.mark.parametrize(("step", "code"), [(1, "287082"), (37037036, "081804")])
def test_codes_match_the_rfc_6238_vectors(step, code):
    # Appendix B, SHA-1 seed "12345678901234567890", cut to 6 digits. The other tests build their codes with
    # _code_at itself, so only fixed vectors catch a wrong algorithm.
    assert totp._code_at("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", step) == code


@pytest.fixture()
def owner(client):
    resp = client.post("/auth/setup", json={"email": EMAIL, "password": PASSWORD})
    assert resp.status_code == 201
    return resp.json()["access_token"]


def _enrol(client, token):
    _buckets.clear()  # the per-IP limiter is shared by sign-in and these routes; a test makes many calls in a minute
    setup = client.post("/auth/me/mfa/setup", headers=_h(token), json={"password": PASSWORD})
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    enable = client.post("/auth/me/mfa/enable", headers=_h(token), json={"code": _code(secret)})
    assert enable.status_code == 200, enable.text
    return secret, enable.json()["recovery_codes"], enable.json()["access_token"]


def _login(client, **extra):
    _buckets.clear()
    return client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, **extra})


def test_enrolment_needs_the_password_and_a_right_code_then_gives_ten_recovery_codes(client, owner):
    assert client.post("/auth/me/mfa/setup", headers=_h(owner), json={"password": "wrong-password-1"}).status_code == 400
    setup = client.post("/auth/me/mfa/setup", headers=_h(owner), json={"password": PASSWORD}).json()
    assert setup["otpauth_uri"].startswith("otpauth://totp/Clevis%3A") and setup["secret"] in setup["otpauth_uri"]
    assert client.get("/auth/me/mfa", headers=_h(owner)).json() == {"enabled": False, "recovery_codes_remaining": 0}

    assert client.post("/auth/me/mfa/enable", headers=_h(owner), json={"code": "000000"}).status_code == 400
    enable = client.post("/auth/me/mfa/enable", headers=_h(owner), json={"code": _code(setup["secret"])})

    assert enable.status_code == 200 and len(set(enable.json()["recovery_codes"])) == 10
    fresh = enable.json()["access_token"]  # enabling ends every earlier session, including this one's old token
    assert client.get("/auth/me/mfa", headers=_h(fresh)).json() == {"enabled": True, "recovery_codes_remaining": 10}
    assert client.get("/auth/me", headers=_h(fresh)).json()["mfa_enabled"] is True


def test_enabling_signs_out_every_session_and_hands_the_caller_a_fresh_one(client, owner):
    other = _login(client).json()["access_token"]
    assert client.get("/auth/me", headers=_h(other)).status_code == 200
    secret = client.post("/auth/me/mfa/setup", headers=_h(owner), json={"password": PASSWORD}).json()["secret"]

    enable = client.post("/auth/me/mfa/enable", headers=_h(owner), json={"code": _code(secret)}).json()

    assert client.get("/auth/me", headers=_h(other)).status_code == 401
    assert client.get("/auth/me", headers=_h(owner)).status_code == 401  # the old token of the enrolling session too
    assert client.get("/auth/me", headers=_h(enable["access_token"])).status_code == 200
    assert enable["user"]["email"] == EMAIL


def test_sign_in_asks_for_the_code_after_the_password_and_a_code_works_once(client, db, owner):
    secret, _, owner = _enrol(client, owner)

    assert _login(client).status_code == 403 and _login(client).json()["detail"] == "mfa_required"
    wrong_password = client.post("/auth/login", json={"email": EMAIL, "password": "wrong-password-1"})
    assert wrong_password.status_code == 401 and wrong_password.json()["detail"] == "Invalid credentials"  # no hint
    assert _login(client, code="000000").status_code == 401
    assert db.query(AuditLog).filter(AuditLog.action == "auth.mfa_failed").count() == 1

    good = _code(secret, 1)
    assert _login(client, code=good).status_code == 200
    assert _login(client, code=good).status_code == 401  # the same code cannot be replayed


def _in_digits_from(zero, code):
    return "".join(chr(ord(zero) + int(digit)) for digit in code)


NON_ASCII_DIGITS = pytest.mark.parametrize("zero", ["\u0660", "\uff10"], ids=["arabic-indic", "fullwidth"])


@NON_ASCII_DIGITS
def test_signing_in_with_non_ascii_digits_fails_like_a_wrong_code(client, db, owner, zero):
    secret, _, _ = _enrol(client, owner)

    assert _login(client, code=_in_digits_from(zero, _code(secret, 1))).status_code == 401
    assert db.query(AuditLog).filter(AuditLog.action == "auth.mfa_failed").count() == 1
    assert _login(client, code=_code(secret, 1)).status_code == 200


@NON_ASCII_DIGITS
def test_enabling_and_disabling_refuse_a_code_in_non_ascii_digits(client, db, owner, zero):
    setup = client.post("/auth/me/mfa/setup", headers=_h(owner), json={"password": PASSWORD}).json()
    enable = client.post(
        "/auth/me/mfa/enable", headers=_h(owner), json={"code": _in_digits_from(zero, _code(setup["secret"]))}
    )
    assert enable.status_code == 400
    secret, _, owner = _enrol(client, owner)
    assert db.query(AuditLog).filter(AuditLog.action == "auth.mfa_failed").count() == 0

    disable = client.post(
        "/auth/me/mfa/disable",
        headers=_h(owner),
        json={"password": PASSWORD, "code": _in_digits_from(zero, _code(secret, 1))},
    )
    assert disable.status_code == 400
    assert db.query(AuditLog).filter(AuditLog.action == "auth.mfa_failed").count() == 1


def test_a_recovery_code_signs_in_once_and_is_then_spent(client, owner):
    _, codes, owner = _enrol(client, owner)

    assert _login(client, code=codes[0]).status_code == 200
    assert _login(client, code=codes[0]).status_code == 401
    assert _login(client, code=codes[1].upper()).status_code == 200  # case and dash are forgiving
    status = client.get("/auth/me/mfa", headers=_h(client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": codes[2]}).json()["access_token"]))
    assert status.json()["recovery_codes_remaining"] == 7


def test_disabling_needs_the_password_and_a_code_and_restores_plain_sign_in(client, db, owner):
    secret, _, owner = _enrol(client, owner)

    assert client.post("/auth/me/mfa/disable", headers=_h(owner), json={"password": "wrong-password-1", "code": _code(secret, 1)}).status_code == 400
    assert client.post("/auth/me/mfa/disable", headers=_h(owner), json={"password": PASSWORD, "code": "000000"}).status_code == 400
    assert client.post("/auth/me/mfa/disable", headers=_h(owner), json={"password": PASSWORD, "code": _code(secret, 1)}).status_code == 200

    assert _login(client).status_code == 200
    user = db.query(User).filter(User.email == EMAIL).one()
    assert user.totp_secret_enc is None and user.totp_recovery_hashes is None
    assert [r.action for r in db.query(AuditLog).filter(AuditLog.action.like("auth.mfa_%")).order_by(AuditLog.id)] == [
        "auth.mfa_enabled", "auth.mfa_failed", "auth.mfa_disabled",
    ]


def test_the_secret_is_stored_encrypted(client, db, owner):
    secret, _, owner = _enrol(client, owner)
    stored = db.query(User).filter(User.email == EMAIL).one().totp_secret_enc
    assert stored and secret not in stored


def test_an_account_with_an_unverified_email_cannot_enrol(client, owner):
    token = client.post("/auth/register", json={"email": "victim@example.com", "password": PASSWORD}).json()["access_token"]

    resp = client.post("/auth/me/mfa/setup", headers=_h(token), json={"password": PASSWORD})

    assert resp.status_code == 403 and "Verify your email" in resp.json()["detail"]


def _change_job_secret_key(monkeypatch):
    monkeypatch.delenv("JOB_SECRET_KEY_PREVIOUS", raising=False)
    monkeypatch.setattr(totp.settings, "job_secret_key", SecretStr("rotated-without-previous-key-0123456789"))


def test_undecryptable_totp_secret_allows_recovery_code_and_rejects_six_digit_code(client, db, owner, monkeypatch):
    secret, codes, owner = _enrol(client, owner)
    _change_job_secret_key(monkeypatch)

    resp = _login(client, code=_code(secret, 1))
    assert resp.status_code == 401
    assert db.query(AuditLog).filter(AuditLog.action == "auth.mfa_failed").count() == 1

    ok = _login(client, code=codes[0])
    assert ok.status_code == 200
    assert _login(client, code=codes[0]).status_code == 401


def test_undecryptable_totp_secret_allows_disabling_with_recovery_code(client, db, owner, monkeypatch):
    secret, codes, owner = _enrol(client, owner)
    _change_job_secret_key(monkeypatch)

    assert (
        client.post("/auth/me/mfa/disable", headers=_h(owner), json={"password": PASSWORD, "code": _code(secret, 1)}).status_code
        == 400
    )
    assert (
        client.post("/auth/me/mfa/disable", headers=_h(owner), json={"password": PASSWORD, "code": codes[0]}).status_code
        == 200
    )
    assert _login(client).status_code == 200
    user = db.query(User).filter(User.email == EMAIL).one()
    assert user.totp_secret_enc is None and user.totp_recovery_hashes is None


def test_enable_with_undecryptable_pending_secret_asks_to_start_setup_again(client, owner, monkeypatch):
    setup = client.post("/auth/me/mfa/setup", headers=_h(owner), json={"password": PASSWORD})
    assert setup.status_code == 200
    secret = setup.json()["secret"]
    _change_job_secret_key(monkeypatch)

    stale = client.post("/auth/me/mfa/enable", headers=_h(owner), json={"code": _code(secret)})
    assert stale.status_code == 409
    assert "start setup again" in stale.json()["detail"].lower()

    # Re-running setup seals a fresh secret under the current key and enables cleanly.
    retry_setup = client.post("/auth/me/mfa/setup", headers=_h(owner), json={"password": PASSWORD})
    assert retry_setup.status_code == 200
    retry_enable = client.post("/auth/me/mfa/enable", headers=_h(owner), json={"code": _code(retry_setup.json()["secret"])})
    assert retry_enable.status_code == 200
