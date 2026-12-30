"""Membership-change alerts (#1516): the sweep reads membership.* audit rows once, from a cursor kept in the audit log."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import event

from src.core.db import AuditLog, User
from src.repositories import notification_repo, org_repo
from src.services import notifications
from src.services.membership_alert_sweep import CURSOR_ACTION, run_membership_alert_sweep, run_repository_alert_sweep

OLD = datetime.now(timezone.utc) - timedelta(minutes=10)


@pytest.fixture()
def org(db):
    return org_repo.get_or_create(db, github_login="acme-m")


def _row(db, org, action, *, payload=None, actor="admin@m.com", target=None, created_at=OLD) -> AuditLog:
    row = AuditLog(
        actor=actor, action=action, target=target or org.github_login, payload=json.dumps(payload or {}),
        tenant_id=org.tenant_id, created_at=created_at,
    )
    db.add(row)
    db.commit()
    return row


def _sweep(db):
    with patch("src.services.membership_alert_sweep.notifications.notify_membership_changes") as notify:
        run_membership_alert_sweep(db)
    return notify


def _cursor_rows(db, org):
    return db.query(AuditLog).filter(AuditLog.tenant_id == org.tenant_id, AuditLog.action == CURSOR_ACTION).all()


def test_first_tick_remembers_where_history_ends_and_announces_none_of_it(db, org):
    _row(db, org, "membership.remove", payload={"user_id": 1, "previous_role": "member", "source": "invite"})

    assert not _sweep(db).called
    assert len(_cursor_rows(db, org)) == 1


def test_a_removal_after_the_cursor_is_announced_once_with_who_and_by_whom(db, org):
    member = User(email="gone@m.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add(member)
    db.commit()
    _sweep(db)  # first look: sets the cursor
    _row(db, org, "membership.remove", payload={"user_id": member.id, "previous_role": "member", "source": "invite"})

    notify = _sweep(db)

    assert notify.call_count == 1
    (_, tenant_id, org_login, changes), kwargs = notify.call_args.args, notify.call_args.kwargs
    assert (tenant_id, org_login) == (org.tenant_id, "acme-m") and kwargs["actor"] == "system:membership_alerts"
    assert changes[0]["subject"] == "gone@m.com" and changes[0]["by"] == "admin@m.com"
    assert changes[0]["previous_role"] == "member" and changes[0]["source"] == "invite"
    assert not _sweep(db).called  # the cursor moved: nothing is announced twice


def test_worker_and_oauth_rows_name_the_member_and_a_refused_last_admin_revoke_is_included(db, org):
    _sweep(db)
    _row(db, org, "membership.github_revoked", actor="github-reconcile", target="octocat", payload={"previous_role": "admin", "reason": "member_removed"})
    _row(db, org, "membership.github_revoke_refused", actor="boss@m.com", payload={"reason": "sign_in", "refused": "last_admin"})

    changes = _sweep(db).call_args.args[3]

    assert [(c["subject"], c["action"]) for c in changes] == [
        ("octocat", "membership.github_revoked"),
        ("boss@m.com", "membership.github_revoke_refused"),
    ]
    assert "last admin" in changes[1]["detail"]


def test_reconcile_alerts_resolve_github_ids_without_changing_the_audit_target(db, org):
    db.add_all([
        User(email="old@m.com", github_user_id=111, github_login="oldowner"),
        User(email="member@m.com", github_user_id=222),
    ])
    db.commit()
    _sweep(db)
    cases = [
        ("membership.github_revoked", "github_user:111", "oldowner"),
        ("membership.github_demoted", "github_user:222", "member@m.com"),
        ("membership.github_revoke_refused", "github_user:111", "oldowner"),
        ("membership.github_demote_refused", "github_user:222", "member@m.com"),
        ("membership.github_revoked", "github_user:0111", "oldowner"),
        ("membership.github_revoked", "github_user:333", "github_user:333"),
        ("membership.github_revoked", "github_user:bad", "github_user:bad"),
        ("membership.github_revoked", "github_user:9223372036854775808", "github_user:9223372036854775808"),
    ]
    rows = [
        _row(db, org, action, actor="github-reconcile", target=target, payload={"reason": "reconcile"})
        for action, target, _ in cases
    ]

    _row(db, org, "membership.github_revoked", actor="another-actor", target="github_user:111")
    lookups = []

    def record(conn, cursor, statement, *args):
        if "users.github_user_id" in statement:
            lookups.append(statement)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        changes = _sweep(db).call_args.args[3]
    finally:
        event.remove(bind, "before_cursor_execute", record)

    assert len(lookups) == 1
    assert [c["subject"] for c in changes] == [subject for _, _, subject in cases] + ["github_user:111"]
    db.expire_all()
    assert [row.target for row in rows] == [target for _, target, _ in cases]

def test_a_refusal_repeated_on_the_next_tick_is_announced_once(db, org):
    _sweep(db)  # cursor
    _row(db, org, "membership.github_revoke_refused", actor="github-reconcile", target="github_user:111")

    assert [c["action"] for c in _sweep(db).call_args.args[3]] == ["membership.github_revoke_refused"]

    # The reconcile writes the same refusal again while the last admin is still absent from GitHub's roster.
    _row(db, org, "membership.github_revoke_refused", actor="github-reconcile", target="github_user:111")
    assert not _sweep(db).called


def test_a_membership_change_in_between_makes_the_next_refusal_announced_again(db, org):
    _sweep(db)
    _row(db, org, "membership.github_revoke_refused", actor="github-reconcile", target="github_user:111")
    _sweep(db)
    _row(db, org, "membership.github_revoked", actor="github-reconcile", target="github_user:111")
    _row(db, org, "membership.github_revoke_refused", actor="github-reconcile", target="github_user:111")

    changes = _sweep(db).call_args.args[3]

    assert [c["action"] for c in changes] == ["membership.github_revoked", "membership.github_revoke_refused"]


def test_sign_in_refusals_of_two_members_are_each_announced_once(db, org):
    # The sign-in path targets the org and names the member as the actor, so both admins share the target.
    _sweep(db)
    _row(db, org, "membership.github_revoke_refused", actor="a@m.com", payload={"reason": "sign_in", "refused": "last_admin"})
    _row(db, org, "membership.github_revoke_refused", actor="b@m.com", payload={"reason": "sign_in", "refused": "last_admin"})

    assert [c["subject"] for c in _sweep(db).call_args.args[3]] == ["a@m.com", "b@m.com"]

    for who in ("a@m.com", "b@m.com"):
        _row(db, org, "membership.github_revoke_refused", actor=who, payload={"reason": "sign_in", "refused": "last_admin"})
    assert not _sweep(db).called


def test_a_grant_advances_the_cursor_without_an_alert_and_a_fresh_row_waits_for_the_next_tick(db, org):
    _sweep(db)
    _row(db, org, "membership.github_granted", payload={"role": "admin"})
    _row(db, org, "membership.remove", payload={"user_id": 99999}, created_at=datetime.now(timezone.utc))

    assert not _sweep(db).called  # the grant is not an alert, and the new removal is still settling

    # The cursor stops at the grant, before the unsettled removal.
    through = max(json.loads(r.payload)["through_id"] for r in _cursor_rows(db, org))
    assert db.query(AuditLog).filter(AuditLog.action == "membership.remove", AuditLog.id > through).count() == 1


def test_subscribed_destinations_get_the_message_and_others_do_not(db, org):
    notification_repo.create(
        db, tenant_id=org.tenant_id, kind="slack", name="on", encrypted_url="v2:x", events=["membership_changed"],
        min_score_drop=10, enabled=True,
    )
    notification_repo.create(
        db, tenant_id=org.tenant_id, kind="slack", name="off", encrypted_url="v2:y", events=["score_drop"],
        min_score_drop=10, enabled=True,
    )
    with patch("src.services.notifications.send", return_value=(True, "ok")) as send, patch(
        "src.services.notifications.allowed_emails_for", return_value=set()
    ):
        notifications.notify_membership_changes(
            db, org.tenant_id, "acme-m",
            [{"subject": "a@m.com", "by": "b@m.com", "detail": "was removed from the organization", "action": "membership.remove"}],
        )

    assert send.call_count == 1
    assert "a@m.com was removed from the organization (by b@m.com)" in str(send.call_args)


def test_a_settled_row_behind_a_younger_lower_one_waits_so_the_cursor_never_skips_it(db, org):
    _sweep(db)
    _row(db, org, "membership.remove", payload={"user_id": 99998}, created_at=datetime.now(timezone.utc))  # still settling
    later = _row(db, org, "membership.remove", payload={"user_id": 99999})  # older timestamp, higher id

    assert not _sweep(db).called  # the unsettled row ahead of it holds the whole batch back

    through = max(json.loads(r.payload)["through_id"] for r in _cursor_rows(db, org))
    assert through < later.id


def test_the_message_names_the_role_move_and_where_the_membership_came_from(db, org):
    notification_repo.create(
        db, tenant_id=org.tenant_id, kind="slack", name="on", encrypted_url="v2:x", events=["membership_changed"],
        min_score_drop=10, enabled=True,
    )
    change = {
        "subject": "a@m.com", "by": "b@m.com", "detail": "had their role changed", "action": "membership.update",
        "previous_role": "admin", "role": "member", "source": "invite",
    }
    with patch("src.services.notifications.send", return_value=(True, "ok")) as send, patch(
        "src.services.notifications.allowed_emails_for", return_value=set()
    ):
        notifications.notify_membership_changes(db, org.tenant_id, "acme-m", [change, {**change, "previous_role": "member", "role": None, "source": None}])

    text = str(send.call_args)
    assert "had their role changed (by b@m.com) [role admin to member, invite membership]" in text
    assert "(by b@m.com) [was member]" in text


def test_payload_tolerates_rows_that_are_not_a_json_object():
    from src.services.membership_alert_sweep import _payload

    assert _payload(AuditLog(payload="not json{")) == {}
    assert _payload(AuditLog(payload="[1, 2]")) == {}


def test_a_tenant_whose_sweep_slot_is_held_elsewhere_is_skipped(db, org):
    with patch("src.services.membership_alert_sweep.try_acquire_sweep_slot", return_value=False):
        run_membership_alert_sweep(db)
    assert not _cursor_rows(db, org)


def test_a_failing_notification_does_not_stop_the_sweep(db, org):
    _sweep(db)
    _row(db, org, "membership.remove", payload={"user_id": 99999, "previous_role": "member", "source": "invite"})
    with patch(
        "src.services.membership_alert_sweep.notifications.notify_membership_changes", side_effect=RuntimeError("boom")
    ):
        run_membership_alert_sweep(db)  # must not raise


def test_a_failing_tenant_iteration_is_logged_and_does_not_raise(db, org):
    with patch("src.services.membership_alert_sweep._cursor", side_effect=RuntimeError("boom")):
        run_membership_alert_sweep(db)


def test_notify_membership_changes_with_no_changes_sends_nothing(db, org):
    assert notifications.notify_membership_changes(db, org.tenant_id, "acme-m", []) is None


def test_repo_made_public_interruption_leaves_unattempted_rows_for_next_tick(db, org):
    for repo in ("acme-m/first", "acme-m/second"):
        _row(db, org, "repository.made_public", target=repo)

    class Shutdown(BaseException):
        pass

    with patch.object(notifications, "notify_repo_made_public", side_effect=Shutdown) as interrupted:
        with pytest.raises(Shutdown):
            run_repository_alert_sweep(db)
    db.rollback()  # A restarted worker cannot see uncommitted cursor writes.
    assert interrupted.call_args.args[3] == "acme-m/first"
    with patch.object(notifications, "notify_repo_made_public") as notify:
        run_repository_alert_sweep(db)
        run_repository_alert_sweep(db)
    notify.assert_called_once()
    assert notify.call_args.args[3] == "acme-m/second"


def test_repo_made_public_delivery_does_not_run_inside_membership_sweep(db, org):
    _row(db, org, "repository.made_public", target="acme-m/api")
    with patch.object(notifications, "notify_repo_made_public") as notify:
        run_membership_alert_sweep(db)
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_repo_made_public_cancelled_loop_leaves_later_claims_to_successor(db, org):
    import asyncio

    from src.services.membership_alert_loop import repository_alert_loop

    for repo in ("acme-m/first", "acme-m/second"):
        _row(db, org, "repository.made_public", target=repo)

    started = asyncio.Event()
    resume = asyncio.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def hold_first_send(*args):
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(resume.wait(), loop).result(timeout=5)

    async def run_tick(*, sweep_fn, **kwargs):
        def tick():
            try:
                sweep_fn(db)
            finally:
                loop.call_soon_threadsafe(finished.set)
        await asyncio.to_thread(tick)

    with patch("src.services.membership_alert_loop.run_sweep_loop", run_tick), patch.object(
        notifications, "notify_repo_made_public", side_effect=hold_first_send
    ) as notify:
        task = asyncio.create_task(repository_alert_loop())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            resume.set()
            await asyncio.wait_for(finished.wait(), timeout=5)
        notify.assert_called_once()
        assert notify.call_args.args[3] == "acme-m/first"
    with patch.object(notifications, "notify_repo_made_public") as successor:
        run_repository_alert_sweep(db)
    successor.assert_called_once()
    assert successor.call_args.args[3] == "acme-m/second"


def test_repo_made_public_shutdown_during_cursor_insert_leaves_event_pending(db, org):
    from threading import Event

    from src.repositories import audit_repo

    _row(db, org, "repository.made_public", target="acme-m/api")
    stop = Event()
    write = audit_repo.write

    def stop_during_insert(*args, **kwargs):
        stop.set()
        write(*args, **kwargs)

    with patch.object(audit_repo, "write", side_effect=stop_during_insert), patch.object(
        notifications, "notify_repo_made_public"
    ) as interrupted:
        run_repository_alert_sweep(db, stop=stop)
    interrupted.assert_not_called()
    with patch.object(notifications, "notify_repo_made_public") as successor:
        run_repository_alert_sweep(db)
    successor.assert_called_once()
    assert successor.call_args.args[3] == "acme-m/api"


def test_each_accepted_invitation_is_announced_once_and_old_ones_are_not_replayed(db, org):
    _row(db, org, "invitation.accept", actor="old@m.com", payload={"role": "member"})
    assert not _sweep(db).called
    _row(db, org, "invitation.accept", actor="a@m.com", payload={"role": "member"})
    _row(db, org, "invitation.accept", actor="b@m.com", payload={"role": "admin"})

    notify = _sweep(db)

    assert [[(c["subject"], c["role"]) for c in call.args[3]] for call in notify.call_args_list] == [
        [("a@m.com", "member"), ("b@m.com", "admin")],
    ]
    assert not _sweep(db).called


def test_the_accepted_invitation_message_names_the_email_and_role(db, org):
    notification_repo.create(
        db, tenant_id=org.tenant_id, kind="slack", name="on", encrypted_url="v2:x", events=["membership_changed"],
        min_score_drop=10, enabled=True,
    )
    with patch("src.services.notifications.send", return_value=(True, "ok")) as send, patch(
        "src.services.notifications.allowed_emails_for", return_value=set()
    ):
        run_membership_alert_sweep(db)
        _row(db, org, "invitation.accept", actor="new@m.com", payload={"role": "admin"})
        run_membership_alert_sweep(db)
    assert send.call_count == 1
    assert "new@m.com accepted an invitation and joined as admin." in send.call_args.args[2]


def test_a_burst_of_accepted_invitations_is_sent_a_few_per_tick_under_the_members_own_name(db, org):
    assert not _sweep(db).called
    for i in range(7):
        _row(db, org, "invitation.accept", actor=f"m{i}@m.com", target="the-old-name", payload={"role": "member"})

    first = _sweep(db)
    assert [[c["subject"] for c in call.args[3]] for call in first.call_args_list] == [[f"m{i}@m.com" for i in range(5)]]
    assert [c["subject"] for c in _sweep(db).call_args.args[3]] == ["m5@m.com", "m6@m.com"]


def test_a_failed_read_while_describing_leaves_the_change_for_the_next_tick(db, org):
    assert not _sweep(db).called
    _row(db, org, "invitation.accept", actor="a@m.com", payload={"role": "member"})

    with patch("src.services.membership_alert_sweep._describe", side_effect=RuntimeError("db")):
        assert not _sweep(db).called
    assert [c["subject"] for c in _sweep(db).call_args.args[3]] == ["a@m.com"]
