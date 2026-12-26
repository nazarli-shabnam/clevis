"""Security notices emailed to the account owner (#1405): password changed/reset, signed out everywhere, GitHub
linked, and a sign-in from a new device (with its per-account opt-out)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.auth import create_access_token
from src.core.db import User, get_db
from src.core.rate_limit import _account_buckets, _buckets
from src.routers.auth import _hash_password
from src.routers.auth import router as auth_router
from src.routers.auth_mfa import router as mfa_router
from src.services import password_reset, totp

PASSWORD = "supersecret1234"


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    _buckets.clear()
    _account_buckets.clear()
    yield
    _buckets.clear()
    _account_buckets.clear()


@pytest.fixture()
def sent(monkeypatch):
    mail = MagicMock()
    monkeypatch.setattr("src.services.security_notice.send_email", mail)
    monkeypatch.setattr("src.services.security_notice.is_configured", lambda: True)
    return mail


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(auth_router, prefix="/auth")
    app.include_router(mfa_router, prefix="/auth")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _user(db, *, verified=True) -> User:
    user = User(email="owner@example.com", name=None, password_hash=_hash_password(PASSWORD), email_verified=verified)
    db.add(user)
    db.commit()
    return user


def _headers(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.email, False, token_version=user.token_version)}"}


def _login(client, agent="Firefox/1"):
    return client.post(
        "/auth/login", json={"email": "owner@example.com", "password": PASSWORD}, headers={"user-agent": agent}
    )


def _subjects(sent):
    return [call.args[1] for call in sent.call_args_list]


def test_password_change_is_announced_with_time_ip_and_agent(client, db, sent):
    user = _user(db)

    resp = client.post(
        "/auth/me/password",
        json={"current_password": PASSWORD, "new_password": "another-pass-1234"},
        headers={**_headers(user), "user-agent": "Firefox/1"},
    )

    assert resp.status_code == 200
    assert _subjects(sent) == ["Your Clevis password was changed"]
    to_email, _subject, body = sent.call_args.args
    assert to_email == "owner@example.com"
    assert "UTC" in body and "Firefox/1" in body and "IP address:" in body and "/settings#sessions" in body
    assert "turn this notice off" not in body  # only the new-device notice is optional


def test_a_completed_password_reset_is_announced(client, db, sent):
    user = _user(db)
    token = password_reset.make_token(user.id, user.password_hash, user.email)

    assert client.post("/auth/reset-password", json={"token": token, "password": "another-pass-1234"}).status_code == 200

    assert _subjects(sent) == ["Your Clevis password was reset"]


def test_signing_out_everywhere_is_announced(client, db, sent):
    user = _user(db)

    assert client.post("/auth/me/revoke-sessions", headers=_headers(user)).status_code == 200

    assert _subjects(sent) == ["You were signed out of Clevis everywhere"]


def test_only_a_sign_in_from_an_unseen_device_is_announced(client, db, sent):
    _user(db)

    assert _login(client).status_code == 200  # the first sign-in has nothing to compare with
    assert _login(client).status_code == 200  # same IP and agent
    assert sent.call_count == 0

    assert _login(client, agent="Chrome/2").status_code == 200
    assert _subjects(sent) == ["New sign-in to your Clevis account"]
    assert "turn this notice off" in sent.call_args.args[2]
    assert _login(client, agent="Chrome/2").status_code == 200  # now known
    assert sent.call_count == 1


def test_the_new_device_notice_can_be_switched_off_but_other_notices_stay(client, db, sent):
    user = _user(db)
    _login(client)
    assert client.patch("/auth/me", json={"notify_new_device": False}, headers=_headers(user)).status_code == 200
    assert client.get("/auth/me", headers=_headers(user)).json()["notify_new_device"] is False

    _login(client, agent="Chrome/2")
    assert sent.call_count == 0

    client.post("/auth/me/revoke-sessions", headers=_headers(user))
    assert _subjects(sent) == ["You were signed out of Clevis everywhere"]


def test_nothing_is_sent_without_smtp_or_to_an_unverified_address(client, db, sent, monkeypatch):
    user = _user(db, verified=False)
    client.post("/auth/me/revoke-sessions", headers=_headers(user))
    assert sent.call_count == 0

    db.query(User).filter(User.id == user.id).update({"email_verified": True})
    db.commit()
    monkeypatch.setattr("src.services.security_notice.is_configured", lambda: False)
    client.post("/auth/me/revoke-sessions", headers=_headers(user))
    assert sent.call_count == 0


def test_a_failing_mail_server_does_not_break_the_request(client, db, sent):
    user = _user(db)
    sent.side_effect = RuntimeError("smtp down")

    assert client.post("/auth/me/revoke-sessions", headers=_headers(user)).status_code == 200


def test_a_failed_device_lookup_does_not_roll_back_the_callers_transaction(db, monkeypatch):
    from fastapi import Request

    from src.services import auth_audit

    user = _user(db)
    user.name = "pending change"  # uncommitted, like the row lock a GitHub sign-in holds until start_session
    db.flush()
    monkeypatch.setattr(
        auth_audit.tenant_repo, "ensure_personal_tenant", MagicMock(side_effect=RuntimeError("lookup failed"))
    )
    request = Request({"type": "http", "headers": [], "client": ("1.2.3.4", 1)})

    assert auth_audit.is_new_device(db, user, request) is False
    assert user.name == "pending change"
    assert db.query(User.name).filter(User.id == user.id).scalar() == "pending change"


def test_a_failure_while_preparing_a_notice_never_reaches_the_caller(monkeypatch):
    from fastapi import BackgroundTasks

    from src.services import security_notice

    monkeypatch.setattr(security_notice, "is_configured", lambda: True)
    broken = MagicMock()
    type(broken).email_verified = property(lambda self: (_ for _ in ()).throw(RuntimeError("db gone")))
    tasks = BackgroundTasks()

    security_notice.queue(tasks, broken, "password_changed", MagicMock())  # must not raise

    assert tasks.tasks == []


def test_an_email_change_does_not_forget_the_known_devices(client, db, sent):
    user = _user(db)
    assert _login(client).status_code == 200
    user.email = "renamed@example.com"
    db.commit()

    assert client.post(
        "/auth/login", json={"email": "renamed@example.com", "password": PASSWORD}, headers={"user-agent": "Chrome/2"}
    ).status_code == 200

    assert _subjects(sent) == ["New sign-in to your Clevis account"]


@pytest.mark.parametrize(("agent", "notices"), [("Firefox/1", 0), ("Chrome/2", 1)])
@pytest.mark.parametrize("path", ["setup", "register"])
def test_first_sign_in_after_sign_up_is_compared_with_the_signing_up_device(client, db, sent, monkeypatch, path, agent, notices):
    monkeypatch.setattr("src.routers.auth.email_verification_required", lambda _db: False)
    monkeypatch.setattr("src.routers.auth._send_verification_email_best_effort", lambda _user: None)
    if path == "register":
        _user(db)  # registration needs setup to have happened
    email = "new@example.com"
    body = {"email": email, "password": PASSWORD}
    assert client.post(f"/auth/{path}", json=body, headers={"user-agent": "Firefox/1"}).status_code == 201
    db.query(User).filter(User.email == email).update({"email_verified": True})
    db.commit()

    assert client.post("/auth/login", json=body, headers={"user-agent": agent}).status_code == 200

    assert sent.call_count == notices


@pytest.mark.parametrize(("agent", "notices"), [("Firefox/1", 0), ("Chrome/2", 1)])
def test_first_sign_in_after_email_verification_is_compared_with_the_verifying_device(client, db, sent, agent, notices):
    user = _user(db, verified=False)
    user.email_verify_token = "verify-me"
    user.email_verify_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    db.commit()
    body = {"token": "verify-me", "password": PASSWORD}
    assert client.post("/auth/verify-email", json=body, headers={"user-agent": "Firefox/1"}).status_code == 200

    assert _login(client, agent=agent).status_code == 200

    assert sent.call_count == notices
def test_setting_a_first_password_is_announced_as_set_not_reset(client, db, sent):
    user = User(email="owner@example.com", name=None, password_hash=None, email_verified=True)
    db.add(user)
    db.commit()
    token = password_reset.make_setup_token(user.id, user.email)

    assert client.post("/auth/reset-password", json={"token": token, "password": "another-pass-1234"}).status_code == 200

    assert _subjects(sent) == ["A password was set for your Clevis account"]


def test_signing_out_other_devices_is_announced_with_the_count(client, db, sent):
    user = _user(db)
    assert _login(client).status_code == 200
    assert _login(client).status_code == 200
    assert sent.call_count == 0

    resp = client.post("/auth/me/revoke-other-sessions", headers=_headers(user))

    assert resp.status_code == 200
    assert resp.json()["signed_out"] == 2
    assert _subjects(sent) == ["Your other Clevis sessions were signed out"]
    assert "2 other sessions of your Clevis account were signed out" in sent.call_args.args[2]


def test_signing_out_with_no_other_devices_sends_no_notice(client, db, sent):
    user = _user(db)

    resp = client.post("/auth/me/revoke-other-sessions", headers=_headers(user))

    assert resp.status_code == 200
    assert resp.json()["signed_out"] == 0
    assert sent.call_count == 0


def test_turning_two_factor_off_is_announced(client, db, sent):
    user = _user(db)
    setup = client.post("/auth/me/mfa/setup", headers=_headers(user), json={"password": PASSWORD})
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    code = totp._code_at(secret, totp.current_step())
    enable = client.post("/auth/me/mfa/enable", headers=_headers(user), json={"code": code})
    assert enable.status_code == 200, enable.text
    fresh = {"Authorization": f"Bearer {enable.json()['access_token']}"}
    sent.reset_mock()

    resp = client.post(
        "/auth/me/mfa/disable",
        headers=fresh,
        json={"password": PASSWORD, "code": totp._code_at(secret, totp.current_step() + 1)},
    )

    assert resp.status_code == 200, resp.text
    assert _subjects(sent) == ["Two-factor authentication was turned off for your Clevis account"]
