"""The once-only reminder email for an invitation that is about to expire (#1527)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src.core.db import User
from src.repositories import audit_repo, invitation_repo, org_membership_repo, org_repo
from src.services import invitation_reminder_sweep as sweep


def _invite(db, org_id, address, inviter_id, *, emailed=True):
    """An invitation plus the audit row the create route writes for it."""
    invitation = invitation_repo.create(db, org_id, address, inviter_id)
    audit_repo.write(
        db, "admin@example.com", "invitation.create", "acme",
        {"email": address, **({"email_requested": True} if emailed else {})},
        tenant_id=invitation.tenant_id,
    )
    return invitation


@pytest.fixture()
def invitation(db):
    inviter = User(id=1, email="admin@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(inviter)
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=inviter.id, role="admin")
    return _invite(db, org.id, "new@example.com", inviter.id)


def _expires_in(db, invitation, delta):
    invitation.expires_at = datetime.now(timezone.utc) + delta
    invitation.reminder_sent_at = None
    db.commit()


def _run(db, *, configured=True):
    with patch.object(sweep.email, "is_configured", return_value=configured), patch.object(
        sweep.email, "send_invitation_reminder_email"
    ) as send:
        sweep.run_invitation_reminder_sweep(db)
    return send


def test_an_invitation_in_its_last_day_is_reminded_exactly_once(db, invitation):
    _expires_in(db, invitation, timedelta(hours=12))

    first = _run(db)
    second = _run(db)

    first.assert_called_once()
    address, org_login, link = first.call_args.args
    assert (address, org_login) == ("new@example.com", "acme") and link.endswith(f"/invite/{invitation.token}")
    second.assert_not_called()
    db.refresh(invitation)
    assert invitation.reminder_sent_at is not None


def test_no_reminder_for_an_invitation_whose_sender_is_disabled(db, invitation):
    _expires_in(db, invitation, timedelta(hours=12))
    db.query(User).filter(User.id == invitation.invited_by_user_id).one().disabled_at = datetime.now(timezone.utc)
    db.commit()

    _run(db).assert_not_called()


def test_an_invitation_with_more_than_a_day_left_or_already_lapsed_is_left_alone(db, invitation):
    _expires_in(db, invitation, timedelta(days=3))
    assert not _run(db).called
    _expires_in(db, invitation, timedelta(hours=-1))
    assert not _run(db).called


def test_only_the_non_member_is_reminded_once(db, invitation, caplog):
    member = User(id=4, email="existing@example.com", name=None, password_hash=None, is_workspace_admin=False, email_verified=True)
    db.add(member)
    db.commit()
    org_membership_repo.get_or_create(db, org_id=invitation.org_id, user_id=member.id, role="member")
    existing = _invite(db, invitation.org_id, member.email, invitation.invited_by_user_id)
    _expires_in(db, existing, timedelta(hours=12))
    _expires_in(db, invitation, timedelta(hours=12))

    first = _run(db)
    second = _run(db)

    first.assert_called_once()
    assert first.call_args.args[0] == invitation.email
    second.assert_not_called()
    assert not any(record.exc_info for record in caplog.records if record.name == sweep.__name__)
    db.refresh(existing)
    assert existing.reminder_sent_at is not None


def test_a_failed_membership_lookup_does_not_stop_the_next_reminder(db, invitation):
    other = _invite(db, invitation.org_id, "other@example.com", invitation.invited_by_user_id)
    _expires_in(db, invitation, timedelta(hours=12))
    _expires_in(db, other, timedelta(hours=12))

    with patch.object(invitation_repo, "existing_member_note", side_effect=[RuntimeError("lookup failed"), None]) as lookup:
        send = _run(db)

    assert lookup.call_count == 2
    send.assert_called_once()
    assert send.call_args.args[0] == lookup.call_args_list[1].args[2]


def test_a_link_the_admin_shares_privately_is_not_emailed_until_they_resend(db, invitation):
    private = _invite(db, invitation.org_id, "private@example.com", invitation.invited_by_user_id, emailed=False)
    _expires_in(db, private, timedelta(hours=12))
    assert not _run(db).called

    audit_repo.write(
        db, "admin@example.com", "invitation.resend", "acme", {"email": private.email}, tenant_id=private.tenant_id
    )
    _expires_in(db, private, timedelta(hours=12))
    assert _run(db).call_args.args[0] == private.email


def test_a_regenerated_link_is_not_emailed(db, invitation):
    audit_repo.write(
        db, "admin@example.com", "invitation.create", "acme",
        {"email": invitation.email, "email_requested": True}, tenant_id=invitation.tenant_id,
    )
    audit_repo.write(
        db, "admin@example.com", "invitation.regenerate", "acme", {"email": invitation.email},
        tenant_id=invitation.tenant_id,
    )
    _expires_in(db, invitation, timedelta(hours=12))

    assert not _run(db).called


def test_nothing_is_sent_or_stamped_without_smtp(db, invitation):
    _expires_in(db, invitation, timedelta(hours=12))

    assert not _run(db, configured=False).called

    db.refresh(invitation)
    assert invitation.reminder_sent_at is None
    assert _run(db).called  # SMTP configured later: the reminder is still owed


def test_a_reissued_invitation_is_owed_a_reminder_again(db, invitation):
    _expires_in(db, invitation, timedelta(hours=12))
    _run(db)

    invitation_repo.reissue(db, invitation)
    db.commit()

    assert invitation.reminder_sent_at is None


def test_a_one_day_lifetime_owes_no_reminder(db):
    inviter = User(id=2, email="a2@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(inviter)
    db.commit()
    org = org_repo.get_or_create(db, github_login="globex")
    with patch.object(invitation_repo, "lifetime_days", return_value=1):
        invitation = invitation_repo.create(db, org.id, "x@example.com", inviter.id)

    assert invitation.reminder_sent_at is not None


def test_a_tenant_whose_slot_another_replica_holds_is_skipped(db, invitation):
    _expires_in(db, invitation, timedelta(hours=12))

    with patch.object(sweep, "try_acquire_sweep_slot", return_value=False):
        assert not _run(db).called

    db.refresh(invitation)
    assert invitation.reminder_sent_at is None


def test_a_failing_email_does_not_stop_the_sweep_and_the_marker_stays(db, invitation):
    _expires_in(db, invitation, timedelta(hours=12))

    with patch.object(sweep.email, "is_configured", return_value=True), patch.object(
        sweep.email, "send_invitation_reminder_email", side_effect=RuntimeError("smtp down")
    ) as send:
        sweep.run_invitation_reminder_sweep(db)

    send.assert_called_once()
    db.refresh(invitation)
    assert invitation.reminder_sent_at is not None  # best effort: never mailed twice


def test_an_error_in_one_tenant_is_logged_and_does_not_escape(db, invitation):
    with patch.object(sweep.email, "is_configured", return_value=True), patch.object(
        sweep, "try_acquire_sweep_slot", side_effect=RuntimeError("boom")
    ):
        sweep.run_invitation_reminder_sweep(db)  # must not raise


def test_the_reminder_email_names_the_org_and_carries_the_link():
    with patch.object(sweep.email, "send_email") as send:
        sweep.email.send_invitation_reminder_email("new@example.com", "acme", "https://x.example/invite/t")

    to, subject, body = send.call_args.args
    assert to == "new@example.com" and "acme" in subject and "https://x.example/invite/t" in body


def test_an_invitation_revoked_after_the_marker_was_committed_is_not_reminded(db, invitation):
    _expires_in(db, invitation, timedelta(hours=3))
    second = invitation_repo.create(db, invitation.org_id, "other@example.com", invitation.invited_by_user_id)
    _expires_in(db, second, timedelta(hours=3))
    addresses = {invitation.email: second, second.email: invitation}

    def revoke_the_other(address, *_args):
        addresses[address].status = "revoked"
        db.commit()

    with patch.object(sweep.email, "is_configured", return_value=True), patch.object(
        sweep.email, "send_invitation_reminder_email", side_effect=revoke_the_other
    ) as send:
        sweep.run_invitation_reminder_sweep(db)

    assert send.call_count == 1
