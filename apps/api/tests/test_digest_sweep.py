"""Tests for the leadership-digest sweep."""
import json
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import text

from src.core.db import ScanResult, User
from src.repositories import org_repo, scan_results_repo, tenant_repo
from src.services import digest_sweep
from src.services.digest_sweep import run_digest_sweep


def _admin(db, tenant_id, email, verified=True):
    user = User(email=email, name=None, password_hash=None, email_verified=verified)
    db.add(user)
    db.commit()
    db.refresh(user)
    tenant_repo.get_or_create_membership(db, tenant_id=tenant_id, user_id=user.id, role="admin")
    db.commit()
    return user


def _seed_org_with_scan(db, login):
    org = org_repo.get_or_create(db, github_login=login)
    scan_results_repo.insert(
        db, owner=login, score=80, total_checks=2, failed_checks=1,
        checks=[{"id": "c", "title": "Broken thing", "severity": "high", "status": "fail"}],
        tenant_id=org.tenant_id,
    )
    return org


def _run(db, cadence="weekly", configured=True):
    with (
        patch("src.services.digest_sweep.get_config", return_value=cadence),
        patch("src.services.digest_sweep.email.is_configured", return_value=configured),
        patch("src.services.digest_sweep.email.send_email") as send,
    ):
        run_digest_sweep(db)
    return send


def _audit_rows(db, tenant_id):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    return db.execute(
        text("SELECT COUNT(*) FROM audit_logs WHERE tenant_id = :t AND action = 'digest.sent'"),
        {"t": tenant_id},
    ).scalar()


def test_cadence_off_is_a_noop(db):
    org = _seed_org_with_scan(db, "digest-sweep-off")
    _admin(db, org.tenant_id, "off-admin@e.com")
    send = _run(db, cadence="off")
    send.assert_not_called()
    assert _audit_rows(db, org.tenant_id) == 0


def test_unconfigured_smtp_is_a_noop(db):
    org = _seed_org_with_scan(db, "digest-sweep-nosmtp")
    _admin(db, org.tenant_id, "nosmtp-admin@e.com")
    send = _run(db, configured=False)
    send.assert_not_called()
    assert _audit_rows(db, org.tenant_id) == 0


def test_due_org_emails_verified_admins_and_records_an_audit_log(db):
    org = _seed_org_with_scan(db, "digest-sweep-due")
    _admin(db, org.tenant_id, "due-admin@e.com")
    _admin(db, org.tenant_id, "unverified@e.com", verified=False)

    send = _run(db)

    assert send.call_count == 1
    assert send.call_args[0][0] == "due-admin@e.com"
    assert "digest-sweep-due" in send.call_args[0][1]
    assert _audit_rows(db, org.tenant_id) == 1


def test_recently_sent_org_is_skipped(db):
    org = _seed_org_with_scan(db, "digest-sweep-recent")
    _admin(db, org.tenant_id, "recent-admin@e.com")
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    db.execute(
        text(
            "INSERT INTO audit_logs (actor, action, target, payload, tenant_id, created_at) "
            "VALUES ('system:digest', 'digest.sent', 'digest-sweep-recent', '{}', :t, :ts)"
        ),
        {"t": org.tenant_id, "ts": datetime.now(timezone.utc) - timedelta(days=2)},
    )
    db.commit()

    send = _run(db)
    send.assert_not_called()


def test_due_state_is_rechecked_after_acquiring_the_slot(db):
    # A peer replica can send and commit its digest.sent row between this sweep's
    # tenant query and slot acquisition; the recheck after try_acquire_sweep_slot
    # must catch that and not send a duplicate.
    org = _seed_org_with_scan(db, "digest-sweep-race")
    _admin(db, org.tenant_id, "race-admin@e.com")

    real_acquire = digest_sweep.try_acquire_sweep_slot

    def acquire_then_simulate_peer(session, key, tenant_id):
        got = real_acquire(session, key, tenant_id)
        if got:
            session.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
            session.execute(
                text(
                    "INSERT INTO audit_logs (actor, action, target, payload, tenant_id, created_at) "
                    "VALUES ('system:digest', 'digest.sent', 'peer', '{}', :t, now())"
                ),
                {"t": tenant_id},
            )
        return got

    with (
        patch("src.services.digest_sweep.get_config", return_value="weekly"),
        patch("src.services.digest_sweep.email.is_configured", return_value=True),
        patch("src.services.digest_sweep.email.send_email") as send,
        patch("src.services.digest_sweep.try_acquire_sweep_slot", side_effect=acquire_then_simulate_peer),
    ):
        run_digest_sweep(db)

    send.assert_not_called()
    assert _audit_rows(db, org.tenant_id) == 1  # only the peer's row, no second send


def test_org_with_no_verified_admin_is_skipped(db):
    org = _seed_org_with_scan(db, "digest-sweep-noadmin")
    _admin(db, org.tenant_id, "noadmin-unverified@e.com", verified=False)
    send = _run(db)
    send.assert_not_called()
    assert _audit_rows(db, org.tenant_id) == 0


def test_org_with_no_scan_history_is_skipped(db):
    org = org_repo.get_or_create(db, github_login="digest-sweep-noscan")
    _admin(db, org.tenant_id, "noscan-admin@e.com")
    send = _run(db)
    send.assert_not_called()
    assert _audit_rows(db, org.tenant_id) == 0


def _actions(db, tenant_id):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    return [
        r[0]
        for r in db.execute(
            text("SELECT action FROM audit_logs WHERE tenant_id = :t AND action LIKE 'digest.%' ORDER BY id"),
            {"t": tenant_id},
        )
    ]


def _run_with_sender(db, sender):
    with (
        patch("src.services.digest_sweep.get_config", return_value="weekly"),
        patch("src.services.digest_sweep.email.is_configured", return_value=True),
        patch("src.services.digest_sweep.email.send_email", side_effect=sender) as send,
    ):
        run_digest_sweep(db)
    return send


def test_a_partial_smtp_failure_is_retried_for_the_failed_recipient_only(db):
    org = _seed_org_with_scan(db, "digest-sweep-partial")
    _admin(db, org.tenant_id, "ok-admin@e.com")
    _admin(db, org.tenant_id, "flaky-admin@e.com")
    flaky = {"down": True}

    def sender(address, subject, body):
        if address == "flaky-admin@e.com" and flaky["down"]:
            raise RuntimeError("smtp blip")

    first = _run_with_sender(db, sender)
    assert sorted(c.args[0] for c in first.call_args_list) == ["flaky-admin@e.com", "ok-admin@e.com"]
    assert "digest.sent" not in _actions(db, org.tenant_id)  # the period stays open

    flaky["down"] = False
    second = _run_with_sender(db, sender)
    assert [c.args[0] for c in second.call_args_list] == ["flaky-admin@e.com"]  # nobody is emailed twice
    assert _actions(db, org.tenant_id).count("digest.sent") == 1

    third = _run_with_sender(db, sender)
    third.assert_not_called()  # the period is closed


def test_tenant_context_is_reapplied_after_each_recipient_commit(db):
    org = _seed_org_with_scan(db, "digest-sweep-rls-ctx")
    _admin(db, org.tenant_id, "a-admin@e.com")
    _admin(db, org.tenant_id, "b-admin@e.com")
    events = []
    real_acquire = digest_sweep.try_acquire_sweep_slot

    def acquire(*a, **k):
        events.append("acquire")
        return real_acquire(*a, **k)

    with (
        patch("src.services.digest_sweep.try_acquire_sweep_slot", side_effect=acquire),
        patch("src.services.digest_sweep.set_session_tenant", side_effect=lambda *a, **k: events.append("tenant")),
    ):
        _run(db)

    # every re-acquired slot (all but the initial one) is followed by the tenant context before state is re-read
    assert events[:2] == ["tenant", "acquire"]
    assert all(events[i + 1] == "tenant" for i, e in enumerate(events) if e == "acquire" and i > 1)
    assert events.count("acquire") >= 3


def test_when_every_recipient_keeps_failing_the_period_stays_open_and_is_retried_after_a_back_off(db):
    org = _seed_org_with_scan(db, "digest-sweep-giveup")
    _admin(db, org.tenant_id, "bad-mailbox@e.com")
    down = {"yes": True}

    def sender(address, subject, body):
        if down["yes"]:
            raise RuntimeError("550 no such mailbox")

    for attempt in range(1, digest_sweep.MAX_ATTEMPTS_PER_RECIPIENT + 1):
        assert _run_with_sender(db, sender).call_count == 1
        actions = _actions(db, org.tenant_id)
        assert actions.count("digest.recipient_failed") == attempt
        # Nobody was reached, so the period is never closed as "sent"; the failed round is marked instead,
        # with the last failed attempt, not earlier.
        assert "digest.sent" not in actions
        assert ("digest.failed" in actions) == (attempt == digest_sweep.MAX_ATTEMPTS_PER_RECIPIENT)

    # Within the back-off nothing is tried.
    _run_with_sender(db, sender).assert_not_called()

    # Once the back-off has passed the address gets a fresh set of attempts, and a success closes the period.
    down["yes"] = False
    with patch.object(digest_sweep, "FAILURE_BACKOFF", timedelta(seconds=-1)):
        retried = _run_with_sender(db, sender)
    assert retried.call_count == 1
    actions = _actions(db, org.tenant_id)
    assert actions.count("digest.sent") == 1 and actions.count("digest.failed") == 1


def test_is_due_treats_a_naive_timestamp_as_utc():
    now = datetime(2026, 11, 12, tzinfo=timezone.utc)
    assert digest_sweep._is_due(datetime(2026, 11, 1), now, 7)
    assert not digest_sweep._is_due(datetime(2026, 11, 11), now, 7)


def test_delivery_state_skips_audit_rows_with_an_unreadable_payload(db):
    org = _seed_org_with_scan(db, "digest-sweep-badpayload")
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    for payload in ("not json", '{"to": "Ok@E.com"}'):
        db.execute(
            text(
                "INSERT INTO audit_logs (actor, action, target, payload, tenant_id, created_at) "
                "VALUES ('system:digest', 'digest.recipient_sent', 't', :p, :t, now())"
            ),
            {"p": payload, "t": org.tenant_id},
        )

    done, failures = digest_sweep._delivery_state(db, org.tenant_id, None)

    assert done == {"ok@e.com"}
    assert failures == {}


def test_delivery_stops_when_a_peer_closes_the_period_midway(db):
    org = _seed_org_with_scan(db, "digest-sweep-peerclose")
    _admin(db, org.tenant_id, "a-admin@e.com")
    _admin(db, org.tenant_id, "b-admin@e.com")

    def sender(address, subject, body):
        # A peer replica finishes the period while this one is partway through the recipient list.
        db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
        db.execute(
            text(
                "INSERT INTO audit_logs (actor, action, target, payload, tenant_id, created_at) "
                "VALUES ('system:digest', 'digest.sent', 'peer', '{}', :t, now())"
            ),
            {"t": org.tenant_id},
        )

    send = _run_with_sender(db, sender)

    assert send.call_count == 1  # the second recipient is left to the peer
    assert _actions(db, org.tenant_id).count("digest.sent") == 1


def test_delivery_is_abandoned_when_the_slot_is_lost_between_recipients(db):
    org = _seed_org_with_scan(db, "digest-sweep-slotlost")
    _admin(db, org.tenant_id, "a-admin@e.com")
    _admin(db, org.tenant_id, "b-admin@e.com")
    real_acquire = digest_sweep.try_acquire_sweep_slot
    calls = {"n": 0}

    def acquire_once(session, key, tenant_id):
        calls["n"] += 1
        return real_acquire(session, key, tenant_id) if calls["n"] == 1 else False

    with (
        patch("src.services.digest_sweep.get_config", return_value="weekly"),
        patch("src.services.digest_sweep.email.is_configured", return_value=True),
        patch("src.services.digest_sweep.email.send_email") as send,
        patch("src.services.digest_sweep.try_acquire_sweep_slot", side_effect=acquire_once),
    ):
        run_digest_sweep(db)

    assert send.call_count == 1  # a peer holds the slot now, so the rest is its job
    assert "digest.sent" not in _actions(db, org.tenant_id)


def test_weekly_digest_does_not_slide_earlier_each_cycle():
    # Hourly polls over ten weeks: after the first send, every send lands on the same weekday and the gap
    # never shrinks below 6 days (the old 12h-per-cycle grace compounded to ~6.5, then 6.0, 5.5 ...).
    start = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)  # a Monday
    last, sends, now = None, [], start
    while now < start + timedelta(weeks=10):
        if digest_sweep._is_due(last, now, 7):
            last = now
            sends.append(now)
        now += timedelta(hours=1)
    assert len(sends) == 11  # the first, then exactly one per week
    assert all(b - a >= timedelta(days=6) for a, b in zip(sends, sends[1:]))
    assert len({s.weekday() for s in sends[1:]}) == 1 and len({s.hour for s in sends[1:]}) == 1


def test_weekly_digest_includes_midweek_drop_and_skips_incomparable_baseline(db):
    org = org_repo.get_or_create(db, github_login="digest-midweek")
    _admin(db, org.tenant_id, "weekly-admin@e.com")
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    sent = datetime.now(timezone.utc) - timedelta(days=8)
    db.execute(
        text(
            "INSERT INTO audit_logs (actor, action, target, payload, tenant_id, created_at) "
            "VALUES ('system:digest', 'digest.sent', 'digest-midweek', '{}', :t, :ts)"
        ),
        {"t": org.tenant_id, "ts": sent},
    )
    for offset, score, status in [(-2, 90, "pass"), (-1, 0, "error"), (3, 60, "fail"), (6, 60, "fail")]:
        db.add(ScanResult(
            tenant_id=org.tenant_id, owner="digest-midweek", score=score, total_checks=1,
            failed_checks=int(status != "pass"), created_at=sent + timedelta(days=offset),
            checks_json=json.dumps([{"id": "mfa", "title": "Require MFA", "status": status, "severity": "high"}]),
        ))
    db.commit()

    body = _run(db).call_args[0][2]
    assert "down 30 since the previous digest" in body
    assert "Changed since the previous digest:" in body
    assert "newly failing: Require MFA" in body


def test_fixes_during_delivery_roll_into_the_next_digest_even_after_a_retry(db):
    from src.core.db import AuditLog, SecurityAlert
    from src.services import digest_service

    org = _seed_org_with_scan(db, "digest-in-flight")
    tenant = org.tenant_id
    _admin(db, tenant, "first@e.com")
    _admin(db, tenant, "retry@e.com")
    db.execute(text(f"SET app.tenant_id = {int(tenant)}"))
    sent = datetime.now(timezone.utc) - timedelta(days=8)
    cutoff = sent - timedelta(minutes=10)
    db.add(AuditLog(
        tenant_id=tenant, actor="system:digest", action="digest.sent", target=org.github_login,
        created_at=sent, payload=json.dumps({"fixes_through": cutoff.isoformat()}),
    ))

    def fix(number, when):
        db.add(SecurityAlert(
            tenant_id=tenant, repo="digest-in-flight/api", kind="dependabot", severity="critical",
            number=number, state="fixed", created_at=when - timedelta(days=2), updated_at=when,
        ))

    fix(1, cutoff)  # Included in the previous digest.
    fix(2, cutoff + timedelta(seconds=1))  # Fixed before delivery finished.
    db.commit()

    def fail_once(address, subject, body):
        if address == "retry@e.com":
            raise RuntimeError("SMTP unavailable")

    first = _run_with_sender(db, fail_once)
    line = "Fixed since the last digest: 1 alert (1 critical)"
    assert first.call_count == 2 and all(line in call.args[2] for call in first.call_args_list)
    first_cutoff = json.loads(db.query(AuditLog).filter_by(
        tenant_id=tenant, action="digest.recipient_sent",
    ).one().payload)["fixes_through"]
    fix(3, datetime.now(timezone.utc))
    db.commit()
    retry = _run(db)
    assert retry.call_count == 1 and line in retry.call_args[0][2]

    closed = db.query(AuditLog).filter_by(tenant_id=tenant, action="digest.sent").order_by(AuditLog.id.desc()).first()
    assert json.loads(closed.payload)["fixes_through"] == first_cutoff
    following = digest_service.build_digest(
        db, tenant_id=tenant, org_login=org.github_login, period_label="weekly", last_sent=closed.created_at,
    )
    assert following.fixed_count == 1  # The fix during the retry belongs to the next period.


def test_digest_uses_delivery_time_for_legacy_or_unreadable_cutoffs():
    from src.services.digest_service import _fixes_through

    sent = datetime.now(timezone.utc)
    for payload in (None, "{}", "invalid", '{"fixes_through":null}', '{"fixes_through":"2026-01-01"}'):
        assert _fixes_through(payload, sent) == sent


def test_a_chosen_weekday_hour_and_time_zone_move_the_due_moment():
    berlin = digest_sweep.Schedule(weekday=0, hour=9, tz=ZoneInfo("Europe/Berlin"))  # Mondays 09:00
    last = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)  # a Monday
    # Due the next Monday at 09:00 Berlin (08:00 UTC in winter), not at midnight UTC.
    assert digest_sweep.next_due_at(last, 7, datetime(2026, 11, 9, 7, 59, tzinfo=timezone.utc), berlin) == datetime(
        2026, 11, 9, 8, 0, tzinfo=timezone.utc
    )
    assert digest_sweep._is_due(last, datetime(2026, 11, 9, 8, 0, tzinfo=timezone.utc), 7, berlin)
    # A missed slot is still sent afterwards rather than waiting another week.
    assert digest_sweep._is_due(last, datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc), 7, berlin)
    # The first digest of an org waits for the chosen day too.
    assert not digest_sweep._is_due(None, datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc), 7, berlin)
    assert digest_sweep._is_due(None, datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc), 7, berlin)


def test_the_default_schedule_is_midnight_utc_of_the_due_day():
    last = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
    now = datetime(2026, 11, 3, tzinfo=timezone.utc)
    assert digest_sweep.next_due_at(last, 7, now) == datetime(2026, 11, 9, tzinfo=timezone.utc)
    assert digest_sweep._is_due(None, now, 7)


def test_a_late_send_does_not_skip_the_next_chosen_weekday():
    mondays = digest_sweep.Schedule(weekday=0)
    sent_tuesday = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)  # Monday's digest, delivered late
    assert digest_sweep.next_due_at(sent_tuesday, 7, sent_tuesday, mondays) == datetime(2026, 11, 16, tzinfo=timezone.utc)


def test_a_first_digest_that_misses_its_hour_by_a_little_still_goes_out():
    late_hour = digest_sweep.Schedule(hour=23)
    assert digest_sweep._is_due(None, datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc), 7, late_hour)  # 2 h after
    assert not digest_sweep._is_due(None, datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc), 7, late_hour)


def test_a_send_just_after_midnight_does_not_shift_a_late_evening_cycle():
    late = digest_sweep.Schedule(hour=23)
    sent = datetime(2026, 3, 3, 0, 10, tzinfo=timezone.utc)  # the slot of the 2nd, landed on the 3rd
    assert digest_sweep.next_due_at(sent, 7, sent, late) == datetime(2026, 3, 9, 23, tzinfo=timezone.utc)


def test_a_recorded_slot_keeps_a_schedule_change_from_sending_early():
    sunday, mondays = datetime(2026, 11, 1, 0, 5, tzinfo=timezone.utc), digest_sweep.Schedule(weekday=0)
    assert digest_sweep.next_due_at(sunday, 7, sunday, mondays, sunday.date()) == datetime(2026, 11, 9, tzinfo=timezone.utc)


def test_a_late_send_is_recorded_against_the_slot_it_was_for():
    late_hour = digest_sweep.Schedule(weekday=None, hour=23)
    now = datetime(2026, 11, 10, 8, tzinfo=timezone.utc)  # Monday's 23:00 slot, picked up 9 h late
    previous = datetime(2026, 11, 2, 23, tzinfo=timezone.utc)
    assert digest_sweep._sending_slot(previous, 7, now, late_hour, previous.date()).isoformat() == "2026-11-09"
    weeks_late = datetime(2026, 11, 25, tzinfo=timezone.utc)
    assert digest_sweep._sending_slot(previous, 7, weeks_late, late_hour, previous.date()).isoformat() == "2026-11-23"


def test_monthly_on_a_weekday_is_four_weeks_not_five():
    monday, mondays = datetime(2026, 11, 2, tzinfo=timezone.utc), digest_sweep.Schedule(weekday=0)
    assert digest_sweep.next_due_at(monday, 30, monday, mondays, monday.date()) == datetime(2026, 11, 30, tzinfo=timezone.utc)


def test_peer_first_success_sets_cutoff_after_failed_delivery(db):
    from src.core.db import AuditLog, SecurityAlert

    org = _seed_org_with_scan(db, "digest-peer")
    tenant = org.tenant_id
    _admin(db, tenant, "a@e.com")
    _admin(db, tenant, "b@e.com")
    db.execute(text(f"SET app.tenant_id = {int(tenant)}"))
    db.add(AuditLog(
        tenant_id=tenant, actor="system:digest", action="digest.sent", target=org.github_login,
        created_at=datetime.now(timezone.utc) - timedelta(days=8), payload="{}",
    ))
    db.commit()
    acquire = digest_sweep.try_acquire_sweep_slot
    failed = None
    peer_cutoff = None

    def send(address, subject, body):
        nonlocal failed
        if failed is None:
            failed = address
            raise RuntimeError("first delivery failed")

    def reacquire(*args, **kwargs):
        nonlocal peer_cutoff
        if failed and peer_cutoff is None:
            # A peer succeeds for the failed address after another alert was fixed.
            fixed = datetime.now(timezone.utc)
            peer_cutoff = fixed.isoformat()
            db.add(SecurityAlert(
                tenant_id=tenant, repo="digest-peer/api", kind="dependabot", severity="critical",
                number=1, state="fixed", created_at=fixed - timedelta(days=2), updated_at=fixed,
            ))
            db.add(AuditLog(
                tenant_id=tenant, actor="system:digest", action="digest.recipient_sent", target=org.github_login,
                payload=json.dumps({"to": failed, "fixes_through": peer_cutoff}),
            ))
            db.commit()
        return acquire(*args, **kwargs)

    with patch("src.services.digest_sweep.try_acquire_sweep_slot", side_effect=reacquire):
        emails = _run_with_sender(db, send)
    assert emails.call_count == 2
    assert emails.call_args.args[0] != failed
    assert "Fixed since the last digest: 1 alert (1 critical)" in emails.call_args.args[2]
    rows = db.query(AuditLog).filter(
        AuditLog.tenant_id == tenant, AuditLog.action.in_(["digest.recipient_sent", "digest.sent"]),
    ).order_by(AuditLog.id).all()
    assert [row.action for row in rows[1:]] == ["digest.recipient_sent", "digest.recipient_sent", "digest.sent"]
    assert all(json.loads(row.payload)["fixes_through"] == peer_cutoff for row in rows[1:])
