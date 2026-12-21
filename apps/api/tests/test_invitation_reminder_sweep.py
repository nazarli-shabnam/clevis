"""The once-only reminder email for an invitation that is about to expire (#1527)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src.core.db import User
from src.repositories import invitation_repo, org_repo
from src.services import invitation_reminder_sweep as sweep


@pytest.fixture()
def invitation(db):
    inviter = User(id=1, email="admin@example.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(inviter)
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    return invitation_repo.create(db, org.id, "new@example.com", inviter.id)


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


def test_an_invitation_with_more_than_a_day_left_or_already_lapsed_is_left_alone(db, invitation):
    _expires_in(db, invitation, timedelta(days=3))
    assert not _run(db).called
    _expires_in(db, invitation, timedelta(hours=-1))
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
