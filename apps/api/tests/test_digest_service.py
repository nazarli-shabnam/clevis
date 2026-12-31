"""Tests for src.services.digest_service."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text

from src.repositories import org_repo, scan_results_repo, waiver_repo, waiver_request_repo
from src.services import digest_service
from src.services.notifications import notifications_url

CHECKS = [
    {"id": "organization_members_mfa_required", "title": "Org requires 2FA", "severity": "high", "status": "fail"},
    {"id": "repository_secret_scanning_enabled", "title": "Secret scanning on", "severity": "medium", "status": "pass"},
    {"id": "repository_default_branch_protection_enabled", "title": "Branch protection", "severity": "high", "status": "fail"},
]


def _set_tenant(db, tenant_id):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))


def test_build_digest_is_empty_without_any_scan(db):
    org = org_repo.get_or_create(db, github_login="digest-empty")
    _set_tenant(db, org.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-empty", period_label="weekly")
    assert content.is_empty
    assert content.latest_score is None


def test_build_digest_reports_score_delta_and_failing_checks(db):
    org = org_repo.get_or_create(db, github_login="digest-org")
    scan_results_repo.insert(db, owner="digest-org", score=60, total_checks=3, failed_checks=2, checks=CHECKS, tenant_id=org.tenant_id)
    scan_results_repo.insert(db, owner="digest-org", score=75, total_checks=3, failed_checks=2, checks=CHECKS, tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)
    db.execute(
        text(
            "INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count) "
            "VALUES (:t, 'digest-org/api', 'push', :day, 12)"
        ),
        {"t": org.tenant_id, "day": date.today()},
    )
    db.commit()
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-org", period_label="weekly")
    assert content.latest_score == 75
    assert content.previous_score == 60
    assert content.score_delta == 15
    assert content.failing_checks == ["Org requires 2FA", "Branch protection"]
    assert content.push_events_7d == 12

    text_body = digest_service.render_text(content)
    assert "75/100" in text_body
    assert "up 15" in text_body
    assert "Org requires 2FA" in text_body
    assert "12 push events" in text_body
    assert "score 75" in digest_service.render_subject(content)


def test_errored_checks_are_listed_as_risk_items(db):
    # analytics counts "error" toward failed_checks/score, so the digest must too.
    org = org_repo.get_or_create(db, github_login="digest-errored")
    scan_results_repo.insert(
        db, owner="digest-errored", score=55, total_checks=2, failed_checks=2,
        checks=[
            {"id": "a", "title": "Errored check", "severity": "high", "status": "error"},
            {"id": "b", "title": "Failed check", "severity": "high", "status": "fail"},
        ],
        tenant_id=org.tenant_id,
    )
    _set_tenant(db, org.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-errored", period_label="weekly")
    assert set(content.failing_checks) == {"Errored check", "Failed check"}


def test_build_digest_tolerates_malformed_checks_json(db):
    org = org_repo.get_or_create(db, github_login="digest-bad")
    scan_results_repo.insert(db, owner="digest-bad", score=50, total_checks=1, failed_checks=1, checks=[], tenant_id=org.tenant_id)
    db.execute(text("UPDATE scan_results SET checks_json = 'nope{' WHERE owner = 'digest-bad'"))
    db.commit()
    _set_tenant(db, org.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-bad", period_label="monthly")
    assert content.latest_score == 50
    assert content.failing_checks == []


def test_activity_window_is_seven_inclusive_days(db, monkeypatch):
    # Window is today + 6 prior days; a 6-day-old event counts, 7-day-old doesn't.
    # Freeze the clock since build_digest reads datetime.now(timezone.utc) itself,
    # to avoid a UTC-midnight rollover shifting the "6 days old" row during the test.
    fixed_now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(digest_service, "datetime", _FrozenDatetime)

    org = org_repo.get_or_create(db, github_login="digest-window-edge")
    scan_results_repo.insert(db, owner="digest-window-edge", score=90, total_checks=1, failed_checks=0, checks=[], tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)
    today = fixed_now.date()
    db.execute(
        text(
            "INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count) VALUES "
            "(:t, 'r/x', 'push', :d6, 6), (:t, 'r/x', 'push', :d7, 7)"
        ),
        {"t": org.tenant_id, "d6": today - timedelta(days=6), "d7": today - timedelta(days=7)},
    )
    db.commit()
    _set_tenant(db, org.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-window-edge", period_label="weekly")
    assert content.push_events_7d == 6


def test_old_push_events_are_outside_the_activity_window(db):
    org = org_repo.get_or_create(db, github_login="digest-stale-activity")
    scan_results_repo.insert(db, owner="digest-stale-activity", score=90, total_checks=1, failed_checks=0, checks=[], tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)
    db.execute(
        text(
            "INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count) "
            "VALUES (:t, 'r/x', 'push', :day, 99)"
        ),
        {"t": org.tenant_id, "day": (datetime.now(timezone.utc) - timedelta(days=30)).date()},
    )
    db.commit()
    _set_tenant(db, org.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-stale-activity", period_label="weekly")
    assert content.push_events_7d == 0


def test_risk_items_follow_the_scoring_policy_the_scan_was_stored_with(db):
    org = org_repo.get_or_create(db, github_login="digest-hygiene")
    hygiene = {"id": "repository_codeowners_present", "title": "CODEOWNERS", "status": "fail", "informational": True}
    real = {"id": "a", "title": "Real risk", "status": "fail"}
    # "scored" is stamped per check at scan time (analytics_service); the digest must not re-read config.
    scan_results_repo.insert(
        db, owner="digest-hygiene", score=50, total_checks=2, failed_checks=2,
        checks=[{**real, "scored": True}, {**hygiene, "scored": True}], tenant_id=org.tenant_id,
    )
    _set_tenant(db, org.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-hygiene", period_label="weekly")
    assert content.failing_checks == ["Real risk", "CODEOWNERS"]

    org2 = org_repo.get_or_create(db, github_login="digest-hygiene-off")
    scan_results_repo.insert(
        db, owner="digest-hygiene-off", score=100, total_checks=1, failed_checks=1,
        checks=[{**real, "scored": True}, {**hygiene, "scored": False}], tenant_id=org2.tenant_id,
    )
    _set_tenant(db, org2.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org2.tenant_id, org_login="digest-hygiene-off", period_label="weekly")
    assert content.failing_checks == ["Real risk"]

    # Scans stored before the stamp existed: informational checks were never scored.
    org3 = org_repo.get_or_create(db, github_login="digest-hygiene-legacy")
    scan_results_repo.insert(
        db, owner="digest-hygiene-legacy", score=50, total_checks=1, failed_checks=1,
        checks=[real, hygiene], tenant_id=org3.tenant_id,
    )
    _set_tenant(db, org3.tenant_id)
    content = digest_service.build_digest(db, tenant_id=org3.tenant_id, org_login="digest-hygiene-legacy", period_label="weekly")
    assert content.failing_checks == ["Real risk"]


def _chk(cid, status, **extra):
    return {"id": cid, "title": cid.upper(), "severity": "high", "status": status, "scored": True, **extra}


def test_digest_lists_checks_that_newly_failed_and_recovered_since_the_previous_scan(db):
    org = org_repo.get_or_create(db, github_login="digest-changes")
    before = [_chk("a", "pass"), _chk("b", "fail"), _chk("c", "fail")]
    after = [_chk("a", "fail"), _chk("b", "pass"), _chk("c", "fail")]
    scan_results_repo.insert(db, owner="digest-changes", score=33, total_checks=3, failed_checks=2, checks=before, tenant_id=org.tenant_id)
    scan_results_repo.insert(db, owner="digest-changes", score=33, total_checks=3, failed_checks=2, checks=after, tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-changes", period_label="weekly")

    assert content.newly_failing == ["A"] and content.recovered == ["B"]  # "c" kept failing: not a change
    body = digest_service.render_text(content)
    assert "Changed since the previous scan:" in body
    assert "newly failing: A" in body and "recovered: B" in body


def test_digest_leaves_out_changes_between_scans_that_are_not_comparable(db):
    org = org_repo.get_or_create(db, github_login="digest-changes-noisy")
    before = [_chk("a", "pass"), _chk("b", "pass")]
    after = [_chk("a", "error"), _chk("b", "pass")]  # an errored check: not a real regression
    scan_results_repo.insert(db, owner="digest-changes-noisy", score=100, total_checks=2, failed_checks=0, checks=before, tenant_id=org.tenant_id)
    scan_results_repo.insert(db, owner="digest-changes-noisy", score=50, total_checks=2, failed_checks=1, checks=after, tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-changes-noisy", period_label="weekly")

    assert content.newly_failing == [] and content.recovered == []
    assert "Changed since" not in digest_service.render_text(content)


def test_notifications_url_filters_by_kind_and_scopes_the_org():
    from unittest.mock import patch as _patch

    with _patch("src.services.notifications.settings.cors_origins", ["https://clevis.example"]):
        assert notifications_url("acme") == "https://clevis.example/notifications?org=acme"
        assert notifications_url("a b", kind="sla_breach", unread=True) == (
            "https://clevis.example/notifications?org=a%20b&kind=sla_breach&unread=1"
        )
    with _patch("src.services.notifications.settings.cors_origins", []):
        assert notifications_url("acme") == ""


def test_retry_keeps_the_first_legacy_recipient_cutoff_after_an_upgrade(db):
    from src.core.db import AuditLog, SecurityAlert

    org = org_repo.get_or_create(db, github_login="digest-upgrade")
    tenant = org.tenant_id
    _set_tenant(db, tenant)
    delivered = datetime.now(timezone.utc) - timedelta(hours=2)
    db.add(AuditLog(
        tenant_id=tenant, actor="system:digest", action="digest.recipient_sent", target=org.github_login,
        created_at=delivered, payload='{"to":"first@example.org"}',
    ))
    # A fix at the first send belongs to this period. One during the retry delay belongs to the next.
    for number, offset in enumerate((0, 1), start=1):
        db.add(SecurityAlert(
            tenant_id=tenant, repo="digest-upgrade/api", kind="dependabot", number=number,
            state="fixed", severity="high", created_at=delivered - timedelta(days=1),
            updated_at=delivered + timedelta(hours=offset),
        ))
    db.flush()
    retry = digest_service.build_digest(
        db, tenant_id=tenant, org_login=org.github_login, period_label="weekly",
        last_sent=delivered - timedelta(days=7),
    )
    assert retry.fixed_count == 1
    assert retry.fixes_through == delivered


def test_digest_counts_only_confirmed_fixes_since_last_delivery(db):
    from src.core.db import SecurityAlert

    org = org_repo.get_or_create(db, github_login="digest-fixes")
    tenant = org.tenant_id
    _set_tenant(db, tenant)
    scan_results_repo.insert(db, owner="digest-fixes", score=80, total_checks=1, failed_checks=0, checks=[], tenant_id=tenant)
    sent = datetime.now(timezone.utc) - timedelta(days=10)

    def alert(number, *, days=1, hours=24, severity="high", kind="dependabot", state="fixed", details=None):
        updated = sent + timedelta(days=days)
        db.add(SecurityAlert(
            tenant_id=tenant, repo="digest-fixes/api", number=number, kind=kind, severity=severity,
            state=state, details=details or {}, created_at=updated - timedelta(hours=hours), updated_at=updated,
        ))

    def render(last_sent):
        return digest_service.render_text(digest_service.build_digest(
            db, tenant_id=tenant, org_login="digest-fixes", period_label="weekly", last_sent=last_sent, interval_days=7,
        ))

    alert(1, days=0)  # Already covered by the previous digest.
    alert(2, state="dismissed")
    alert(3, details={"closed_by_sync": True})
    alert(4, state="open")
    alert(5, days=11)  # Future timestamp.
    db.flush()
    assert "Fixed since" not in render(sent)

    alert(6, severity="critical", hours=60)
    db.flush()
    assert "Fixed since" not in render(None)
    assert "Fixed since the last digest: 1 alert (1 critical), mean time to remediate 2.5 days" in render(sent)

    alert(7, kind="code_scanning", hours=24)
    alert(8, days=9, hours=12)
    db.flush()
    # Average the three lifetimes, not the two severity averages.
    assert "Fixed since the last digest: 3 alerts (1 critical), mean time to remediate 1.3 days" in render(sent)


def test_the_digest_links_its_sla_section_to_the_filtered_notifications(db):
    from unittest.mock import patch as _patch

    content = digest_service.DigestContent(
        org_login="acme", period_label="weekly", latest_score=80, previous_score=None, scanned_at=None,
        sla_breach_total=1, sla_breaches=["api #1 (critical)"],
    )
    with _patch("src.services.notifications.settings.cors_origins", ["https://clevis.example"]):
        assert "Review them: https://clevis.example/notifications?org=acme&kind=sla_breach" in digest_service.render_text(content)
    with _patch("src.services.notifications.settings.cors_origins", []):
        assert "Review them" not in digest_service.render_text(content)


def test_digest_skips_an_errored_scan_for_both_score_and_changes(db):
    org = org_repo.get_or_create(db, github_login="digest-baseline")
    for score, status in [(100, "pass"), (50, "error"), (50, "fail")]:
        scan_results_repo.insert(
            db, owner=org.github_login, score=score, total_checks=2, failed_checks=int(score < 100),
            checks=[_chk("a", status), _chk("b", "pass")], tenant_id=org.tenant_id,
        )
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login=org.github_login, period_label="weekly")
    assert content.score_delta == -50
    assert content.newly_failing == ["A"] and content.recovered == []
    body = digest_service.render_text(content)
    assert "down 50 since the last comparable scan" in body
    assert "Changed since the last comparable scan:" in body and "newly failing: A" in body


def test_digest_uses_the_newest_matching_baseline_within_ten_previous_scans(db):
    org = org_repo.get_or_create(db, github_login="digest-lookback")

    def add(score, checks):
        scan_results_repo.insert(
            db, owner=org.github_login, score=score, total_checks=len(checks),
            failed_checks=sum(c["status"] != "pass" for c in checks), checks=checks, tenant_id=org.tenant_id,
        )

    def build():
        _set_tenant(db, org.tenant_id)
        return digest_service.build_digest(db, tenant_id=org.tenant_id, org_login=org.github_login, period_label="weekly")

    add(100, [_chk("a", "pass"), _chk("b", "pass")])
    add(50, [_chk("a", "pass"), _chk("b", "fail")])
    # A newer scan of the same owner under an unrelated tenant is not a baseline.
    other = org_repo.get_or_create(db, github_login="digest-other")
    scan_results_repo.insert(
        db, owner=org.github_login, score=100, total_checks=2, failed_checks=0,
        checks=[_chk("a", "pass"), _chk("b", "pass")], tenant_id=other.tenant_id,
    )
    add(100, [_chk("other", "pass")])
    add(50, [_chk("a", "fail"), _chk("b", "pass")])
    content = build()
    assert content.score_delta == 0
    assert content.newly_failing == ["A"] and content.recovered == ["B"]

    for _ in range(10):
        add(50, [_chk("a", "error"), _chk("b", "pass")])
    add(100, [_chk("a", "pass"), _chk("b", "pass")])
    content = build()
    assert "not comparable" in digest_service.render_text(content)
    assert content.score_delta is None and content.recovered == []


def test_digest_shows_no_score_delta_against_an_errored_previous_scan(db):
    org = org_repo.get_or_create(db, github_login="digest-delta-errored")
    before = [_chk("a", "error"), _chk("b", "pass")]  # rate-limited scan: score depressed to 50
    after = [_chk("a", "pass"), _chk("b", "pass")]
    scan_results_repo.insert(db, owner="digest-delta-errored", score=50, total_checks=2, failed_checks=1, checks=before, tenant_id=org.tenant_id)
    scan_results_repo.insert(db, owner="digest-delta-errored", score=100, total_checks=2, failed_checks=0, checks=after, tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-delta-errored", period_label="weekly")

    assert content.score_delta is None
    body = digest_service.render_text(content)
    assert "Security score: 100/100 (not comparable with the previous scan" in body
    assert "up 50" not in body


def test_digest_explains_a_missing_delta_when_the_previous_scan_had_no_score(db):
    org = org_repo.get_or_create(db, github_login="digest-delta-unscored")
    # Nothing was assessed in the previous scan, so it stored no score and scored a different set of checks.
    scan_results_repo.insert(db, owner="digest-delta-unscored", score=None, total_checks=0, failed_checks=0, checks=[], tenant_id=org.tenant_id)
    scan_results_repo.insert(db, owner="digest-delta-unscored", score=100, total_checks=1, failed_checks=0, checks=[_chk("a", "pass")], tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-delta-unscored", period_label="weekly")

    body = digest_service.render_text(content)
    assert "not comparable with the previous scan" in body
    assert "first recorded scan" not in body


def test_the_digest_splits_push_events_into_people_and_bots(db):
    org = org_repo.get_or_create(db, github_login="digest-bots")
    scan_results_repo.insert(db, owner="digest-bots", score=80, total_checks=1, failed_checks=0, checks=[], tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)
    db.execute(
        text(
            "INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count, bot_count) "
            "VALUES (:t, 'digest-bots/api', 'push', :day, 10, 7), (:t, 'digest-bots/ui', 'pull_request', :day, 5, 5)"
        ),
        {"t": org.tenant_id, "day": date.today()},
    )
    db.commit()
    _set_tenant(db, org.tenant_id)

    content = digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-bots", period_label="weekly")

    assert (content.push_events_7d, content.push_events_7d_bots) == (10, 7)  # only push events count
    assert "10 push events in the last 7 days (3 by people, 7 by bots)." in digest_service.render_text(content)


def test_the_digest_says_nothing_about_bots_when_there_are_none(db):
    content = digest_service.DigestContent(
        org_login="o", period_label="weekly", latest_score=80, previous_score=None, scanned_at=None, push_events_7d=4
    )
    assert "4 push events in the last 7 days." in digest_service.render_text(content)


def test_digest_uses_cadence_only_when_delivery_predates_available_history(db):
    org = org_repo.get_or_create(db, github_login="digest-fallback")
    for score in (80, 60):
        scan_results_repo.insert(
            db, owner=org.github_login, score=score, total_checks=3,
            failed_checks=2, checks=CHECKS, tenant_id=org.tenant_id,
        )
    _set_tenant(db, org.tenant_id)
    now = datetime.now(timezone.utc)
    db.execute(
        text("UPDATE scan_results SET created_at = :ts WHERE owner = 'digest-fallback' AND score = 80"),
        {"ts": now - timedelta(days=8)},
    )

    def build(days):
        return digest_service.build_digest(
            db, tenant_id=org.tenant_id, org_login=org.github_login, period_label="weekly",
            last_sent=now - timedelta(days=10), interval_days=days,
        )

    assert "down 20 since 7 days ago" in digest_service.render_text(build(7))
    assert f"down 20 since {(now - timedelta(days=8)):%Y-%m-%d}" in digest_service.render_text(build(30))
    unavailable = digest_service.build_digest(
        db, tenant_id=org.tenant_id, org_login=org.github_login, period_label="weekly",
        last_sent=now - timedelta(hours=2), interval_days=7,
    )
    assert unavailable.score_delta is None
    assert "no comparable scan" in digest_service.render_text(unavailable)


def test_digest_uses_oldest_comparable_scan_in_period_when_previous_baseline_is_stale(db):
    org = org_repo.get_or_create(db, github_login="digest-new-basis")
    sent = datetime.now(timezone.utc) - timedelta(days=7)
    for offset, score, status in [(-90, 99, "pass"), (-1, 20, "error"), (1, 30, "error"),
                                  (2, 90, "pass"), (3, 75, "pass"), (5, 60, "fail")]:
        scan_results_repo.insert(
            db, owner=org.github_login, score=score, total_checks=1, failed_checks=int(status != "pass"),
            checks=[_chk("mfa", status)], tenant_id=org.tenant_id,
        )
        _set_tenant(db, org.tenant_id)
        db.execute(
            text("UPDATE scan_results SET created_at = :ts WHERE owner = 'digest-new-basis' AND score = :score"),
            {"ts": sent + timedelta(days=offset), "score": score},
        )
    content = digest_service.build_digest(
        db, tenant_id=org.tenant_id, org_login=org.github_login, period_label="weekly",
        last_sent=sent, interval_days=7,
    )
    assert content.previous_score == 90
    assert content.newly_failing == ["MFA"]
    assert f"down 30 since {(sent + timedelta(days=2)):%Y-%m-%d}" in digest_service.render_text(content)


def test_digest_reports_the_target_and_waivers_only_when_there_is_something(db):
    org = org_repo.get_or_create(db, github_login="digest-waivers")
    scan_results_repo.insert(db, owner="digest-waivers", score=70, total_checks=3, failed_checks=2, checks=CHECKS, tenant_id=org.tenant_id)
    _set_tenant(db, org.tenant_id)

    def build():
        return digest_service.render_text(
            digest_service.build_digest(db, tenant_id=org.tenant_id, org_login="digest-waivers", period_label="weekly")
        )

    body = build()
    assert "Target:" not in body and "Waivers:" not in body

    org.target_score = 85
    now = datetime.now(timezone.utc)
    for check_id, days in (("organization_members_mfa_required", 3), ("repository_secret_scanning_enabled", 30)):
        waiver_repo.create(
            db, tenant_id=org.tenant_id, check_id=check_id, repos=None, reason="r", owner="sec-team",
            expires_at=now + timedelta(days=days), created_by="a@e.com", expiry_warning_stage=0,
        )
    waiver_request_repo.create(
        db, tenant_id=org.tenant_id, check_id="repository_secret_scanning_enabled", repos=None, reason="secret reason",
        requested_expires_at=now + timedelta(days=10), requested_by="dev@e.com", requested_by_user_id=None,
    )
    db.commit()
    _set_tenant(db, org.tenant_id)

    body = build()
    assert "Target: 85 (15 points to go)" in body
    assert "Expiring within 7 days (1):" in body
    assert "owner sec-team, expires" in body
    assert "Requests waiting for an admin: 1" in body
    assert "dev@e.com" not in body and "secret reason" not in body

    org.target_score = 70
    db.commit()
    _set_tenant(db, org.tenant_id)
    assert "Target: 70 (met)" in build()


def test_digest_uses_utc_for_both_scan_dates_in_a_non_utc_session(db):
    org = org_repo.get_or_create(db, github_login="digest-tz")
    for day, score in [(27, 90), (28, 60)]:
        scan_results_repo.insert(
            db, owner=org.github_login, score=score, total_checks=3, failed_checks=2,
            checks=CHECKS, tenant_id=org.tenant_id,
        )
        _set_tenant(db, org.tenant_id)
        db.execute(
            text("UPDATE scan_results SET created_at = :ts WHERE owner = 'digest-tz' AND score = :score"),
            {"ts": datetime(2026, 12, day, 23, 30, tzinfo=timezone.utc), "score": score},
        )

    db.execute(text("SET LOCAL TIME ZONE 'Asia/Baku'"))
    content = digest_service.build_digest(
        db, tenant_id=org.tenant_id, org_login=org.github_login, period_label="weekly",
        last_sent=datetime(2026, 12, 26, tzinfo=timezone.utc),
    )
    rendered = digest_service.render_text(content)
    assert "Last scanned: 2026-12-28 23:30 UTC" in rendered
    assert "down 30 since 2026-12-27" in rendered
