"""Tests for the org invitation create/list/revoke/accept flow."""

import json
import secrets
from datetime import datetime, timedelta, timezone

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.core.coded_errors import CodedHTTPException, coded_http_exception_handler
from src.core.auth import UserOut, require_auth
from src.core.rate_limit import _buckets as _rate_limit_buckets
from src.core.db import AuditLog, Invitation, User, get_db
from src.repositories import invitation_repo, org_membership_repo, org_repo
from src.routers.invitations import router as invitations_router


def _make_user(db, email: str, email_verified: bool = True) -> UserOut:
    # Verified by default so email-match tests don't also exercise the verification requirement.
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False, email_verified=email_verified)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


@pytest.fixture()
def acme_org(db):
    admin = _make_user(db, "admin@e.com")
    member = _make_user(db, "member@e.com")
    invitee = _make_user(db, "bob@acme.com")
    wrong_email = _make_user(db, "carol@acme.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member, "invitee": invitee, "wrong_email": wrong_email}


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """The per-IP buckets are process-wide; the invitation routes are rate limited, so reset between tests."""
    from src.core.rate_limit import _account_buckets

    _rate_limit_buckets.clear()
    _account_buckets.clear()
    yield
    _rate_limit_buckets.clear()
    _account_buckets.clear()


def _client(db, user):
    app = FastAPI()
    app.include_router(invitations_router)
    app.add_exception_handler(CodedHTTPException, coded_http_exception_handler)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    return TestClient(app)


def test_create_invitation_requires_admin(db, acme_org):
    resp = _client(db, acme_org["member"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert resp.status_code == 403


def test_create_invitation_admin_ok(db, acme_org):
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["invitation"]["email"] == "bob@acme.com"
    assert body["invitation"]["status"] == "pending"
    assert "/invite/" in body["invite_link"]


def test_create_invitation_sets_tenant_id(db, acme_org):
    from src.core.db import Tenant

    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert resp.status_code == 200
    token = resp.json()["invite_link"].rsplit("/", 1)[-1]

    invitation = invitation_repo.get_by_token(db, token)

    assert invitation.tenant_id is not None
    tenant = db.query(Tenant).filter(Tenant.id == invitation.tenant_id).first()
    assert tenant.kind == "org"
    assert tenant.org_id == acme_org["org"].id


def test_create_invitation_rejects_duplicate_pending_invite(db, acme_org):
    client = _client(db, acme_org["admin"])
    first = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert first.status_code == 200

    second = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert second.status_code == 409

    # Only the first invite exists -- the rejected attempt didn't create a second row.
    listing = client.get("/orgs/acme/invitations").json()
    assert len(listing) == 1


def test_create_invitation_duplicate_check_is_case_insensitive(db, acme_org):
    client = _client(db, acme_org["admin"])
    client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"})

    resp = client.post("/orgs/acme/invitations", json={"email": "BOB@ACME.COM"})
    assert resp.status_code == 409


def test_create_invitation_allows_new_invite_after_the_pending_one_is_revoked(db, acme_org):
    client = _client(db, acme_org["admin"])
    created = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    client.post(f"/orgs/acme/invitations/{created['invitation']['id']}/revoke")

    resp = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert resp.status_code == 200


def test_create_invitation_allows_new_invite_after_the_pending_one_expires(db, acme_org):
    client = _client(db, acme_org["admin"])
    created = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    _expire_invitation(db, created["invitation"]["id"])

    resp = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert resp.status_code == 200


def test_invitation_repo_rejects_a_second_pending_row(db, acme_org):
    # DB-level guard: bypasses the router's pre-check; without the partial unique index this
    # would create a duplicate pending row.
    org, admin = acme_org["org"], acme_org["admin"]
    invitation_repo.create(db, org_id=org.id, email="dup@acme.com", invited_by_user_id=admin.id)

    with pytest.raises(invitation_repo.DuplicatePendingInvitation):
        invitation_repo.create(db, org_id=org.id, email="DUP@ACME.COM", invited_by_user_id=admin.id)

    pending = invitation_repo.list_pending_for_email(db, "dup@acme.com")
    assert len(pending) == 1


def test_partial_unique_index_rejects_a_raw_duplicate_pending_insert(db, acme_org):
    # The constraint itself must reject a second pending row for (org_id, lower(email)); this
    # is what makes concurrent create_invitation requests one-winner.
    org, admin = acme_org["org"], acme_org["admin"]
    invitation_repo.create(db, org_id=org.id, email="race@acme.com", invited_by_user_id=admin.id)

    with pytest.raises(IntegrityError):
        # begin_nested so the failed INSERT rolls back to a savepoint, leaving the
        # first invitation (and acme_org) intact for the assertion below.
        with db.begin_nested():
            db.add(
                Invitation(
                    org_id=org.id,
                    email="RACE@acme.com",  # different case -> same lower(email) index key
                    token=secrets.token_urlsafe(32),
                    status="pending",
                    invited_by_user_id=admin.id,
                    expires_at=datetime.now(timezone.utc) + timedelta(days=7),
                    tenant_id=org.tenant_id,
                )
            )
            db.flush()

    assert len(invitation_repo.list_pending_for_email(db, "race@acme.com")) == 1


def test_create_invitation_reraises_non_duplicate_integrity_errors(db, acme_org):
    # A different constraint failure (bad FK) must surface as itself, not a misleading 409.
    org = acme_org["org"]
    with pytest.raises(IntegrityError):
        invitation_repo.create(db, org_id=org.id, email="fk@acme.com", invited_by_user_id=999_999_999)


def test_list_invitations_admin_only(db, acme_org):
    _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    resp = _client(db, acme_org["admin"]).get("/orgs/acme/invitations")
    assert resp.status_code == 200
    assert len(resp.json()) == 1

    resp = _client(db, acme_org["member"]).get("/orgs/acme/invitations")
    assert resp.status_code == 403


def test_preview_invitation_unauthenticated(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    app = FastAPI()
    app.include_router(invitations_router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).get(f"/invitations/{token}")
    assert resp.status_code == 200
    # Only the masked address is disclosed on this unauthenticated endpoint, never the raw one.
    assert resp.json() == {"org_login": "acme", "status": "pending", "email": "b***@acme.com"}
    assert "bob@acme.com" not in resp.text


def test_accept_invitation_wrong_email_forbidden(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, acme_org["wrong_email"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 403


def test_accept_invitation_mismatch_says_which_address_without_revealing_it_in_full(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]
    resp = _client(db, acme_org["wrong_email"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert "b***@acme.com" in detail and "carol@acme.com" in detail  # the invited address, masked; the signed-in one
    assert "bob@acme.com" not in detail


def test_accept_invitation_ok(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 200
    assert resp.json() == {"org_login": "acme", "role": "member"}

    # Accepting again fails — invitation is no longer pending.
    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 409


def test_accept_invitation_unverified_email_forbidden(db, acme_org):
    # Email match alone isn't enough for an account that hasn't verified the invited inbox.
    unverified = _make_user(db, "dave@acme.com", email_verified=False)
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "dave@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, unverified).post(f"/invitations/{token}/accept")
    assert resp.status_code == 403
    assert "verify" in resp.json()["detail"].lower()
    assert resp.json()["code"] == "email_unverified"  # the UI branches on this, not on the message text


def test_accept_invitation_account_mismatch_has_no_verification_code(db, acme_org):
    # The mismatch message embeds the caller's own address, so a client must not infer anything from its text.
    wrong = _make_user(db, "verify@corp.example")
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "dave@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, wrong).post(f"/invitations/{token}/accept")
    assert resp.status_code == 403 and "code" not in resp.json()


def test_accept_invitation_succeeds_once_verified(db, acme_org):
    unverified = _make_user(db, "erin@acme.com", email_verified=False)
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "erin@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, unverified).post(f"/invitations/{token}/accept")
    assert resp.status_code == 403

    user_row = db.query(User).filter(User.id == unverified.id).first()
    user_row.email_verified = True
    db.commit()

    resp = _client(db, unverified).post(f"/invitations/{token}/accept")
    assert resp.status_code == 200
    assert resp.json() == {"org_login": "acme", "role": "member"}


def test_accept_invitation_case_insensitive_email_match(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "Bob@Acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    # Invitee's account email differs only in case from the invited address.
    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 200
    assert resp.json() == {"org_login": "acme", "role": "member"}


def test_revoke_invitation(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    invitation_id = created["invitation"]["id"]

    resp = _client(db, acme_org["admin"]).post(f"/orgs/acme/invitations/{invitation_id}/revoke")
    assert resp.status_code == 200
    assert resp.json()["status"] == "revoked"

    token = created["invite_link"].rsplit("/", 1)[-1]
    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 409


def _statements(db, fn) -> list[str]:
    from sqlalchemy import event

    seen: list[str] = []

    def capture(conn, cursor, statement, *args):
        seen.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return seen


def test_accept_and_revoke_lock_the_invitation_row(db, acme_org):
    # Accept and revoke each read-check-write the status; without a row lock a revoke committed
    # between accept's pending check and its write is lost and the invitee still joins.
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    def invitation_selects(stmts):
        return [q for q in stmts if "FROM invitations" in q and q.lstrip().startswith("SELECT")]

    revoke = _statements(
        db,
        lambda: _client(db, acme_org["admin"]).post(
            f"/orgs/acme/invitations/{created['invitation']['id']}/revoke"
        ),
    )
    assert all("FOR UPDATE" in q for q in invitation_selects(revoke)[:1])

    again = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = again["invite_link"].rsplit("/", 1)[-1]
    accept = _statements(db, lambda: _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept"))
    locked = [q for q in invitation_selects(accept) if "WHERE invitations.token" in q]
    assert locked and all("FOR UPDATE" in q for q in locked)


def test_accept_defers_the_membership_commit_to_the_status_change(db, acme_org):
    # Committing the membership first would leave it behind if a revoke lands before the status write.
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]
    with patch.object(
        org_membership_repo, "create_if_missing", wraps=org_membership_repo.create_if_missing
    ) as spy:
        resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 200
    assert spy.call_args.kwargs["commit"] is False


def test_a_failed_audit_write_rolls_back_the_revoke(db, acme_org):
    from src.core.db import Invitation
    from src.repositories import audit_repo

    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    invitation_id = created["invitation"]["id"]

    with patch.object(audit_repo, "write", side_effect=RuntimeError("audit down")), pytest.raises(RuntimeError):
        _client(db, acme_org["admin"]).post(f"/orgs/acme/invitations/{invitation_id}/revoke")
    db.rollback()  # what the request's session teardown does

    assert db.query(Invitation).filter(Invitation.id == invitation_id).one().status == "pending"


def test_a_failed_audit_write_rolls_back_the_accept(db, acme_org):
    from src.core.db import Invitation
    from src.repositories import audit_repo

    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]

    with patch.object(audit_repo, "write", side_effect=RuntimeError("audit down")), pytest.raises(RuntimeError):
        _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    db.rollback()

    assert db.query(Invitation).filter(Invitation.id == created["invitation"]["id"]).one().status == "pending"
    assert org_membership_repo.get(db, acme_org["org"].id, acme_org["invitee"].id) is None


def _expire_invitation(db, invitation_id: int) -> None:
    from src.core.db import Invitation

    invitation = db.query(Invitation).filter(Invitation.id == invitation_id).first()
    invitation.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()


def test_create_invitation_sets_expiry(db, acme_org):
    before = datetime.now(timezone.utc)
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    after = datetime.now(timezone.utc)
    expires_at = datetime.fromisoformat(resp.json()["invitation"]["expires_at"])
    assert before + timedelta(days=7) <= expires_at <= after + timedelta(days=7)


def test_accept_expired_invitation_returns_410(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]
    _expire_invitation(db, created["invitation"]["id"])

    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 410


def test_preview_expired_invitation_shows_expired_status(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]
    _expire_invitation(db, created["invitation"]["id"])

    app = FastAPI()
    app.include_router(invitations_router)
    app.dependency_overrides[get_db] = lambda: db
    resp = TestClient(app).get(f"/invitations/{token}")
    assert resp.status_code == 200
    assert resp.json() == {"org_login": "acme", "status": "expired", "email": "b***@acme.com"}


def test_list_invitations_reflects_expired_status(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    _expire_invitation(db, created["invitation"]["id"])

    resp = _client(db, acme_org["admin"]).get("/orgs/acme/invitations")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["status"] == "expired"
    assert "expires_at" in body[0]


def test_invitation_lifecycle_is_audited(db, acme_org):
    from src.core.db import AuditLog

    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]
    assert _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept").status_code == 200
    other = admin.post("/orgs/acme/invitations", json={"email": "dave@acme.com"}).json()
    assert admin.post(f"/orgs/acme/invitations/{other['invitation']['id']}/revoke").status_code == 200

    actions = {r.action for r in db.query(AuditLog).filter(AuditLog.target == "acme")}
    assert {"invitation.create", "invitation.accept", "invitation.revoke"} <= actions


def _token(created: dict) -> str:
    return created["invite_link"].rsplit("/", 1)[-1]


def test_regenerate_gives_a_new_link_and_kills_the_old_one(db, acme_org):
    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    inv_id = created["invitation"]["id"]

    resp = admin.post(f"/orgs/acme/invitations/{inv_id}/regenerate")

    assert resp.status_code == 200
    body = resp.json()
    assert body["invitation"]["id"] == inv_id and body["invitation"]["status"] == "pending"
    assert _token(body) != _token(created)
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{_token(created)}").status_code == 404
    assert _client(db, acme_org["invitee"]).post(f"/invitations/{_token(body)}/accept").status_code == 200


def test_regenerate_revives_an_expired_invitation(db, acme_org):
    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    inv_id = created["invitation"]["id"]
    _expire_invitation(db, inv_id)

    body = admin.post(f"/orgs/acme/invitations/{inv_id}/regenerate").json()

    assert body["invitation"]["status"] == "pending"
    assert datetime.fromisoformat(body["invitation"]["expires_at"]) > datetime.now(timezone.utc) + timedelta(days=6)


def test_regenerate_an_expired_invitation_conflicts_with_a_newer_pending_one(db, acme_org):
    admin = _client(db, acme_org["admin"])
    old = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    _expire_invitation(db, old["invitation"]["id"])
    assert admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).status_code == 200

    resp = admin.post(f"/orgs/acme/invitations/{old['invitation']['id']}/regenerate")

    assert resp.status_code == 409


@pytest.mark.parametrize("final", ["revoke", "accept"])
def test_regenerate_refuses_revoked_and_accepted_invitations(db, acme_org, final):
    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    inv_id = created["invitation"]["id"]
    if final == "revoke":
        admin.post(f"/orgs/acme/invitations/{inv_id}/revoke")
    else:
        _client(db, acme_org["invitee"]).post(f"/invitations/{_token(created)}/accept")

    assert admin.post(f"/orgs/acme/invitations/{inv_id}/regenerate").status_code == 409


def test_regenerate_and_resend_require_org_admin_and_the_right_org(db, acme_org):
    admin = _client(db, acme_org["admin"])
    inv_id = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()["invitation"]["id"]
    member = _client(db, acme_org["member"])

    assert member.post(f"/orgs/acme/invitations/{inv_id}/regenerate").status_code == 403
    assert member.post(f"/orgs/acme/invitations/{inv_id}/resend").status_code == 403
    assert admin.post("/orgs/acme/invitations/999999/regenerate").status_code == 404
    other = org_repo.get_or_create(db, github_login="other")
    org_membership_repo.get_or_create(db, org_id=other.id, user_id=acme_org["admin"].id, role="admin")
    # An invitation id from another org must not be reachable through this org's URL.
    assert admin.post(f"/orgs/other/invitations/{inv_id}/regenerate").status_code == 404


def test_resend_without_smtp_is_a_clear_409_and_keeps_the_link(db, acme_org):
    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()

    with patch("src.services.email.is_configured", return_value=False):
        resp = admin.post(f"/orgs/acme/invitations/{created['invitation']['id']}/resend")

    assert resp.status_code == 409 and "SMTP" in resp.json()["detail"]
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{_token(created)}").status_code == 200


def test_resend_emails_a_fresh_link(db, acme_org):
    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()

    with patch("src.services.email.is_configured", return_value=True), patch(
        "src.services.email.send_email"
    ) as send:
        resp = admin.post(f"/orgs/acme/invitations/{created['invitation']['id']}/resend")

    assert resp.status_code == 200 and resp.json()["status"] == "pending"
    to, subject, text = send.call_args.args[:3]
    assert to == "bob@acme.com" and "acme" in subject
    new_link = next(line for line in text.splitlines() if "/invite/" in line)
    new_token = _token({"invite_link": new_link})
    assert new_token != _token(created)
    # The emailed token must be the one saved on the invitation, and the old one must be dead.
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{new_token}").status_code == 200
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{_token(created)}").status_code == 404


def test_resend_reports_a_failed_send_as_502(db, acme_org):
    admin = _client(db, acme_org["admin"])
    created = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()

    with patch("src.services.email.is_configured", return_value=True), patch(
        "src.services.email.send_email", side_effect=OSError("smtp down")
    ):
        resp = admin.post(f"/orgs/acme/invitations/{created['invitation']['id']}/resend")

    assert resp.status_code == 502 and "Regenerate" in resp.json()["detail"]
    # The token was rotated before the send, so the old link is already dead (the 502 says so).
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{_token(created)}").status_code == 404


@pytest.mark.parametrize("action", ["regenerate", "resend"])
def test_reissue_rejects_expired_invite_after_joining_via_another_link(db, acme_org, action):
    admin = _client(db, acme_org["admin"])
    invitee = _client(db, acme_org["invitee"])
    url = "/orgs/acme/invitations"
    payload = {"email": "bob@acme.com"}
    old_id = admin.post(url, json=payload).json()["invitation"]["id"]
    _expire_invitation(db, old_id)
    newer = admin.post(url, json=payload).json()
    assert invitee.post(f"/invitations/{_token(newer)}/accept").status_code == 200
    create = admin.post(url, json=payload)
    assert create.status_code == 409 and "already a member" in create.json()["detail"]
    old = db.get(Invitation, old_id)
    before = (old.status, old.token, old.expires_at, old.invited_by_user_id)

    with patch("src.services.email.is_configured", return_value=True), patch(
        "src.services.email.send_email"
    ) as send:
        resp = admin.post(f"{url}/{old_id}/{action}")

    assert resp.status_code == 409
    assert resp.json()["detail"] == create.json()["detail"]
    send.assert_not_called()
    db.refresh(old)
    assert (old.status, old.token, old.expires_at, old.invited_by_user_id) == before


def test_regenerate_ignores_a_newer_pending_invitation_that_has_lapsed(db, acme_org):
    from src.core.db import Invitation

    admin = _client(db, acme_org["admin"])
    old = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    _expire_invitation(db, old["invitation"]["id"])
    newer = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()  # stores `old` as expired
    # `newer` has lapsed too but is still stored as 'pending', which the unique index counts.
    _expire_invitation(db, newer["invitation"]["id"])

    resp = admin.post(f"/orgs/acme/invitations/{old['invitation']['id']}/regenerate")

    assert resp.status_code == 200 and resp.json()["invitation"]["status"] == "pending"
    db.expire_all()
    assert db.get(Invitation, newer["invitation"]["id"]).status == "expired"


def test_bulk_invite_reports_each_address(db, acme_org):
    admin = _client(db, acme_org["admin"])
    admin.post("/orgs/acme/invitations", json={"email": "taken@acme.com"})

    resp = admin.post(
        "/orgs/acme/invitations/bulk",
        json={"emails": ["a@acme.com", "A@ACME.com", "not-an-email", " NOT-AN-EMAIL", "taken@acme.com", " b@acme.com "]},
    )

    assert resp.status_code == 200
    results = {r["email"]: r for r in resp.json()["results"]}
    assert [r["email"] for r in resp.json()["results"]] == ["a@acme.com", "not-an-email", "taken@acme.com", "b@acme.com"]
    assert results["a@acme.com"]["status"] == "created" and "/invite/" in results["a@acme.com"]["invite_link"]
    assert results["b@acme.com"]["status"] == "created"
    assert results["not-an-email"]["status"] == "invalid" and results["not-an-email"]["invite_link"] is None
    assert results["taken@acme.com"]["status"] == "already_pending"
    assert len(admin.get("/orgs/acme/invitations").json()) == 3  # taken + a + b


def test_bulk_invite_is_admin_only_and_capped(db, acme_org):
    member = _client(db, acme_org["member"])
    assert member.post("/orgs/acme/invitations/bulk", json={"emails": ["a@acme.com"]}).status_code == 403
    admin = _client(db, acme_org["admin"])
    assert admin.post("/orgs/acme/invitations/bulk", json={"emails": []}).status_code == 422
    too_many = [f"u{i}@acme.com" for i in range(51)]
    assert admin.post("/orgs/acme/invitations/bulk", json={"emails": too_many}).status_code == 422


def test_bulk_invite_caps_each_address_length(db, acme_org):
    admin = _client(db, acme_org["admin"])

    assert admin.post("/orgs/acme/invitations/bulk", json={"emails": ["a" * 255]}).status_code == 422
    # 254 is the longest a real address can be: it is judged (invalid), not rejected outright, and
    # padding around it doesn't count towards the cap.
    at_limit = admin.post("/orgs/acme/invitations/bulk", json={"emails": [" " + "a" * 254]})
    assert at_limit.status_code == 200 and at_limit.json()["results"][0]["status"] == "invalid"


def test_bulk_invite_reports_an_address_that_lost_a_race_as_already_pending(db, acme_org):
    admin = _client(db, acme_org["admin"])

    # The pre-check saw nothing pending, then a concurrent request's insert won (partial unique index).
    with patch(
        "src.routers.invitations.invitation_repo.create",
        side_effect=invitation_repo.DuplicatePendingInvitation("a@acme.com"),
    ):
        resp = admin.post("/orgs/acme/invitations/bulk", json={"emails": ["a@acme.com"]})

    assert resp.status_code == 200
    assert [(r["email"], r["status"]) for r in resp.json()["results"]] == [("a@acme.com", "already_pending")]


def test_bulk_invite_commits_each_address_with_its_audit_row(db, acme_org):
    from sqlalchemy.exc import SQLAlchemyError

    from src.repositories import audit_repo

    admin = _client(db, acme_org["admin"])
    real_write = audit_repo.write

    def flaky_write(db_, actor, action, target, payload, *args, **kwargs):
        if payload.get("email") == "b@acme.com":
            raise SQLAlchemyError("audit down")
        return real_write(db_, actor, action, target, payload, *args, **kwargs)

    with patch("src.routers.invitations.audit_repo.write", side_effect=flaky_write):
        resp = admin.post("/orgs/acme/invitations/bulk", json={"emails": ["a@acme.com", "b@acme.com", "c@acme.com"]})

    assert resp.status_code == 200
    assert {r["email"]: r["status"] for r in resp.json()["results"]} == {
        "a@acme.com": "created", "b@acme.com": "failed", "c@acme.com": "created",
    }
    # b's invitation went down with its audit row: nothing was left behind without a link.
    assert sorted(i["email"] for i in admin.get("/orgs/acme/invitations").json()) == ["a@acme.com", "c@acme.com"]


def test_single_invite_commits_with_its_audit_row_or_not_at_all(db, acme_org):
    from sqlalchemy.exc import SQLAlchemyError

    admin = _client(db, acme_org["admin"])

    with patch("src.routers.invitations.audit_repo.write", side_effect=SQLAlchemyError("audit down")):
        with pytest.raises(SQLAlchemyError):
            admin.post("/orgs/acme/invitations", json={"email": "solo@acme.com"})

    # The invitation must not outlive its audit row: no live link without a trail.
    db.rollback()
    assert admin.get("/orgs/acme/invitations").json() == []


def test_single_invite_is_rate_limited_like_its_siblings(db, acme_org):
    admin = _client(db, acme_org["admin"])
    codes = [admin.post("/orgs/acme/invitations", json={"email": f"u{i}@acme.com"}).status_code for i in range(12)]
    assert 429 in codes
    assert codes[0] == 200


def test_reissue_and_bulk_are_audited(db, acme_org):
    from src.core.db import AuditLog

    admin = _client(db, acme_org["admin"])
    inv_id = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()["invitation"]["id"]
    admin.post(f"/orgs/acme/invitations/{inv_id}/regenerate")
    with patch("src.services.email.is_configured", return_value=True), patch("src.services.email.send_email"):
        admin.post(f"/orgs/acme/invitations/{inv_id}/resend")
    admin.post("/orgs/acme/invitations/bulk", json={"emails": ["x@acme.com"]})

    rows = db.query(AuditLog).filter(AuditLog.target == "acme").all()
    assert {"invitation.regenerate", "invitation.resend"} <= {r.action for r in rows}
    assert sum(r.action == "invitation.create" for r in rows) == 2  # bob + x
    assert all("token" not in str(r.payload) for r in rows)


# --- emailing the link on create (#953) ---

def _smtp_on():
    return patch("src.services.email.is_configured", return_value=True)


def test_create_does_not_email_unless_asked(db, acme_org):
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email") as send:
        resp = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert resp.status_code == 200 and resp.json()["email_status"] is None
    send.assert_not_called()


def test_create_can_email_the_link_it_returns(db, acme_org):
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email") as send:
        resp = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com", "send_email": True})

    body = resp.json()
    assert resp.status_code == 200 and body["email_status"] == "sent"
    to, subject, text = send.call_args.args[:3]
    assert to == "bob@acme.com" and "acme" in subject
    # The emailed link is the one returned, and it works.
    assert body["invite_link"] in text
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{_token(body)}").status_code == 200


def test_create_with_email_but_no_smtp_is_a_409_and_creates_nothing(db, acme_org):
    admin = _client(db, acme_org["admin"])
    with patch("src.services.email.is_configured", return_value=False):
        resp = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com", "send_email": True})
        bulk = admin.post("/orgs/acme/invitations/bulk", json={"emails": ["a@acme.com"], "send_email": True})
    assert resp.status_code == 409 and "SMTP" in resp.json()["detail"]
    assert bulk.status_code == 409
    assert admin.get("/orgs/acme/invitations").json() == []


def test_a_failed_send_keeps_the_invitation_and_its_link(db, acme_org):
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email", side_effect=OSError("smtp down")):
        resp = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com", "send_email": True})
    body = resp.json()
    assert resp.status_code == 200 and body["email_status"] == "failed"
    assert _client(db, acme_org["invitee"]).get(f"/invitations/{_token(body)}").status_code == 200
    assert len(admin.get("/orgs/acme/invitations").json()) == 1


def test_bulk_reports_delivery_per_address_and_a_refused_recipient_does_not_stop_the_rest(db, acme_org):
    import smtplib

    admin = _client(db, acme_org["admin"])
    sent_to = []

    def fake_send(to, *_a, **_k):
        if to == "bad@acme.com":
            raise smtplib.SMTPRecipientsRefused({to: (550, b"no such user")})
        sent_to.append(to)

    with _smtp_on(), patch("src.services.email.send_email", side_effect=fake_send):
        resp = admin.post(
            "/orgs/acme/invitations/bulk",
            json={"emails": ["a@acme.com", "bad@acme.com", "c@acme.com", "not-an-email"], "send_email": True},
        )

    results = {r["email"]: r for r in resp.json()["results"]}
    assert results["a@acme.com"]["email_status"] == "sent"
    assert results["bad@acme.com"]["status"] == "created" and results["bad@acme.com"]["email_status"] == "failed"
    assert results["c@acme.com"]["email_status"] == "sent"
    assert results["not-an-email"]["email_status"] is None
    assert sent_to == ["a@acme.com", "c@acme.com"]


def test_bulk_stops_sending_once_the_mail_server_itself_is_failing(db, acme_org):
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email", side_effect=ConnectionRefusedError("down")) as send:
        resp = admin.post(
            "/orgs/acme/invitations/bulk",
            json={"emails": ["a@acme.com", "b@acme.com", "c@acme.com"], "send_email": True},
        )
    results = resp.json()["results"]
    assert [r["status"] for r in results] == ["created"] * 3
    assert [r["email_status"] for r in results] == ["failed"] * 3
    # One attempt only: later addresses would each wait out the SMTP timeout.
    assert send.call_count == 1
    assert all(r["invite_link"] for r in results)


def test_the_audit_row_records_that_an_email_was_requested(db, acme_org):
    from src.core.db import AuditLog

    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email"):
        admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com", "send_email": True})
        admin.post("/orgs/acme/invitations", json={"email": "carol@acme.com"})
    payloads = [json.loads(r.payload) for r in db.query(AuditLog).filter(AuditLog.action == "invitation.create")]
    rows = {p["email"]: p for p in payloads}
    assert rows["bob@acme.com"].get("email_requested") is True
    assert "email_requested" not in rows["carol@acme.com"]


def test_emails_per_org_are_capped_but_invitations_and_links_still_come_back(db, acme_org, monkeypatch):
    monkeypatch.setattr("src.routers.invitations._MAX_INVITE_EMAILS_PER_HOUR", 2)
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email") as send:
        bulk = admin.post(
            "/orgs/acme/invitations/bulk",
            json={"emails": ["a@acme.com", "b@acme.com", "c@acme.com", "d@acme.com"], "send_email": True},
        )
        single = admin.post("/orgs/acme/invitations", json={"email": "e@acme.com", "send_email": True})

    results = bulk.json()["results"]
    assert [r["status"] for r in results] == ["created"] * 4
    # The emails go out from a thread pool, so which two recipients win the cap of 2 is a race: assert the counts.
    assert sorted(r["email_status"] for r in results) == ["limited", "limited", "sent", "sent"]
    assert all(r["invite_link"] for r in results)
    assert single.status_code == 200 and single.json()["email_status"] == "limited" and single.json()["invite_link"]
    assert send.call_count == 2  # nothing past the cap reached the mail server
    assert len(admin.get("/orgs/acme/invitations").json()) == 5


def test_the_email_cap_is_per_org_and_does_not_apply_without_send_email(db, acme_org, monkeypatch):
    monkeypatch.setattr("src.routers.invitations._MAX_INVITE_EMAILS_PER_HOUR", 1)
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email") as send:
        # Plain invitations never count against the email cap.
        for address in ("p1@acme.com", "p2@acme.com", "p3@acme.com"):
            assert admin.post("/orgs/acme/invitations", json={"email": address}).json()["email_status"] is None
        assert admin.post("/orgs/acme/invitations", json={"email": "x@acme.com", "send_email": True}).json()["email_status"] == "sent"
    assert send.call_count == 1


def test_a_slow_mail_server_cannot_hold_a_bulk_request_past_its_delivery_budget(db, acme_org, monkeypatch):
    import threading
    import time

    monkeypatch.setattr("src.routers.invitations._EMAIL_BUDGET_SECONDS", 0.1)
    monkeypatch.setattr("src.routers.invitations._EMAIL_PARALLEL_SENDS", 2)
    calls = []
    release, finished = threading.Event(), threading.Semaphore(0)

    def slow_send(to, *_a, **_k):
        calls.append(to)
        if len(calls) > 1:  # the first (the probe) answers at once; the rest hang until released
            release.wait(10)
            finished.release()

    admin = _client(db, acme_org["admin"])
    started = time.monotonic()
    with _smtp_on(), patch("src.services.email.send_email", side_effect=slow_send):
        resp = admin.post(
            "/orgs/acme/invitations/bulk",
            json={"emails": ["a@acme.com", "b@acme.com", "c@acme.com", "d@acme.com", "e@acme.com"], "send_email": True},
        )
    assert time.monotonic() - started < 0.5  # answered at the budget, not after every send
    results = resp.json()["results"]
    assert [r["status"] for r in results] == ["created"] * 5 and all(r["invite_link"] for r in results)
    # a: sent alone; b, c: running when time ran out; d, e: never started.
    assert [r["email_status"] for r in results] == ["sent", "unconfirmed", "unconfirmed", "limited", "limited"]
    release.set()  # let the abandoned sends (b and c) finish before the patch is removed
    assert all(finished.acquire(timeout=10) for _ in range(2))


def test_a_transport_failure_mid_bulk_stops_the_queued_sends(db, acme_org, monkeypatch):
    import smtplib

    monkeypatch.setattr("src.routers.invitations._EMAIL_PARALLEL_SENDS", 1)  # strict order
    calls = []

    def send(to, *_a, **_k):
        calls.append(to)
        if len(calls) == 2:
            raise smtplib.SMTPException("connection lost")

    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email", side_effect=send):
        resp = admin.post(
            "/orgs/acme/invitations/bulk",
            json={"emails": ["a@acme.com", "b@acme.com", "c@acme.com", "d@acme.com"], "send_email": True},
        )
    results = resp.json()["results"]
    assert [r["email_status"] for r in results] == ["sent", "failed", "failed", "failed"]
    assert all(r["invite_link"] for r in results)
    assert calls == ["a@acme.com", "b@acme.com"]  # c and d never reached SMTP


def test_an_unexpected_error_while_emailing_still_returns_the_invitation_and_link(db, acme_org):
    admin = _client(db, acme_org["admin"])
    with _smtp_on(), patch("src.services.email.send_email", side_effect=RuntimeError("boom")):
        resp = admin.post("/orgs/acme/invitations", json={"email": "bob@acme.com", "send_email": True})
    assert resp.status_code == 200
    assert resp.json()["email_status"] == "failed" and resp.json()["invite_link"]


def test_a_slow_first_send_counts_against_the_same_bulk_budget(db, acme_org, monkeypatch):
    import threading
    import time

    monkeypatch.setattr("src.routers.invitations._EMAIL_BUDGET_SECONDS", 0.1)
    release, finished = threading.Event(), threading.Semaphore(0)

    def slow_send(*_a, **_k):
        release.wait(10)
        finished.release()

    admin = _client(db, acme_org["admin"])
    started = time.monotonic()
    with _smtp_on(), patch("src.services.email.send_email", side_effect=slow_send):
        resp = admin.post(
            "/orgs/acme/invitations/bulk", json={"emails": ["a@acme.com", "b@acme.com", "c@acme.com"], "send_email": True}
        )
    assert time.monotonic() - started < 0.5
    results = resp.json()["results"]
    assert all(r["invite_link"] for r in results)
    assert [r["email_status"] for r in results] == ["unconfirmed", "limited", "limited"]
    release.set()  # let the abandoned send finish before the patch is removed
    assert finished.acquire(timeout=10)


# --- GET /invitations/mine (#1023) ---

def _invite(db, acme_org, email):
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": email})
    assert resp.status_code == 200
    return resp.json()["invitation"]


def test_mine_lists_the_verified_callers_pending_invitations_with_a_working_token(db, acme_org):
    invitation = _invite(db, acme_org, "bob@acme.com")
    token = db.query(Invitation).filter(Invitation.id == invitation["id"]).one().token
    _invite(db, acme_org, "carol@acme.com")  # someone else's: never listed

    resp = _client(db, acme_org["invitee"]).get("/invitations/mine")

    assert resp.status_code == 200
    [mine] = resp.json()
    assert mine["org_login"] == "acme" and mine["token"] == token
    assert _client(db, acme_org["invitee"]).post(f"/invitations/{mine['token']}/accept").status_code == 200


def test_mine_is_empty_until_the_email_is_verified(db, acme_org):
    unverified = _make_user(db, "dave@acme.com", email_verified=False)
    _invite(db, acme_org, "dave@acme.com")

    assert _client(db, unverified).get("/invitations/mine").json() == []


def test_mine_hides_an_invitation_to_an_org_the_caller_already_belongs_to(db, acme_org):
    invitation = _invite(db, acme_org, "bob@acme.com")
    org_id = db.query(Invitation).filter(Invitation.id == invitation["id"]).one().org_id
    org_membership_repo.get_or_create(db, org_id=org_id, user_id=acme_org["invitee"].id, role="member")

    assert _client(db, acme_org["invitee"]).get("/invitations/mine").json() == []


def test_mine_excludes_expired_revoked_and_accepted_invitations(db, acme_org):
    expired = _invite(db, acme_org, "bob@acme.com")
    db.query(Invitation).filter(Invitation.id == expired["id"]).update(
        {Invitation.expires_at: datetime.now(timezone.utc) - timedelta(days=1)}
    )
    db.commit()
    assert _client(db, acme_org["invitee"]).get("/invitations/mine").json() == []

    revoked = _invite(db, acme_org, "bob@acme.com")
    assert _client(db, acme_org["admin"]).post(f"/orgs/acme/invitations/{revoked['id']}/revoke").status_code == 200
    assert _client(db, acme_org["invitee"]).get("/invitations/mine").json() == []


@pytest.mark.parametrize(("configured", "expected_days"), [("14", 14), ("0", 1), ("500", 90), ("abc", 7)])
def test_invitation_lifetime_follows_the_instance_setting_clamped(db, acme_org, configured, expected_days):
    with patch("src.repositories.invitation_repo.get_config", return_value=configured):
        invitation = invitation_repo.create(db, acme_org["org"].id, "life@e.com", acme_org["admin"].id)
        issued_for = invitation.expires_at - datetime.now(timezone.utc)
        invitation_repo.reissue(db, invitation)
        reissued_for = invitation.expires_at - datetime.now(timezone.utc)
    for span in (issued_for, reissued_for):
        assert timedelta(days=expected_days, minutes=-1) < span <= timedelta(days=expected_days)


def test_an_invitation_can_grant_admin_and_accepting_applies_it(db, acme_org):
    created = _client(db, acme_org["admin"]).post(
        "/orgs/acme/invitations", json={"email": "bob@acme.com", "role": "admin"}
    ).json()
    assert created["invitation"]["role"] == "admin"
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")

    assert resp.json() == {"org_login": "acme", "role": "admin"}
    assert org_membership_repo.get(db, acme_org["org"].id, acme_org["invitee"].id).role == "admin"
    listed = _client(db, acme_org["admin"]).get("/orgs/acme/invitations").json()
    assert [i["role"] for i in listed] == ["admin"]


def test_an_invitation_defaults_to_member_and_rejects_unknown_roles(db, acme_org):
    client = _client(db, acme_org["admin"])
    assert client.post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()["invitation"]["role"] == "member"
    assert client.post("/orgs/acme/invitations", json={"email": "x@acme.com", "role": "owner"}).status_code == 422


def test_the_role_choice_is_audited(db, acme_org):
    from src.core.db import AuditLog

    _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com", "role": "admin"})
    row = db.query(AuditLog).filter(AuditLog.action == "invitation.create").one()
    assert json.loads(row.payload)["role"] == "admin"


def test_regenerating_keeps_the_chosen_role(db, acme_org):
    client = _client(db, acme_org["admin"])
    created = client.post("/orgs/acme/invitations", json={"email": "bob@acme.com", "role": "admin"}).json()
    again = client.post(f"/orgs/acme/invitations/{created['invitation']['id']}/regenerate").json()
    assert again["invitation"]["role"] == "admin"


def test_accepting_never_changes_an_existing_membership(db, acme_org):
    # A pending admin invitation for someone who became a member in the meantime changes nothing.
    created = _client(db, acme_org["admin"]).post(
        "/orgs/acme/invitations", json={"email": "bob@acme.com", "role": "admin"}
    ).json()
    org_membership_repo.get_or_create(db, org_id=acme_org["org"].id, user_id=acme_org["invitee"].id, role="member")
    token = created["invite_link"].rsplit("/", 1)[-1]

    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")

    assert resp.json()["role"] == "member"


def test_inviting_an_existing_member_says_so_and_creates_nothing(db, acme_org):
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "Member@E.com"})

    assert resp.status_code == 409
    assert "already a member, role member, access via GitHub" in resp.json()["detail"]
    assert db.query(Invitation).count() == 0


def test_the_existing_member_note_names_their_role_and_how_they_got_access(db, acme_org):
    org_membership_repo.update_role(db, acme_org["org"].id, acme_org["member"].id, "admin")
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "member@e.com"})
    assert "role admin" in resp.json()["detail"]

    org_membership_repo.get_or_create(db, org_id=acme_org["org"].id, user_id=acme_org["invitee"].id, role="member", source="invite")
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"})
    assert "access via invitation" in resp.json()["detail"]


def test_an_unverified_account_with_access_does_not_block_an_invitation(db, acme_org):
    ghost = _make_user(db, "ghost@acme.com", email_verified=False)
    org_membership_repo.get_or_create(db, org_id=acme_org["org"].id, user_id=ghost.id, role="member")
    resp = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "ghost@acme.com"})
    assert resp.status_code == 200


def test_bulk_invite_reports_existing_members_and_applies_the_role_to_the_rest(db, acme_org):
    resp = _client(db, acme_org["admin"]).post(
        "/orgs/acme/invitations/bulk", json={"emails": ["admin@e.com", "bob@acme.com"], "role": "admin"}
    ).json()["results"]

    assert [r["status"] for r in resp] == ["already_member", "created"]
    assert resp[0]["detail"] == "already a member, role admin, access via GitHub"
    assert resp[1]["invitation"]["role"] == "admin"
    assert db.query(Invitation).count() == 1



@pytest.mark.parametrize("left", ["removed", "demoted"])
def test_an_invitation_dies_with_its_senders_admin_role(db, acme_org, left):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    token = created["invite_link"].rsplit("/", 1)[-1]
    org_id, admin_id = acme_org["org"].id, acme_org["admin"].id
    if left == "removed":
        org_membership_repo.delete(db, org_id, admin_id)
    else:
        org_membership_repo.update_role(db, org_id, admin_id, "member")

    resp = _client(db, acme_org["invitee"]).post(f"/invitations/{token}/accept")
    assert resp.status_code == 409 and "no longer an admin" in resp.json()["detail"]
    assert org_membership_repo.get(db, org_id, acme_org["invitee"].id) is None


def test_an_invitation_is_unusable_while_its_sender_is_disabled(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "new@acme.com"}).json()
    sender = db.query(User).filter(User.id == acme_org["admin"].id).one()
    assert [i.email for i in invitation_repo.list_usable_for_email(db, "new@acme.com")] == ["new@acme.com"]

    sender.disabled_at = datetime.now(timezone.utc)
    db.commit()
    invitee = _make_user(db, "new@acme.com")
    path = f"/invitations/{_token(created)}/accept"

    assert invitation_repo.list_usable_for_email(db, "new@acme.com") == []  # nor does it open registration
    assert _client(db, invitee).post(path).status_code == 409
    assert org_membership_repo.get(db, acme_org["org"].id, invitee.id) is None

    sender.disabled_at = None
    db.commit()
    assert _client(db, invitee).post(path).status_code == 200


def test_a_reissued_link_belongs_to_the_admin_who_reissued_it(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    other = User(email="second-admin@acme.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(other)
    db.commit()
    org_membership_repo.get_or_create(db, org_id=acme_org["org"].id, user_id=other.id, role="admin")
    other_out = UserOut(id=other.id, email=other.email, name=None, is_workspace_admin=False)

    resp = _client(db, other_out).post(f"/orgs/acme/invitations/{created['invitation']['id']}/regenerate")

    assert resp.status_code == 200
    assert db.query(Invitation).filter(Invitation.id == created["invitation"]["id"]).one().invited_by_user_id == other.id


def test_an_invitee_with_no_tenant_context_can_accept(db, acme_org):
    created = _client(db, acme_org["admin"]).post("/orgs/acme/invitations", json={"email": "bob@acme.com"}).json()
    # A real accept request starts with no tenant set and only the invitee's own user id.
    db.info.pop("tenant_id", None)
    db.execute(text("SELECT set_config('app.tenant_id', '', true)"))
    db.execute(text("SELECT set_config('app.user_id', :id, true)"), {"id": str(acme_org["invitee"].id)})

    assert _client(db, acme_org["invitee"]).post(f"/invitations/{_token(created)}/accept").status_code == 200


def test_only_the_verified_invitee_can_decline_and_it_cannot_then_be_accepted(db, acme_org):
    admin = _client(db, acme_org["admin"])
    token = admin.post("/orgs/acme/invitations", json={"email": "shy@example.com"}).json()["invite_link"].rsplit("/", 1)[-1]

    other = _client(db, _make_user(db, "someone-else@example.com"))
    assert other.post(f"/invitations/{token}/decline").status_code == 403
    invitee = _make_user(db, "shy@example.com", email_verified=False)
    unverified = _client(db, invitee).post(f"/invitations/{token}/decline")
    assert unverified.status_code == 403 and unverified.json()["code"] == "email_unverified"

    db.query(User).filter(User.id == invitee.id).update({"email_verified": True})
    db.commit()
    client = _client(db, invitee)
    assert client.get("/invitations/mine").json() != []
    assert client.post(f"/invitations/{token}/decline").status_code == 204
    assert client.get("/invitations/mine").json() == []
    assert client.post(f"/invitations/{token}/accept").status_code == 409
    assert client.post(f"/invitations/{token}/decline").status_code == 409
    assert client.post("/invitations/nope/decline").status_code == 404
    row = db.query(AuditLog).filter(AuditLog.action == "invitation.decline").one()
    assert row.actor == "shy@example.com"


def _invite_by(admin, email):
    return admin.post("/orgs/acme/invitations", json={"email": email}).json()


def _listed_declined(admin):
    return {row["id"]: (row["status"], row["declined"]) for row in admin.get("/orgs/acme/invitations").json()}


def test_the_list_tells_a_declined_invitation_from_a_revoked_one(db, acme_org):
    admin = _client(db, acme_org["admin"])
    older = _invite_by(admin, "bob@acme.com")
    older_id = older["invitation"]["id"]
    db.query(Invitation).filter(Invitation.id == older_id).update(
        {"expires_at": datetime.now(timezone.utc) - timedelta(hours=1)}
    )
    db.commit()
    newer_id = _invite_by(admin, "bob@acme.com")["invitation"]["id"]
    assert admin.post(f"/orgs/acme/invitations/{newer_id}/revoke").status_code == 200
    # The older one is sent again after the newer one was revoked: the decline is still its own.
    reissued = admin.post(f"/orgs/acme/invitations/{older_id}/regenerate").json()
    assert _listed_declined(admin) == {older_id: ("pending", False), newer_id: ("revoked", False)}

    assert _client(db, acme_org["invitee"]).post(f"/invitations/{_token(reissued)}/decline").status_code == 204
    assert _listed_declined(admin) == {older_id: ("revoked", True), newer_id: ("revoked", False)}


def test_a_decline_without_an_invitation_id_counts_for_the_newest_invitation_of_that_time(db, acme_org):
    admin = _client(db, acme_org["admin"])
    withdrawn = _invite_by(admin, "Bob@acme.com")
    assert admin.post(f"/orgs/acme/invitations/{withdrawn['invitation']['id']}/revoke").status_code == 200
    declined = _invite_by(admin, "bob@acme.com")
    assert admin.post(f"/orgs/acme/invitations/{declined['invitation']['id']}/revoke").status_code == 200
    later = _invite_by(admin, "bob@acme.com")
    assert admin.post(f"/orgs/acme/invitations/{later['invitation']['id']}/revoke").status_code == 200
    # The fixture's single transaction gives every row the same now(): put them in the order of the steps above.
    start = datetime.now(timezone.utc) - timedelta(hours=4)
    for hour, created in ((0, withdrawn), (1, declined), (3, later)):
        db.query(Invitation).filter(Invitation.id == created["invitation"]["id"]).update(
            {"created_at": start + timedelta(hours=hour)}
        )
    # As an older version wrote it. The API's role may add an audit row, but not change one.
    db.add(AuditLog(
        tenant_id=acme_org["org"].tenant_id, action="invitation.decline", target="acme", actor="bob@acme.com",
        payload=json.dumps({"email": "bob@acme.com"}), created_at=start + timedelta(hours=2),
    ))
    db.commit()

    assert _listed_declined(admin) == {
        withdrawn["invitation"]["id"]: ("revoked", False),
        declined["invitation"]["id"]: ("revoked", True),
        later["invitation"]["id"]: ("revoked", False),
    }
