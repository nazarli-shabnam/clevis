"""Tests for the destination PATCH route and the new_critical_alert / stale_pr_summary /
automation_failed alert events."""

import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core._crypto import decrypt_job_token
from src.core.auth import UserOut, require_auth
from src.core.config import settings
from src.core.db import AuditLog, NotificationDestination, SecurityAlert, User, get_db
from src.repositories import notification_repo, org_membership_repo, org_repo
from src.routers.notifications import router as notif_router
from src.services import notifications
from src.services.security_alert_sweep import run_security_alert_sweep

HOOK = "https://hooks.slack.com/services/T000/B000/SECRETSECRET"
NEW_HOOK = "https://hooks.slack.com/services/T111/B111/ROTATED"


def _public_dns():
    return patch("src.services.notifications.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


def _client(db, user):
    app = FastAPI()
    app.include_router(notif_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: user
    db.execute(text(f"SET app.user_id = {user.id}"))
    return TestClient(app)


@pytest.fixture()
def acme(db):
    admin = _make_user(db, "events-admin@e.com")
    member = _make_user(db, "events-member@e.com")
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=member.id, role="member")
    return {"org": org, "admin": admin, "member": member}


def _dest(db, org, *, events=("score_drop",), enabled=True, **filters):
    return notification_repo.create(
        db, tenant_id=org.tenant_id, kind="slack", name="n", encrypted_url="v2:x", events=list(events), enabled=enabled, **filters
    )


def _create(client, **overrides):
    body = {"kind": "slack", "name": "alerts", "url": HOOK, **overrides}
    with _public_dns():
        return client.post("/orgs/acme/notification-destinations", json=body)


def test_create_rejects_a_destination_with_no_events(db, acme):
    resp = _create(_client(db, acme["admin"]), events=[])
    assert resp.status_code == 422


# --- PATCH ---

def test_patch_updates_enabled_events_threshold_and_audits_without_secrets(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client).json()["id"]
    resp = client.patch(
        f"/orgs/acme/notification-destinations/{dest_id}",
        json={"enabled": False, "events": ["new_critical_alert", "automation_failed"], "min_score_drop": 25, "name": "renamed"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is False and body["min_score_drop"] == 25 and body["name"] == "renamed"
    assert body["events"] == ["new_critical_alert", "automation_failed"]
    log = db.query(AuditLog).filter(AuditLog.action == "notification.destination_updated").one()
    payload = json.loads(log.payload)
    assert sorted(payload["changed"]) == ["enabled", "events", "min_score_drop", "name"]
    assert HOOK not in log.payload


def test_patch_rotates_url_after_ssrf_check_and_rejects_unsafe_url(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client).json()["id"]
    with _public_dns():
        ok = client.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"url": NEW_HOOK})
    assert ok.status_code == 200
    dest = db.get(NotificationDestination, dest_id)
    db.refresh(dest)
    assert decrypt_job_token(dest.encrypted_url, settings.job_secret_key.get_secret_value()) == NEW_HOOK
    bad = client.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"url": "http://169.254.169.254/x"})
    assert bad.status_code == 422


def test_patch_rejects_fields_that_do_not_fit_the_kind(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client).json()["id"]  # slack
    assert client.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"secret": "s3cret"}).status_code == 422
    assert (
        client.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"recipients": ["a@e.com"]}).status_code
        == 422
    )


def test_patch_rejects_an_empty_signing_secret(db, acme):
    client = _client(db, acme["admin"])
    dest_id = _create(client, kind="generic", url="https://example.com/hook", secret="s3cret").json()["id"]
    resp = client.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"secret": ""})
    assert resp.status_code == 422
    dest = db.get(NotificationDestination, dest_id)
    db.refresh(dest)
    assert decrypt_job_token(dest.encrypted_secret, settings.job_secret_key.get_secret_value()) == "s3cret"


def test_every_event_has_its_own_email_subject():
    assert all(event in notifications._EMAIL_SUBJECTS for event in notifications.EVENTS)


def test_patch_rejects_unknown_event_and_missing_destination_and_non_admin(db, acme):
    admin = _client(db, acme["admin"])
    dest_id = _create(admin).json()["id"]
    assert admin.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"events": ["nope"]}).status_code == 422
    assert admin.patch("/orgs/acme/notification-destinations/999999", json={"enabled": False}).status_code == 404
    member = _client(db, acme["member"])
    assert member.patch(f"/orgs/acme/notification-destinations/{dest_id}", json={"enabled": False}).status_code == 403


# --- notifier functions ---

def test_new_critical_alert_goes_only_to_enabled_subscribers(db, acme):
    org = acme["org"]
    hit = _dest(db, org, events=("new_critical_alert",))
    _dest(db, org, events=("score_drop",))
    _dest(db, org, events=("new_critical_alert",), enabled=False)
    alerts = [{"repo": "api", "kind": "dependabot", "number": 3, "severity": "critical"}]
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_new_critical_alerts(db, org.tenant_id, "acme", alerts)
    assert [c.args[0].id for c in send.call_args_list] == [hit.id]
    assert "api (dependabot #3)" in send.call_args.args[2]
    assert db.query(AuditLog).filter(AuditLog.action == "notification.sent").count() == 1


@pytest.mark.parametrize(
    ("func", "event", "items"),
    [
        ("notify_stale_prs", "stale_pr_summary", [{"number": 4, "title": "t", "action": "commented"}]),
        ("notify_automation_failed", "automation_failed", [{"workflow": "ci", "message": "boom"}]),
    ],
)
def test_other_events_reach_subscribers_and_empty_lists_send_nothing(db, acme, func, event, items):
    org = acme["org"]
    hit = _dest(db, org, events=(event,))
    _dest(db, org, events=("score_drop",))
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        getattr(notifications, func)(db, org.tenant_id, "acme", "api", [])
        send.assert_not_called()
        getattr(notifications, func)(db, org.tenant_id, "acme", "api", items)
    assert [c.args[0].id for c in send.call_args_list] == [hit.id]


# --- critical alert sweep ---

def _alert(db, org, number, *, kind="dependabot", severity="critical", state="open", notified=False):
    now = datetime.now(timezone.utc)
    db.add(
        SecurityAlert(
            tenant_id=org.tenant_id, repo="api", kind=kind, number=number, state=state, severity=severity,
            created_at=now, updated_at=now, alert_notified_at=now if notified else None,
        )
    )
    db.commit()


def test_announce_open_alerts_sends_the_open_critical_backlog_without_restamping(db, acme):
    org = acme["org"]
    _alert(db, org, 1, notified=True)  # already stamped by the sweep before any destination existed
    _alert(db, org, 2, severity="high")
    _alert(db, org, 3, kind="secret_scanning", severity=None)
    _alert(db, org, 4, severity="medium")
    _alert(db, org, 5, state="dismissed")
    hit = _dest(db, org, events=("new_critical_alert",))
    _dest(db, org, events=("score_drop",))
    admin = _client(db, acme["admin"])

    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        resp = admin.post("/orgs/acme/notification-destinations/announce-open-alerts")

    assert resp.status_code == 200 and resp.json() == {"announced": 3, "truncated": False}
    assert [c.args[0].id for c in send.call_args_list] == [hit.id]
    assert "3 new critical/high security alerts" in send.call_args.args[2]
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    stamps = dict(
        db.execute(text("SELECT number, alert_notified_at IS NOT NULL FROM security_alerts WHERE tenant_id = :t"), {"t": org.tenant_id}).all()
    )
    assert stamps == {1: True, 2: False, 3: False, 4: False, 5: False}  # nothing re-stamped, nothing cleared
    assert db.query(AuditLog).filter(AuditLog.action == "notification.open_alerts_announced").count() == 1


def test_announce_open_alerts_caps_the_backlog_and_reports_truncation(db, acme, monkeypatch):
    monkeypatch.setattr("src.routers.notifications._MAX_ANNOUNCED_ALERTS", 2)
    org = acme["org"]
    for number in (1, 2, 3):
        _alert(db, org, number)
    _dest(db, org, events=("new_critical_alert",))

    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        resp = _client(db, acme["admin"]).post("/orgs/acme/notification-destinations/announce-open-alerts")

    assert resp.status_code == 200 and resp.json() == {"announced": 2, "truncated": True}
    message = send.call_args.args[2]
    assert "#1" in message and "#2" in message and "#3" not in message
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    stamps = db.execute(
        text("SELECT count(*) FROM security_alerts WHERE tenant_id = :t AND alert_notified_at IS NOT NULL"),
        {"t": org.tenant_id},
    ).scalar_one()
    assert stamps == 0


def test_announce_open_alerts_is_admin_only_and_empty_sends_nothing(db, acme):
    assert _client(db, acme["member"]).post("/orgs/acme/notification-destinations/announce-open-alerts").status_code == 403
    _dest(db, acme["org"], events=("new_critical_alert",))
    with patch("src.services.notifications.send") as send:
        resp = _client(db, acme["admin"]).post("/orgs/acme/notification-destinations/announce-open-alerts")
    assert resp.json() == {"announced": 0, "truncated": False}
    send.assert_not_called()


def test_sweep_announces_each_new_critical_alert_once(db, acme):
    org = acme["org"]
    _alert(db, org, 1)
    _alert(db, org, 2, severity="high")
    _alert(db, org, 3, kind="secret_scanning", severity=None)
    _alert(db, org, 4, severity="medium")
    _alert(db, org, 5, state="dismissed")
    _alert(db, org, 6, notified=True)
    with patch("src.services.security_alert_sweep.notifications.notify_new_critical_alerts") as notify:
        run_security_alert_sweep(db)
        run_security_alert_sweep(db)  # second tick: nothing left to announce
    assert notify.call_count == 1
    announced = notify.call_args.args[3]
    assert sorted(a["number"] for a in announced) == [1, 2, 3]
    db.execute(text(f"SET app.tenant_id = {int(org.tenant_id)}"))
    unstamped = db.execute(
        text("SELECT number FROM security_alerts WHERE tenant_id = :t AND alert_notified_at IS NULL ORDER BY number"),
        {"t": org.tenant_id},
    ).scalars().all()
    assert unstamped == [4, 5]  # medium and dismissed stay eligible should they escalate or reopen


def test_a_failing_alert_delivery_does_not_stop_the_sweep_or_repeat(db, acme):
    org = acme["org"]
    _alert(db, org, 1)
    with patch(
        "src.services.security_alert_sweep.notifications.notify_new_critical_alerts", side_effect=RuntimeError("x")
    ) as notify:
        run_security_alert_sweep(db)
        run_security_alert_sweep(db)
    assert notify.call_count == 1


def test_github_derived_names_cannot_inject_chat_markup(db, acme):
    org = acme["org"]
    _dest(db, org, events=("automation_failed", "new_critical_alert"))
    nasty = "<!channel> <https://evil.example|click> [x](https://evil.example) *bold*\nnewline"
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_automation_failed(db, org.tenant_id, "acme", "api", [{"workflow": nasty, "message": "m"}])
        notifications.notify_new_critical_alerts(
            db, org.tenant_id, "acme", [{"repo": nasty, "kind": "secret_scanning", "number": 1, "severity": None}]
        )
    for call in send.call_args_list:
        text_sent = call.args[2]
        assert "<" not in text_sent and ">" not in text_sent and "[" not in text_sent and "\n" not in text_sent
        assert "&lt;!channel&gt;" in text_sent
    # the structured data for generic webhooks keeps the raw value
    assert send.call_args_list[0].args[3]["failures"][0]["workflow"] == nasty
    assert "secret scanning #1" in send.call_args_list[1].args[2]


# --- per-destination filters (#1350) ---

ALERTS = [
    {"repo": "api", "kind": "dependabot", "number": 1, "severity": "critical"},
    {"repo": "web", "kind": "dependabot", "number": 2, "severity": "high"},
    {"repo": "api", "kind": "secret_scanning", "number": 3, "severity": None},
]


def _sent(db, org, alerts=ALERTS):
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_new_critical_alerts(db, org.tenant_id, "acme", alerts)
    return {c.args[0].id: c for c in send.call_args_list}


def test_a_severity_floor_keeps_only_alerts_at_or_above_it(db, acme):
    org = acme["org"]
    paging = _dest(db, org, events=("new_critical_alert",), min_severity="critical")
    everything = _dest(db, org, events=("new_critical_alert",))
    sent = _sent(db, org)
    # The paging channel hears the critical one and the severity-less secret alert, not the "high" one.
    assert [a["number"] for a in sent[paging.id].args[3]["alerts"]] == [1, 3]
    assert "api (dependabot #1)" in sent[paging.id].args[2] and "web" not in sent[paging.id].args[2]
    assert [a["number"] for a in sent[everything.id].args[3]["alerts"]] == [1, 2, 3]


def test_a_repo_glob_filters_by_repository_and_a_destination_left_with_nothing_is_not_messaged(db, acme):
    org = acme["org"]
    web_only = _dest(db, org, events=("new_critical_alert",), repo_glob="we?")
    either = _dest(db, org, events=("new_critical_alert",), repo_glob="nope-*, API")
    nothing = _dest(db, org, events=("new_critical_alert",), repo_glob="nope-*")
    sent = _sent(db, org)
    assert [a["number"] for a in sent[web_only.id].args[3]["alerts"]] == [2]
    assert [a["number"] for a in sent[either.id].args[3]["alerts"]] == [1, 3]  # globs are comma-separated and case-insensitive
    assert nothing.id not in sent
    assert db.query(AuditLog).filter(AuditLog.action == "notification.sent").count() == 2


def test_an_unqualified_glob_matches_the_bare_name_of_an_owner_qualified_repo():
    from src.core.db import NotificationDestination

    item = {"repo": "acme/api-server"}
    assert notifications.passes_filter(NotificationDestination(repo_glob="api-*"), item)
    assert notifications.passes_filter(NotificationDestination(repo_glob="acme/api-*"), item)
    assert not notifications.passes_filter(NotificationDestination(repo_glob="web-*"), item)
    assert not notifications.passes_filter(NotificationDestination(repo_glob="other/api-*"), item)


@pytest.mark.parametrize(
    ("pattern", "repo", "expected"),
    [
        ("! sandbox-*", "acme/sandbox-demo", False),
        ("svc-*,! acme/svc-legacy", "acme/svc-legacy", False),
        ("!sandbox-*", "acme/sandbox-demo", False),
        ("!sandbox-*, !archived-*", "acme/new-service", True),
        ("svc-*,!svc-legacy", "svc-legacy", False),
        ("svc-*,!svc-legacy", "acme/svc-new", True),
        ("svc-*,!svc-legacy", "acme/web", False),
        (" !ACME/svc-legacy , svc-* ", "acme/SVC-legacy", False),
        ("!acme/svc-legacy,svc-*", "other/svc-legacy", True),
        ("svc-[!0-9]*", "svc-blue", True),
        ("!", "acme/api", False),
        (", ,", "acme/api", False),
    ],
)
def test_repository_exclusions_take_precedence_in_any_order(pattern, repo, expected):
    dest = NotificationDestination(repo_glob=pattern)
    assert notifications.passes_filter(dest, {"repo": repo}) is expected


def test_exclusions_rebuild_messages_per_destination_and_skip_empty_batches(db, acme):
    org = acme["org"]
    web = _dest(db, org, events=("new_critical_alert",), repo_glob="!api")
    api = _dest(db, org, events=("new_critical_alert",), repo_glob="*,!web")
    muted = _dest(db, org, events=("new_critical_alert",), repo_glob="!*")
    sent = _sent(db, org)
    assert [a["number"] for a in sent[web.id].args[3]["alerts"]] == [2]
    assert "api" not in sent[web.id].args[2]
    assert [a["number"] for a in sent[api.id].args[3]["alerts"]] == [1, 3]
    assert "web" not in sent[api.id].args[2]
    assert muted.id not in sent


def test_sla_breaches_must_pass_both_the_severity_floor_and_repo_filter(db, acme):
    org = acme["org"]
    _dest(db, org, events=("sla_breach",), min_severity="high", repo_glob="!sandbox-*")
    breaches = [
        {"repo": "acme/sandbox-api", "number": 1, "severity": "critical", "sla_days": 7},
        {"repo": "acme/api", "number": 2, "severity": "medium", "sla_days": 60},
        {"repo": "acme/web", "number": 3, "severity": "high", "sla_days": 30},
    ]
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_sla_breaches(db, org.tenant_id, "acme", breaches)
    assert send.call_args.args[3]["breaches"] == [breaches[2]]
    message = send.call_args.args[2]
    assert "acme/web #3" in message
    assert "sandbox-api" not in message and "acme/api" not in message


def test_sla_breaches_are_filtered_too(db, acme):
    org = acme["org"]
    dest = _dest(db, org, events=("sla_breach",), min_severity="critical")
    breaches = [
        {"repo": "api", "number": 1, "severity": "critical", "sla_days": 7},
        {"repo": "web", "number": 2, "severity": "high", "sla_days": 30},
    ]
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        notifications.notify_sla_breaches(db, org.tenant_id, "acme", breaches)
    assert [b["number"] for b in send.call_args.args[3]["breaches"]] == [1]
    message = send.call_args.args[2]
    assert "api #1" in message and "web #2" not in message
    assert dest.id == send.call_args.args[0].id


def test_filters_can_be_set_and_cleared_through_the_api(db, acme):
    client = _client(db, acme["admin"])
    created = _create(client, events=["new_critical_alert"], min_severity="high", repo_glob="api-*").json()
    assert (created["min_severity"], created["repo_glob"]) == ("high", "api-*")
    url = f"/orgs/acme/notification-destinations/{created['id']}"

    # Fields not sent are left alone; an explicit null (or an empty glob) clears.
    assert client.patch(url, json={"name": "renamed"}).json()["min_severity"] == "high"
    cleared = client.patch(url, json={"min_severity": None, "repo_glob": "  "}).json()
    assert (cleared["min_severity"], cleared["repo_glob"]) == (None, None)
    assert client.patch(url, json={"min_severity": "urgent"}).status_code == 422


def test_repo_made_public_is_selectable_and_filters_by_repo(db, acme):
    from src.services.membership_alert_sweep import run_repository_alert_sweep

    org = acme["org"]
    event = "repo_made_public"
    assert _create(_client(db, acme["admin"]), events=[event], repo_glob="docs").is_success
    target = _dest(db, org, events=[event], repo_glob="API*", min_severity="critical")
    _dest(db, org, events=[event], enabled=False)
    _dest(db, org)
    db.execute(text(f"SET app.tenant_id = {org.tenant_id}"))
    db.add(AuditLog(tenant_id=org.tenant_id, action="repository.made_public", target="acme/api", actor="alice", payload="{}"))
    db.commit()
    with patch("src.services.notifications.send", return_value=(True, "HTTP 200")) as send:
        run_repository_alert_sweep(db)
        send.assert_not_called()
        with patch("src.services.membership_alert_sweep._SETTLE_SECONDS", 0):
            run_repository_alert_sweep(db)
            run_repository_alert_sweep(db)
    send.assert_called_once()
    dest, name, message, data = send.call_args.args
    assert (dest.id, name) == (target.id, event)
    assert "acme/api" in message and "alice" in message
    assert data["repo"] == "acme/api" and data["actor"] == "alice"
