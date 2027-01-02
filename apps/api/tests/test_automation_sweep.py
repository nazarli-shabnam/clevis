"""Scheduled stale-PR nudges and Dependabot auto-triage (#833): the sweep's rails and the org controls."""

import json
from datetime import datetime, timedelta, timezone
from contextlib import ExitStack
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from types import SimpleNamespace
from unittest.mock import MagicMock
from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db, set_session_tenant
from src.repositories import automation_settings_repo, installation_repo, org_membership_repo, org_repo
from src.routers.automation_schedules import router as schedules_router
from src.services import automation_sweep, dependabot_triage, pr_nudge, token_resolution
from src.services.automation_sweep import run_automation_sweep
from src.services.token_resolution import NoGitHubTokenAvailable


@pytest.fixture()
def org(db):
    org = org_repo.get_or_create(db, github_login="acme")
    org.pr_nudge_schedule = True
    org.dependabot_triage_schedule = True
    db.commit()
    automation_settings_repo.upsert(db, org.tenant_id, "acme/api", "pr_nudge", enabled=True)
    automation_settings_repo.upsert(db, org.tenant_id, "acme/off", "pr_nudge", enabled=False)
    automation_settings_repo.upsert(
        db, org.tenant_id, "acme/api", "dependabot_triage", enabled=True, mode="approve_and_merge", extra={"merge_method": "rebase"}
    )
    return org


def _sweep(*, instance="off", mode="comment", token="itok", installed=True, **extra_patches):
    """Stub config and token. Pass installed=None to exercise the real installation lookup."""
    config = {"pr_nudge_cadence": instance, "dependabot_triage_cadence": instance, "pr_nudge_mode": mode}
    stack = ExitStack()
    mocks = {
        "nudge": stack.enter_context(patch("src.services.automation_sweep.pr_nudge.run_nudge_sweep", return_value=[])),
        "triage": stack.enter_context(patch("src.services.automation_sweep.dependabot_triage.triage", return_value=[])),
        "client": stack.enter_context(patch("src.services.automation_sweep.GitHubClient")),
        "notify": stack.enter_context(patch("src.services.automation_sweep.notifications.notify_stale_prs")),
    }
    stack.enter_context(patch("src.services.automation_sweep.get_config", side_effect=lambda k, d="": config.get(k, d)))
    if installed is not None:
        stack.enter_context(patch("src.services.automation_sweep._has_installation", return_value=installed))
    if token is None:
        stack.enter_context(patch("src.services.automation_sweep.resolve_org_token", side_effect=NoGitHubTokenAvailable("none")))
    else:
        mocks["token"] = stack.enter_context(patch("src.services.automation_sweep.resolve_org_token", return_value=token))
    for target, value in extra_patches.items():
        mocks[target] = stack.enter_context(patch(value[0], **value[1]))
    return stack, mocks


def _actions(db, org):
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    return db.execute(
        text("SELECT action, actor FROM audit_logs WHERE tenant_id = :t ORDER BY id"), {"t": org.tenant_id}
    ).all()


def test_an_opted_in_org_is_nudged_and_triaged_with_installation_token_only(db, org):
    stack, m = _sweep()
    with stack:
        run_automation_sweep(db)
    # nudges only on the enabled repo, with the manual run's mode and stale days
    assert [(c.args[1], c.args[2]) for c in m["nudge"].call_args_list] == [("acme", "api")]
    assert m["nudge"].call_args.kwargs == {"stale_days": pr_nudge.configured_stale_days(), "mode": "comment"}
    # triage with the repo's saved mode and merge method, for real (not a dry run)
    assert m["triage"].call_args.kwargs["mode"] == "approve_and_merge"
    assert m["triage"].call_args.kwargs["merge_method"] == "rebase"
    assert m["triage"].call_args.kwargs["dry_run"] is False
    # an unattended run never accepts a caller-supplied token
    assert all(c.kwargs["client_token"] is None for c in m["token"].call_args_list)
    # and one token backs the whole run, so it is minted with the long (job) lifetime
    assert all(c.kwargs.get("for_job") is True for c in m["token"].call_args_list)
    audited = _actions(db, org)
    assert ("pr_nudge.scheduled", "system:pr_nudge") in audited
    assert ("dependabot_triage.scheduled", "system:dependabot_triage") in audited
    assert ("pr_nudge.sweep", "system:pr_nudge") in audited


def test_a_second_tick_inside_the_cadence_does_nothing(db, org):
    stack, m = _sweep()
    with stack:
        run_automation_sweep(db)
        run_automation_sweep(db)
    assert m["nudge"].call_count == 1 and m["triage"].call_count == 1


def test_nothing_runs_when_the_org_follows_an_instance_that_is_off(db, org):
    org.pr_nudge_schedule = org.dependabot_triage_schedule = None
    db.commit()
    stack, m = _sweep(instance="off")
    with stack:
        run_automation_sweep(db)
    m["nudge"].assert_not_called()
    m["triage"].assert_not_called()


def test_the_instance_cadence_applies_unless_the_org_opts_out(db, org):
    org.pr_nudge_schedule = None  # follows the instance (weekly)
    org.dependabot_triage_schedule = False  # opted out
    db.commit()
    stack, m = _sweep(instance="weekly")
    with stack:
        run_automation_sweep(db)
    assert m["nudge"].call_count == 1
    m["triage"].assert_not_called()


def test_an_org_without_an_app_installation_or_token_is_skipped(db, org):
    stack, m = _sweep(installed=False)
    with stack:
        run_automation_sweep(db)
    m["nudge"].assert_not_called()

    stack, m = _sweep(token=None)
    with stack:
        run_automation_sweep(db)
    m["nudge"].assert_not_called()
    m["triage"].assert_not_called()


def test_suspended_installation_skips_automations_without_alerting_until_resumed(db, org):
    set_session_tenant(db, org.tenant_id)
    installation_repo.create(
        db, account_login=org.github_login, account_type="Organization", auth_mode="app",
        installation_id=456, org_id=org.id,
    )
    installation_repo.set_suspended(db, 456, datetime.now(timezone.utc), actor="github")
    stack, m = _sweep(installed=None)
    with stack, patch("src.services.automation_sweep.notifications.notify_scheduled_automation_failed") as alert:
        m["token"].side_effect = NoGitHubTokenAvailable("suspended")
        run_automation_sweep(db)
        assert _actions(db, org) == [("installation.suspended", "github")]
        alert.assert_not_called()
        m["token"].assert_not_called()
        m["notify"].assert_not_called()

        installation_repo.set_suspended(db, 456, None, actor="github")
        m["token"].side_effect = None
        run_automation_sweep(db)
        m["nudge"].assert_called_once()
        m["triage"].assert_called_once()


def test_a_repo_that_is_not_enabled_is_never_touched(db, org):
    automation_settings_repo.upsert(db, org.tenant_id, "acme/api", "pr_nudge", enabled=False)
    stack, m = _sweep()
    with stack:
        run_automation_sweep(db)
    m["nudge"].assert_not_called()  # no enabled repo left, so the org is not even a candidate


def test_nudge_mode_off_runs_nothing_on_github(db, org):
    stack, m = _sweep(mode="off")
    with stack:
        run_automation_sweep(db)
    m["nudge"].assert_not_called()
    # Nothing is recorded, so the run stays due: turning the mode on later nudges at the next tick.
    assert not [a for a, _ in _actions(db, org) if a.startswith("pr_nudge.")]
    stack, m = _sweep(mode="comment")
    with stack:
        run_automation_sweep(db)
    m["nudge"].assert_called_once()


def test_an_unmintable_token_is_recorded_so_it_does_not_hold_a_slot_every_tick(db, org):
    stack, m = _sweep(token=None)
    with stack:
        run_automation_sweep(db)
        run_automation_sweep(db)
    assert ("pr_nudge.scheduled_failed", "system:pr_nudge") in _actions(db, org)
    assert [a for a, _ in _actions(db, org)].count("pr_nudge.scheduled_failed") == 1


def test_a_pr_level_error_marks_the_run_failed_instead_of_scheduled(db, org):
    stack, m = _sweep()
    m["nudge"].return_value = [pr_nudge.NudgeResult(3, "Old PR", "error")]
    m["triage"].return_value = [dependabot_triage.Decision(7, "Bump x", "merge_failed", "approved, but conflict")]
    with stack:
        run_automation_sweep(db)
    actions = [a for a, _ in _actions(db, org)]
    assert "pr_nudge.scheduled_failed" in actions and "pr_nudge.scheduled" not in actions
    assert "dependabot_triage.scheduled_failed" in actions and "dependabot_triage.scheduled" not in actions


def _http_error(status, method="GET", path="/repos/acme/gone/pulls"):
    request = httpx.Request(method, f"https://api.github.com{path}")
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status, request=request))


def _fail_for_gone(status, method="GET", path="/repos/acme/gone/pulls"):
    def side_effect(client, owner, name, **kwargs):
        if name == "gone":
            raise _http_error(status, method, path)
        return []
    return side_effect


@pytest.mark.parametrize("status", [404, 301])
def test_a_deleted_or_renamed_opt_in_repo_is_skipped_without_failing_the_run(db, org, status):
    automation_settings_repo.upsert(db, org.tenant_id, "acme/gone", "pr_nudge", enabled=True)
    automation_settings_repo.upsert(db, org.tenant_id, "acme/gone", "dependabot_triage", enabled=True)
    stack, m = _sweep()
    m["nudge"].side_effect = _fail_for_gone(status)
    m["triage"].side_effect = _fail_for_gone(status)
    with stack:
        run_automation_sweep(db)
        run_automation_sweep(db)  # recorded as a success, so the next tick waits for the cadence
    # the healthy repo is still processed, once
    assert [c.args[2] for c in m["nudge"].call_args_list] == ["api", "gone"]
    assert [c.args[2] for c in m["triage"].call_args_list] == ["api", "gone"]
    actions = [a for a, _ in _actions(db, org)]
    assert "pr_nudge.scheduled" in actions and "pr_nudge.scheduled_failed" not in actions
    assert "dependabot_triage.scheduled" in actions and "dependabot_triage.scheduled_failed" not in actions
    assert "dependabot_triage.stale_repo" in actions and "dependabot_triage.error" not in actions
    payloads = db.execute(
        text("SELECT action, payload FROM audit_logs WHERE tenant_id = :t AND action IN ('pr_nudge.scheduled', 'pr_nudge.sweep') AND target IN ('acme', 'acme/gone')"),
        {"t": org.tenant_id},
    ).all()
    by_action = {action: json.loads(payload) for action, payload in payloads}
    assert by_action["pr_nudge.sweep"]["stale_repo"] == status
    assert (by_action["pr_nudge.scheduled"]["failed"], by_action["pr_nudge.scheduled"]["stale"]) == (0, 1)


def test_a_server_error_for_one_repo_still_fails_the_run(db, org):
    automation_settings_repo.upsert(db, org.tenant_id, "acme/gone", "pr_nudge", enabled=True)
    automation_settings_repo.upsert(db, org.tenant_id, "acme/gone", "dependabot_triage", enabled=True)
    stack, m = _sweep()
    m["nudge"].side_effect = _fail_for_gone(500)
    m["triage"].side_effect = _fail_for_gone(500)
    with stack:
        run_automation_sweep(db)
    actions = [a for a, _ in _actions(db, org)]
    assert "pr_nudge.scheduled_failed" in actions and "pr_nudge.scheduled" not in actions
    assert "dependabot_triage.scheduled_failed" in actions and "dependabot_triage.scheduled" not in actions
    assert "dependabot_triage.error" in actions and "dependabot_triage.stale_repo" not in actions


def test_a_404_on_a_pr_write_after_the_listing_succeeded_still_fails_the_run(db, org):
    automation_settings_repo.upsert(db, org.tenant_id, "acme/gone", "pr_nudge", enabled=True)
    automation_settings_repo.upsert(db, org.tenant_id, "acme/gone", "dependabot_triage", enabled=True)
    stack, m = _sweep()
    m["nudge"].side_effect = _fail_for_gone(404, "POST", "/repos/acme/gone/issues/7/comments")
    m["triage"].side_effect = _fail_for_gone(404, "POST", "/repos/acme/gone/pulls/7/reviews")
    with stack:
        run_automation_sweep(db)
        # the repo-level count: the PR-write 404 is a failure, not a stale repo
        gone = [s for s in automation_settings_repo.list_for_feature(db, org.tenant_id, "pr_nudge") if s.repo == "acme/gone"]
        with pytest.raises(RuntimeError, match="^1 of 1 repositories failed$"):
            automation_sweep._run_pr_nudges(db, m["client"], org.tenant_id, "acme", gone, "system:pr_nudge")
    actions = [a for a, _ in _actions(db, org)]
    assert "pr_nudge.scheduled_failed" in actions and "pr_nudge.scheduled" not in actions
    assert "dependabot_triage.scheduled_failed" in actions and "dependabot_triage.scheduled" not in actions
    assert "dependabot_triage.error" in actions and "dependabot_triage.stale_repo" not in actions
    sweeps = db.execute(
        text("SELECT payload FROM audit_logs WHERE tenant_id = :t AND action = 'pr_nudge.sweep' AND target = 'acme/gone'"),
        {"t": org.tenant_id},
    ).scalars().all()
    assert sweeps and all("stale_repo" not in json.loads(p) for p in sweeps)


def test_more_enabled_repos_than_the_cap_are_covered_over_successive_runs(db):
    org = org_repo.get_or_create(db, github_login="acme")
    for i in range(25):
        automation_settings_repo.upsert(db, org.tenant_id, f"acme/r{i:02d}", "pr_nudge", enabled=True)
    first = [s.repo for s in automation_sweep._targets(automation_sweep._enabled_rows(db, org.tenant_id, "pr_nudge"), None, "acme", 0)]
    second = [s.repo for s in automation_sweep._targets(automation_sweep._enabled_rows(db, org.tenant_id, "pr_nudge"), None, "acme", 1)]
    assert len(first) == len(second) == automation_sweep.MAX_REPOS_PER_RUN
    assert {"acme/r24"} <= set(second) and "acme/r24" not in first


def test_a_failure_is_recorded_and_not_retried_on_the_next_tick(db, org):
    stack, m = _sweep()
    m["nudge"].side_effect = RuntimeError("boom")  # not an httpx error: a bug, not a per-repo GitHub failure
    with stack:
        run_automation_sweep(db)
        run_automation_sweep(db)
    assert m["nudge"].call_count == 1
    assert ("pr_nudge.scheduled_failed", "system:pr_nudge") in _actions(db, org)
    assert ("pr_nudge.scheduled", "system:pr_nudge") not in _actions(db, org)


def test_triage_decisions_are_audited_under_the_system_actor(db, org):
    stack, m = _sweep()
    m["triage"].return_value = [dependabot_triage.Decision(7, "Bump x", "approved", "patch bump")]
    with stack:
        run_automation_sweep(db)
    assert ("dependabot_triage.approved", "system:dependabot_triage") in _actions(db, org)


def _user(db, email):
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False, email_verified=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)


def _client(db, user):
    app = FastAPI()
    app.include_router(schedules_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


def test_org_controls_are_admin_only_audited_and_reflect_the_effective_schedule(db):
    org = org_repo.get_or_create(db, github_login="acme")
    admin, member = _user(db, "auto-admin@e.com"), _user(db, "auto-member@e.com")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    client = _client(db, admin)

    with patch("src.services.automation_sweep.get_config", return_value="off"):
        assert _client(db, member).get("/orgs/acme/automation-schedules").status_code == 403
        first = client.get("/orgs/acme/automation-schedules").json()
        assert first["pr_nudges"] == {"enabled": None, "effective": False, "cadence": None, "instance_cadence": "off"}
        on = client.put("/orgs/acme/automation-schedules", json={"pr_nudges": True}).json()
        repo = client.put("/orgs/acme/repos/acme/Api/automation/pr-nudge", json={"enabled": True})
        listed = client.get("/orgs/acme/automation-schedules").json()

    assert (on["pr_nudges"]["effective"], on["pr_nudges"]["cadence"]) == (True, "weekly")
    assert on["dependabot_triage"]["enabled"] is None  # only the sent field changed
    assert repo.status_code == 200
    assert listed["pr_nudge_repos"] == ["acme/api"]  # stored lower-cased (see #898)
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    actions = db.execute(
        text("SELECT action FROM audit_logs WHERE tenant_id = :t AND action IN ('pr_nudge_schedule.updated', 'pr_nudge.setting_saved')"),
        {"t": org.tenant_id},
    ).scalars().all()
    assert sorted(actions) == ["pr_nudge.setting_saved", "pr_nudge_schedule.updated"]


def test_no_transaction_is_open_while_the_github_work_runs(db, org):
    """The marker commit expires loaded rows; reading them afterwards must not leave a transaction idle (#1248)."""
    open_during = []

    def _github(*args, **kwargs):
        open_during.append(db.in_transaction())
        return []

    stack, _ = _sweep()
    with stack, patch("src.services.automation_sweep.pr_nudge.run_nudge_sweep", side_effect=_github), patch(
        "src.services.automation_sweep.dependabot_triage.triage", side_effect=_github
    ):
        run_automation_sweep(db)
    assert open_during == [False, False]


def test_scheduled_triage_does_not_audit_every_pr_that_is_not_from_dependabot(db, org):
    decisions = [
        dependabot_triage.Decision(1, "feat: x", "skipped", dependabot_triage.NOT_DEPENDABOT_REASON),
        dependabot_triage.Decision(2, "fix: y", "skipped", dependabot_triage.NOT_DEPENDABOT_REASON),
        dependabot_triage.Decision(3, "Bump foo", "skipped", "draft PR"),
        dependabot_triage.Decision(4, "Bump bar", "approved"),
    ]
    stack, m = _sweep()
    with stack:
        m["triage"].return_value = decisions
        run_automation_sweep(db)
    actions = [a for a, _ in _actions(db, org)]
    assert actions.count("dependabot_triage.skipped") == 1  # the draft Dependabot PR, not the two human PRs
    assert "dependabot_triage.approved" in actions


def test_a_run_longer_than_the_in_progress_window_is_not_started_again_by_another_replica(db, org):
    """#1687: the started marker alone expires after IN_PROGRESS_WINDOW; the running heartbeat keeps it alive."""
    auto = automation_sweep.AUTOMATIONS[0]
    now = automation_sweep.datetime.now(automation_sweep.timezone.utc)
    window = automation_sweep.IN_PROGRESS_WINDOW
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    for action, age in ((f"{auto.name}.scheduled_started", window * 2), (f"{auto.name}.scheduled_running", window / 6)):
        db.execute(
            text("INSERT INTO audit_logs (actor, action, target, payload, tenant_id, created_at) "
                 "VALUES (:a, :act, 'acme', '{}', :t, :c)"),
            {"a": auto.actor, "act": action, "t": org.tenant_id, "c": now - age},
        )
    db.commit()
    assert automation_sweep._due_since(db, auto, org.tenant_id, "daily", now) is None

    # Without the heartbeat the same run looks dead and is picked up again.
    assert automation_sweep._due_since(db, auto, org.tenant_id, "daily", now + window) is not None


def test_a_running_scheduled_run_records_a_heartbeat_from_its_own_session(db, org, monkeypatch):
    import threading

    auto = automation_sweep.AUTOMATIONS[0]
    written = []
    first_write = threading.Event()
    monkeypatch.setattr(automation_sweep, "RUN_HEARTBEAT_INTERVAL", automation_sweep.timedelta(milliseconds=20))

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def record(session, **kw):
        written.append((type(session).__name__, kw["action"]))
        first_write.set()

    monkeypatch.setattr(automation_sweep, "SessionLocal", lambda: _Session())
    monkeypatch.setattr(automation_sweep.audit_repo, "write", record)
    heartbeat = automation_sweep._RunHeartbeat(auto, org.tenant_id, "acme")
    with heartbeat:
        assert first_write.wait(5)  # a beat arrived while the run was going: no sleep to race against
    heartbeat._thread.join(5)  # the loop has seen the stop and finished, so nothing can append after this
    assert not heartbeat._thread.is_alive()
    count = len(written)
    assert count >= 1 and all(w == ("_Session", f"{auto.name}.scheduled_running") for w in written)
    heartbeat._stop.wait(0.1)
    assert len(written) == count  # it stopped with the run


def test_a_failed_heartbeat_write_is_logged_and_does_not_stop_the_run(org, monkeypatch, caplog):
    import logging
    import threading

    auto = automation_sweep.AUTOMATIONS[0]
    attempted = threading.Event()
    monkeypatch.setattr(automation_sweep, "RUN_HEARTBEAT_INTERVAL", automation_sweep.timedelta(milliseconds=20))

    def broken_session():
        attempted.set()
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(automation_sweep, "SessionLocal", broken_session)
    heartbeat = automation_sweep._RunHeartbeat(auto, org.tenant_id, "acme")
    with caplog.at_level(logging.WARNING, logger=automation_sweep.logger.name):
        with heartbeat:
            assert attempted.wait(5)
            assert heartbeat._thread.is_alive()  # one failed beat does not end the loop
        heartbeat._thread.join(5)
    assert "could not record the run heartbeat" in caplog.text


# --- failure alerts (#1407) -----------------------------------------------------------------------------------------


def _alerts_sent(db, org):
    return [a for a, _ in _actions(db, org) if a == "pr_nudge.failure_alerted"]


def test_a_failed_scheduled_run_alerts_automation_failed_destinations_once_a_day(db, org):
    stack, m = _sweep(token=None)
    with stack, patch("src.services.automation_sweep.notifications.notify_scheduled_automation_failed") as alert:
        run_automation_sweep(db)
        # The retry window (6 h) passes and the run fails again: still the same day, so no second message.
        with patch.object(automation_sweep, "FAILURE_RETRY", timedelta(0)):
            run_automation_sweep(db)
    (call,) = [c for c in alert.call_args_list if c.args[3] == "PR nudge"]
    assert call.args[4] == 1
    assert _alerts_sent(db, org) == ["pr_nudge.failure_alerted"]


def test_the_alert_repeats_after_a_day_and_counts_the_streak(db, org):
    from datetime import timezone

    from src.repositories import audit_repo
    from src.services import automation_failures

    stack, m = _sweep(token=None)
    with stack, patch("src.services.automation_sweep.notifications.notify_scheduled_automation_failed") as alert:
        run_automation_sweep(db)
    assert [c.args[4] for c in alert.call_args_list if c.args[3] == "PR nudge"] == [1]

    now = datetime.now(timezone.utc)
    set_session_tenant(db, org.tenant_id)
    # Just alerted: not again within the day, but due once a day has passed.
    assert automation_failures.alert_due(db, org.tenant_id, "pr_nudge", now + timedelta(hours=1)) is False
    assert automation_failures.alert_due(db, org.tenant_id, "pr_nudge", now + timedelta(hours=25)) is True

    # A second failed run in a row extends the streak the next alert reports.
    audit_repo.write(db, actor="system:pr_nudge", action="pr_nudge.scheduled_failed", target=org.github_login, payload={}, tenant_id=org.tenant_id)
    assert automation_failures.current_failure(db, org.tenant_id, "pr_nudge").consecutive == 2


def _reason_of_the_alert(db, stack):
    with stack, patch("src.services.automation_sweep.notifications.notify_scheduled_automation_failed") as alert:
        run_automation_sweep(db)
    return next(c.args[5] for c in alert.call_args_list if c.args[3] == "PR nudge")


def test_the_alert_says_how_many_repositories_failed(db, org):
    stack, m = _sweep()
    m["nudge"].return_value = [pr_nudge.NudgeResult(3, "Old PR", "error")]
    assert _reason_of_the_alert(db, stack) == "1 of 1 repositories failed"


def test_the_alert_says_no_github_token_is_available(db, org):
    stack, m = _sweep()
    m["token"].side_effect = token_resolution._no_token_error("acme", False, personal=False)
    assert _reason_of_the_alert(db, stack) == (
        "No GitHub App installation found for 'acme' and no token was provided. "
        "Install the GitHub App for this organization"
    )


@pytest.mark.parametrize("error", [RuntimeError("ghs_" + "a" * 30), ValueError("SELECT secret FROM table")])
def test_the_alert_does_not_carry_the_text_of_an_unknown_error(db, org, error):
    stack, m = _sweep()
    m["nudge"].side_effect = error
    assert _reason_of_the_alert(db, stack) == type(error).__name__


def test_a_failing_alert_destination_does_not_break_the_sweep(db, org):
    stack, m = _sweep(token=None)
    with stack, patch("src.services.automation_sweep.notifications.notify_scheduled_automation_failed", side_effect=RuntimeError("down")):
        run_automation_sweep(db)
    assert ("pr_nudge.scheduled_failed", "system:pr_nudge") in _actions(db, org)


def test_named_repos_are_not_crowded_out_by_a_broad_pattern():
    row = lambda repo, enabled=True: SimpleNamespace(repo=repo, enabled=enabled, mode=None, extra={})  # noqa: E731
    client = MagicMock()
    client.request_paginated.return_value = [{"full_name": f"acme/r{i:03}"} for i in range(100)]
    for run_index in (0, 1):
        names = [t.repo for t in automation_sweep._targets([row("acme/zzz"), row("acme/*")], client, "acme", run_index)]
        assert names[0] == "acme/zzz" and len(names) == automation_sweep.MAX_REPOS_PER_RUN


def test_pattern_matches_keep_slots_when_many_repos_are_named():
    row = lambda repo: SimpleNamespace(repo=repo, enabled=True, mode=None, extra={})  # noqa: E731
    client = MagicMock()
    client.request_paginated.return_value = [{"full_name": "acme/svc-1"}]
    rows = [row(f"acme/r{i:02}") for i in range(25)] + [row("acme/svc-*")]
    names = [t.repo for t in automation_sweep._targets(rows, client, "acme", 0)]
    assert "acme/svc-1" in names and len(names) == automation_sweep.MAX_REPOS_PER_RUN


def test_a_failed_listing_still_runs_the_named_repos():
    row = lambda repo: SimpleNamespace(repo=repo, enabled=True, mode=None, extra={})  # noqa: E731
    client = MagicMock()
    client.request_paginated.side_effect = RuntimeError("down")
    errors: list = []
    names = [t.repo for t in automation_sweep._targets([row("acme/web"), row("acme/*")], client, "acme", 0, errors)]
    assert names == ["acme/web"] and len(errors) == 1
    with pytest.raises(RuntimeError):
        automation_sweep._targets([row("acme/*")], client, "acme", 0, [])

