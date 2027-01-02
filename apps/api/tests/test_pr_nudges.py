"""Tests for the stale-PR nudge routes.

Needs `pull_requests: write` (GitHub 403 -> 400). Faked GitHubClient: reads via
``request_paginated``, writes via ``request``.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import text
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.app_config import set_config
from src.core.auth import UserOut, require_auth
from src.core.db import AuditLog, User, get_db
from src.repositories import org_membership_repo, org_repo
from src.routers.pr_nudges import router
from src.services import pr_nudge


def _make_user(db, email: str) -> UserOut:
    user = User(email=email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut(id=user.id, email=user.email, name=user.name, is_workspace_admin=False)


@pytest.fixture()
def user(db) -> UserOut:
    return _make_user(db, "nudge@example.com")


@pytest.fixture()
def client(db, user) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _admin_org(db, user, login="acme"):
    org = org_repo.get_or_create(db, github_login=login)
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="admin")
    db.commit()
    return org


def _pr(number, created_days_ago, updated_days_ago=None, draft=False):
    now = datetime.now(timezone.utc)
    updated = now - timedelta(days=updated_days_ago if updated_days_ago is not None else created_days_ago)
    return {
        "number": number,
        "title": f"PR {number}",
        "draft": draft,
        "created_at": (now - timedelta(days=created_days_ago)).isoformat(),
        "updated_at": updated.isoformat(),
    }


def _wire(mock, *, prs, comments=None):
    """Point the faked GitHubClient at canned data. ``comments`` is the marker-comment
    list returned for every PR (default: none, i.e. not previously nudged)."""
    inst = mock.return_value

    def paginated(path, params=None, **_):
        if path.endswith("/pulls"):
            return prs
        if path.endswith("/comments"):
            return comments or []
        return []

    inst.request_paginated.side_effect = paginated
    inst.request.return_value = {"id": 1}
    return inst


def test_requires_admin_of_connected_org(client, db, user):
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")
    db.commit()
    resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_member"})
    assert resp.status_code == 403


def test_no_token_available_returns_400(client):
    resp = client.post("/me/repos/acme/api/pr-nudges", json={})
    assert resp.status_code == 400


def test_comment_mode_nudges_only_stale_non_draft_prs_and_audits(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")

    prs = [_pr(1, 10), _pr(2, 1), _pr(3, 10, draft=True), _pr(4, 10, updated_days_ago=0)]
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=prs)
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "comment"
    actions = {r["number"]: r["action"] for r in body["results"]}
    assert actions[1] == "commented"
    assert actions[2] == "skipped-not-stale"       # too new
    assert actions[3] == "skipped-not-stale"       # draft
    assert actions[4] == "skipped-not-stale"       # updated recently
    rows = db.query(AuditLog).filter(AuditLog.action == "pr_nudge.sweep").all()
    assert len(rows) == 1
    assert '"commented"' in rows[0].payload  # records what was actually posted


def test_comment_mode_skips_a_pr_already_nudged(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        inst = _wire(
            mock, prs=[_pr(1, 10)], comments=[{"body": "ping <!-- clevis:pr-nudge -->", "user": {"type": "Bot"}}]
        )
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert [r["action"] for r in resp.json()["results"]] == ["skipped-recent-nudge"]
    # no comment was posted
    assert not [c for c in inst.request.call_args_list if c[0][0] == "POST"]


def test_off_mode_makes_no_calls(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_mode", "off")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        inst = _wire(mock, prs=[_pr(1, 30)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 200
    assert resp.json()["results"] == []
    inst.request_paginated.assert_not_called()
    inst.request.assert_not_called()


def test_label_mode_adds_the_needs_review_label(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "label")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        inst = _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert [r["action"] for r in resp.json()["results"]] == ["labeled"]
    labels_call = [c for c in inst.request.call_args_list if "/labels" in c[0][1]]
    assert labels_call and labels_call[0].kwargs["json"] == {"labels": ["needs-review"]}


def test_github_403_becomes_400_with_permission_hint(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    err = httpx.HTTPStatusError(
        "403", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(403)
    )
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = err
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_noscope"})
    assert resp.status_code == 400
    assert "Pull requests" in resp.json()["detail"]
    # The failed attempt is still audited, with its settings and the error.
    row = db.query(AuditLog).filter(AuditLog.action == "pr_nudge.sweep").one()
    assert '"error"' in row.payload and '"comment"' in row.payload


def test_org_route_requires_owner_to_match_org(client, db, user):
    _admin_org(db, user, login="acme")
    resp = client.post("/orgs/acme/repos/other/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code in (400, 403)


# --- config fallback / clamp ------------------------------------------------


def test_non_int_stale_days_config_falls_back_to_default(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "not-a-number")
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 200
    assert resp.json()["stale_days"] == pr_nudge.DEFAULT_STALE_DAYS


def test_unknown_mode_config_falls_back_to_default(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_mode", "bogus")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 200
    assert resp.json()["mode"] == pr_nudge.DEFAULT_MODE


def test_absurd_stale_days_is_clamped_to_an_upper_bound(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "100000")
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 200
    assert resp.json()["stale_days"] == 365


# --- GitHub error mapping (non-403) ---------------------------------------


def test_non_403_github_status_error_becomes_400(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_mode", "comment")
    err = httpx.HTTPStatusError(
        "500", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(500)
    )
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = err
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 400
    assert "500" in resp.json()["detail"]


def test_github_unreachable_becomes_503(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_mode", "comment")
    err = httpx.ConnectError("boom", request=httpx.Request("GET", "https://api.github.com"))
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = err
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 503


# --- _audit_tenant: audit tenant scoping ----------------------------------


def test_unconnected_owner_audits_under_the_callers_personal_tenant(client, db, user):
    # A PAT sweep with no Clevis org still needs an audit tenant; RLS rejects a NULL tenant_id.
    from src.repositories import tenant_repo

    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/randouser/repo/pr-nudges", json={"token": "ghp_byo"})
    assert resp.status_code == 200
    row = db.query(AuditLog).filter(AuditLog.action == "pr_nudge.sweep").one()
    assert row.tenant_id == tenant_repo.ensure_personal_tenant(db, user.id).id


def test_org_without_membership_audits_under_the_personal_tenant_and_is_mirrored_to_the_orgs_log(client, db, user):
    """#1686: an outsider's write stays attributed to their own tenant (so it never reaches the org's jobs or
    alert channels) and is also recorded, flagged, in the org's own audit log."""
    from src.repositories import tenant_repo

    org = org_repo.get_or_create(db, github_login="acme")
    db.commit()
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_byo"})
    assert resp.status_code == 200
    personal = tenant_repo.ensure_personal_tenant(db, user.id).id

    def rows_of(tenant_id):
        # audit_logs is row-level secured by tenant: read each tenant's rows under its own context.
        db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
        return db.query(AuditLog).filter(AuditLog.action == "pr_nudge.sweep", AuditLog.tenant_id == tenant_id).all()

    own, theirs = rows_of(personal), rows_of(org.tenant_id)
    assert len(own) == 1 and "outsider" not in own[0].payload
    assert len(theirs) == 1 and '"outsider": true' in theirs[0].payload


# --- org-scoped route ----------------------------------------------------


def test_org_route_nudges_and_audits(client, db, user):
    _admin_org(db, user, login="acme")
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/orgs/acme/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 200
    assert [r["action"] for r in resp.json()["results"]] == ["commented"]
    assert db.query(AuditLog).filter(AuditLog.action == "pr_nudge.sweep").count() == 1


def test_org_route_without_a_token_returns_400(client, db, user):
    _admin_org(db, user, login="acme")
    resp = client.post("/orgs/acme/repos/acme/api/pr-nudges", json={})
    assert resp.status_code == 400


# --- service-level branches --------------------------------------------


class _FakeClient:
    def __init__(self, prs):
        self._prs = prs
        self.writes = []

    def request_paginated(self, path, params=None, *, stop_when=None):
        if path.endswith("/pulls"):
            return self._prs
        return []

    def request(self, method, path, params=None, json=None):
        self.writes.append((method, path, json))
        return {"id": 1}


@pytest.mark.parametrize(
    ("updated_at", "activity"),
    [
        ("2026-01-27T00:00:00Z", " and was last updated 4 days ago"),
        ("2026-01-30T00:00:00Z", " and was last updated 1 day ago"),
        (None, ""),
        ("invalid", ""),
    ],
)
def test_nudge_reports_last_activity_separately_from_pr_age(updated_at, activity):
    now = datetime(2026, 1, 31, tzinfo=timezone.utc)
    pr = {"number": 1, "created_at": (now - timedelta(days=90)).isoformat(), "updated_at": updated_at}
    client = _FakeClient([pr])

    pr_nudge.run_nudge_sweep(client, "o", "r", stale_days=1, mode="comment", now=now)

    body = client.writes[0][2]["body"]
    assert f"open for 90 days{activity}." in body
    assert body.endswith("<!-- clevis:pr-nudge -->")


def test_run_nudge_sweep_rejects_an_unknown_mode():
    with pytest.raises(ValueError):
        pr_nudge.run_nudge_sweep(_FakeClient([]), "o", "r", stale_days=3, mode="weird")


def test_prs_with_missing_or_unparseable_timestamps_are_not_stale():
    prs = [
        {"number": 1, "title": "no timestamps", "draft": False},
        {"number": 2, "title": "bad created_at", "draft": False, "created_at": "not-a-date"},
    ]
    results = pr_nudge.run_nudge_sweep(_FakeClient(prs), "o", "r", stale_days=3, mode="comment")
    assert {r.number: r.action for r in results} == {
        1: "skipped-not-stale",
        2: "skipped-not-stale",
    }


def test_per_sweep_cap_stops_acting_after_the_limit():
    now = datetime.now(timezone.utc)
    stale = [
        {
            "number": n,
            "title": f"PR {n}",
            "draft": False,
            "created_at": (now - timedelta(days=30)).isoformat(),
            "updated_at": (now - timedelta(days=30)).isoformat(),
        }
        for n in range(pr_nudge._MAX_PER_SWEEP + 1)
    ]
    fake = _FakeClient(stale)
    results = pr_nudge.run_nudge_sweep(fake, "o", "r", stale_days=3, mode="label")
    assert results[-1].action == "skipped-per-sweep-cap"
    assert sum(1 for r in results if r.action == "labeled") == pr_nudge._MAX_PER_SWEEP


def test_error_after_a_posted_nudge_keeps_the_result_and_stops():
    now = datetime.now(timezone.utc)
    stale = [
        {"number": n, "title": f"PR {n}", "draft": False,
         "created_at": (now - timedelta(days=30)).isoformat(), "updated_at": (now - timedelta(days=30)).isoformat()}
        for n in (1, 2, 3)
    ]
    fake = _FakeClient(stale)
    real = fake.request

    def request(method, path, params=None, json=None):
        if "/issues/2/" in path:
            raise httpx.HTTPStatusError("500", request=httpx.Request("POST", "https://x"), response=httpx.Response(500))
        return real(method, path, params=params, json=json)

    fake.request = request
    results = pr_nudge.run_nudge_sweep(fake, "o", "r", stale_days=3, mode="label")
    assert [(r.number, r.action) for r in results] == [(1, "labeled"), (2, "error")]


def test_org_route_sends_a_stale_pr_summary_only_when_something_was_nudged(client, db, user):
    _admin_org(db, user, login="acme")
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.notifications.notify_stale_prs") as notify:
        with patch("src.routers.pr_nudges.GitHubClient") as mock:
            _wire(mock, prs=[_pr(1, 10), _pr(2, 1)])
            client.post("/orgs/acme/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
        assert [p["number"] for p in notify.call_args.args[4]] == [1]
        notify.reset_mock()
        with patch("src.routers.pr_nudges.GitHubClient") as mock:
            _wire(mock, prs=[_pr(2, 1)])  # nothing stale
            client.post("/orgs/acme/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
        assert notify.call_args.args[4] == []


def test_a_failing_summary_alert_does_not_fail_the_nudge(client, db, user):
    _admin_org(db, user, login="acme")
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    with patch("src.routers.pr_nudges.notifications.notify_stale_prs", side_effect=RuntimeError("x")):
        with patch("src.routers.pr_nudges.GitHubClient") as mock:
            _wire(mock, prs=[_pr(1, 10)])
            resp = client.post("/orgs/acme/repos/acme/api/pr-nudges", json={"token": "ghp_admin"})
    assert resp.status_code == 200


def test_dry_run_reports_what_would_be_posted_without_writing_or_notifying(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    prs = [_pr(1, 10), _pr(2, 1), _pr(3, 10)]
    comments_for = {3: [{"body": "ping <!-- clevis:pr-nudge -->", "user": {"type": "Bot"}}]}

    with patch("src.routers.pr_nudges.GitHubClient") as mock, patch("src.routers.pr_nudges.notifications") as notif:
        inst = _wire(mock, prs=prs)
        inst.request_paginated.side_effect = lambda path, params=None, **_: (
            prs if path.endswith("/pulls") else comments_for.get(int(path.split("/")[-2]), [])
        )
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin", "dry_run": True})

    assert resp.status_code == 200
    body = resp.json()
    assert body["dry_run"] is True
    assert {r["number"]: r["action"] for r in body["results"]} == {
        1: "would-comment",
        2: "skipped-not-stale",
        3: "skipped-recent-nudge",  # the already-nudged rule applies to a preview too
    }
    assert not [c for c in inst.request.call_args_list if c[0][0] == "POST"]  # nothing posted
    notif.notify_stale_prs.assert_not_called()
    assert db.query(AuditLog).filter(AuditLog.action == "pr_nudge.sweep").count() == 0
    assert db.query(AuditLog).filter(AuditLog.action == "pr_nudge.preview").count() == 1


def test_dry_run_in_label_mode_reports_would_label(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "label")
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        inst = _wire(mock, prs=[_pr(1, 10)])
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin", "dry_run": True})
    assert [r["action"] for r in resp.json()["results"]] == ["would-label"]
    assert not [c for c in inst.request.call_args_list if c[0][0] == "POST"]


def test_only_prs_limits_a_real_run_to_the_previewed_pull_requests(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    prs = [_pr(1, 10), _pr(2, 10), _pr(3, 10)]  # all stale; only #1 was previewed

    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        inst = _wire(mock, prs=prs)
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_admin", "only_prs": [1]})

    assert resp.status_code == 200
    assert [(r["number"], r["action"]) for r in resp.json()["results"]] == [(1, "commented")]
    posts = [c for c in inst.request.call_args_list if c[0][0] == "POST"]
    assert [p[0][1] for p in posts] == ["/repos/acme/api/issues/1/comments"]


def test_dry_run_read_error_after_a_planned_action_is_raised_not_truncated():
    now = datetime.now(timezone.utc)
    stale = [
        {"number": n, "title": f"PR {n}", "draft": False,
         "created_at": (now - timedelta(days=30)).isoformat(), "updated_at": (now - timedelta(days=30)).isoformat()}
        for n in (1, 2, 3)
    ]
    fake = _FakeClient(stale)
    real = fake.request_paginated

    def paginated(path, params=None, **_):
        if "/issues/2/comments" in path:
            raise httpx.HTTPStatusError("500", request=httpx.Request("GET", "https://x"), response=httpx.Response(500))
        return real(path, params=params)

    fake.request_paginated = paginated
    with pytest.raises(httpx.HTTPStatusError):
        pr_nudge.run_nudge_sweep(fake, "o", "r", stale_days=3, mode="comment", dry_run=True)
    assert fake.writes == []


def test_label_mode_skips_already_labelled_prs_and_they_do_not_use_the_cap():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    total = pr_nudge._MAX_PER_SWEEP + 5
    prs = [
        {
            "number": n,
            "title": f"PR {n}",
            "draft": False,
            "created_at": old,
            "updated_at": old,
            # The oldest `_MAX_PER_SWEEP` were labelled by an earlier run.
            "labels": [{"name": "needs-review"}] if n < pr_nudge._MAX_PER_SWEEP else [],
        }
        for n in range(total)
    ]
    results = pr_nudge.run_nudge_sweep(_FakeClient(prs), "o", "r", stale_days=3, mode="label")
    actions = [r.action for r in results]
    assert actions[: pr_nudge._MAX_PER_SWEEP] == ["skipped-already-labeled"] * pr_nudge._MAX_PER_SWEEP
    assert actions[pr_nudge._MAX_PER_SWEEP :] == ["labeled"] * 5


def test_label_mode_treats_a_differently_cased_existing_label_as_already_labelled():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    prs = [{"number": 1, "title": "PR 1", "draft": False, "created_at": old, "updated_at": old,
            "labels": [{"name": "Needs-Review"}]}]
    fake = _FakeClient(prs)
    results = pr_nudge.run_nudge_sweep(fake, "o", "r", stale_days=3, mode="label")
    assert [r.action for r in results] == ["skipped-already-labeled"]
    assert fake.writes == []


@pytest.mark.parametrize(
    "comment, nudged",
    [
        ({"body": "x <!-- clevis:pr-nudge -->", "user": {"type": "Bot"}, "author_association": "NONE"}, True),
        ({"body": "x <!-- clevis:pr-nudge -->", "user": {"type": "User"}, "author_association": "MEMBER"}, True),
        ({"body": "x <!-- clevis:pr-nudge -->", "user": {"type": "User"}, "author_association": "COLLABORATOR"}, True),
        # The PR's author (or anyone on a public repo) pasting the hidden marker must not switch nudges off.
        ({"body": "x <!-- clevis:pr-nudge -->", "user": {"type": "User"}, "author_association": "CONTRIBUTOR"}, False),
        ({"body": "x <!-- clevis:pr-nudge -->", "user": {"type": "User"}, "author_association": "NONE"}, False),
        ({"body": "x <!-- clevis:pr-nudge -->", "user": None}, False),
        ({"body": "just a comment", "user": {"type": "Bot"}}, False),
    ],
)
def test_only_a_marker_from_the_app_or_a_writer_counts_as_an_earlier_nudge(comment, nudged):
    class _Client:
        def request_paginated(self, path, params=None, **_):
            return [comment, "not a comment object"]

    assert pr_nudge._already_nudged(_Client(), "o", "r", 1) is nudged


def test_the_comment_walk_ends_at_the_page_that_holds_the_nudge_marker():
    pages = iter(
        [
            [{"body": "chat", "user": {"type": "User"}, "author_association": "NONE"}] * 100,
            [{"body": "x <!-- clevis:pr-nudge -->", "user": {"type": "Bot"}}],
            [{"body": "never read"}],
        ]
    )
    read = []

    class _Resp:
        status_code = 200

        def __init__(self, body, has_next):
            self._body, self.headers = body, {"Link": '<https://api.github.com/x?page=2>; rel="next"'} if has_next else {}

        def json(self):
            return self._body

        def raise_for_status(self):
            return None

    class _HttpxClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, headers=None, params=None):
            body = next(pages)
            read.append(body)
            return _Resp(body, has_next=True)

    from src.services.github_client import GitHubClient

    with patch("src.services.github_client.httpx.Client", return_value=_HttpxClient()):
        assert pr_nudge._already_nudged(GitHubClient("t"), "o", "r", 1) is True
    assert len(read) == 2  # the third page was never requested


def test_a_rate_limited_403_names_the_reset_time_instead_of_a_permission(client, db, user):
    _admin_org(db, user)
    set_config("pr_nudge_stale_days", "3")
    set_config("pr_nudge_mode", "comment")
    err = httpx.HTTPStatusError(
        "403",
        request=httpx.Request("GET", "https://api.github.com"),
        response=httpx.Response(403, headers={"Retry-After": "60"}),
    )
    with patch("src.routers.pr_nudges.GitHubClient") as mock:
        mock.return_value.request_paginated.side_effect = err
        resp = client.post("/me/repos/acme/api/pr-nudges", json={"token": "ghp_noscope"})
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("GitHub rate limit reached")
