"""Tests for the org events feed router."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, require_auth
from src.core.db import User, get_db
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.github import router as github_router
from src.routers.github import _evict_expired_events, _events_cache

_ADMIN = UserOut(id=1, email="admin@example.com", name=None, is_workspace_admin=False)


@pytest.fixture(autouse=True)
def _clear_events_cache():
    _events_cache.clear()
    yield
    _events_cache.clear()


@pytest.fixture()
def acme_org(db):
    user = User(id=_ADMIN.id, email=_ADMIN.email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")
    return org


@pytest.fixture()
def events_client(db, acme_org):
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: _ADMIN
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


_PUSH_EVENT = {
    "id": "1",
    "type": "PushEvent",
    "actor": {"login": "alice", "avatar_url": "https://avatars/alice.png"},
    "repo": {"name": "acme/api"},
    "payload": {"ref": "refs/heads/main", "commits": [{"sha": "a"}, {"sha": "b"}, {"sha": "c"}]},
    "created_at": "2026-07-17T10:00:00Z",
}

_LARGE_PUSH_EVENT = {
    "id": "1b",
    "type": "PushEvent",
    "actor": {"login": "alice", "avatar_url": "https://avatars/alice.png"},
    "repo": {"name": "acme/api"},
    # GitHub truncates the embedded commits array at 20 even when more were pushed;
    # `size` carries the true total.
    "payload": {"ref": "refs/heads/main", "size": 50, "commits": [{"sha": str(i)} for i in range(20)]},
    "created_at": "2026-07-17T10:05:00Z",
}

_PR_OPENED_EVENT = {
    "id": "2",
    "type": "PullRequestEvent",
    "actor": {"login": "bob", "avatar_url": "https://avatars/bob.png"},
    "repo": {"name": "acme/worker"},
    "payload": {"action": "opened", "number": 42, "pull_request": {"title": "Fix cache timeout", "merged": False}},
    "created_at": "2026-07-17T09:00:00Z",
}

_PR_MERGED_EVENT = {
    "id": "3",
    "type": "PullRequestEvent",
    "actor": {"login": "bob", "avatar_url": "https://avatars/bob.png"},
    "repo": {"name": "acme/worker"},
    "payload": {"action": "closed", "number": 42, "pull_request": {"title": "Fix cache timeout", "merged": True}},
    "created_at": "2026-07-17T09:30:00Z",
}

_ISSUE_EVENT = {
    "id": "4",
    "type": "IssuesEvent",
    "actor": {"login": "alice", "avatar_url": "https://avatars/alice.png"},
    "repo": {"name": "acme/api"},
    "payload": {"action": "closed", "issue": {"number": 17, "title": "Timeout on scan"}},
    "created_at": "2026-07-17T08:00:00Z",
}

_RELEASE_EVENT = {
    "id": "5",
    "type": "ReleaseEvent",
    "actor": {"login": "alice", "avatar_url": "https://avatars/alice.png"},
    "repo": {"name": "acme/api"},
    "payload": {"release": {"tag_name": "v0.4.1"}},
    "created_at": "2026-07-15T00:00:00Z",
}

_CREATE_EVENT = {
    "id": "6",
    "type": "CreateEvent",
    "actor": {"login": "alice", "avatar_url": "https://avatars/alice.png"},
    "repo": {"name": "acme/api"},
    "payload": {"ref_type": "branch", "ref": "feature-x"},
    "created_at": "2026-07-14T00:00:00Z",
}

_UNKNOWN_EVENT = {
    "id": "7",
    "type": "WatchEvent",
    "actor": {"login": "alice", "avatar_url": "https://avatars/alice.png"},
    "repo": {"name": "acme/api"},
    "payload": {},
    "created_at": "2026-07-13T00:00:00Z",
}

_BOT_EVENT = {
    "id": "8",
    "type": "PushEvent",
    "actor": {"login": "dependabot[bot]", "avatar_url": "https://avatars/dependabot.png"},
    "repo": {"name": "acme/api"},
    "payload": {"ref": "refs/heads/main", "commits": [{"sha": "a"}]},
    "created_at": "2026-07-12T00:00:00Z",
}


def test_events_summarizes_each_event_type(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [
            _PUSH_EVENT, _PR_OPENED_EVENT, _PR_MERGED_EVENT, _ISSUE_EVENT, _RELEASE_EVENT, _CREATE_EVENT, _UNKNOWN_EVENT,
        ]
        resp = events_client.post("/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 200
    events = resp.json()["events"]
    summaries = {e["id"]: e["summary"] for e in events}
    assert summaries["1"] == "pushed 3 commits to main"
    assert summaries["2"] == "opened PR #42: Fix cache timeout"
    assert summaries["3"] == "merged PR #42: Fix cache timeout"
    assert summaries["4"] == "closed issue #17: Timeout on scan"
    assert summaries["5"] == "created release v0.4.1"
    assert summaries["6"] == "created branch feature-x"
    assert summaries["7"] == "WatchEvent"


def test_events_push_summary_uses_true_total_not_truncated_commit_list(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_LARGE_PUSH_EVENT]
        resp = events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 200
    assert resp.json()["events"][0]["summary"] == "pushed 50 commits to main"


def test_events_excludes_bot_actors(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT, _BOT_EVENT]
        resp = events_client.post("/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 200
    events = resp.json()["events"]
    assert len(events) == 1
    assert events[0]["actor"] == "alice"


def test_events_passes_per_page_through(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = []
        events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234", "per_page": 10}
        )
    mock_client.return_value.request.assert_called_once_with(
        "GET", "/orgs/acme/events", params={"per_page": 10}
    )


def test_events_second_call_is_served_from_cache(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        first = events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"}
        )
        second = events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()
    mock_client.return_value.request.assert_called_once()


def test_events_different_tokens_are_not_served_from_the_same_cache_entry(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        events_client.post("/github/orgs/acme/events", json={"token": "ghp_token_one_1234567890123456789"})
        events_client.post("/github/orgs/acme/events", json={"token": "ghp_token_two_1234567890123456789"})
    assert mock_client.return_value.request.call_count == 2


def test_events_evicts_expired_entries_from_the_cache(events_client):
    # token_hash rotates hourly with each installation token, so stale entries must be pruned.
    import time as time_module

    stale_key = ("other-org", "deadbeef", 30)
    _events_cache[stale_key] = (time_module.monotonic() - 10_000, {"org": "other-org", "events": []})

    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        resp = events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    assert resp.status_code == 200
    assert stale_key not in _events_cache


def test_evicting_an_entry_another_thread_already_removed_does_not_raise(monkeypatch):
    # org_events runs in the threadpool, so two requests can sweep the same expired key. The loser
    # of that race must not turn the activity feed request into a 500.
    class _RacyCache(dict):
        def items(self):
            snapshot = list(super().items())
            self.clear()  # a concurrent sweep removed everything after we read the snapshot
            return snapshot

    racy = _RacyCache({("acme", "hash", 30): (0.0, {"org": "acme", "events": []})})
    monkeypatch.setattr("src.routers.github._events_cache", racy)

    _evict_expired_events(10_000.0)

    assert racy == {}


def test_events_non_list_response_returns_502(events_client):
    # GitHubClient.request falls back to `{}` on an empty response body -- a non-list
    # response must surface as an error, not silently render as "no events".
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = {}
        resp = events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"}
        )
    assert resp.status_code == 502


def test_events_no_installation_and_no_token_returns_400(events_client):
    resp = events_client.post("/github/orgs/acme/events", json={})
    assert resp.status_code == 400


def test_events_maps_github_status_error_to_400(events_client):
    response = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/x"))
    error = httpx.HTTPStatusError("missing", request=response.request, response=response)
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = error
        resp = events_client.post("/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 400
    assert "404" in resp.json()["detail"]


def test_events_maps_github_request_error_to_503(events_client):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.side_effect = httpx.RequestError("boom")
        resp = events_client.post("/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"})
    assert resp.status_code == 503


def test_events_unknown_org_returns_404(db):
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: _ADMIN
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    resp = client.post("/github/orgs/does-not-exist/events", json={})
    assert resp.status_code == 404


def test_events_non_member_forbidden(db):
    org_repo.get_or_create(db, github_login="acme")
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=99, email="outsider@example.com", name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    resp = client.post("/github/orgs/acme/events", json={})
    assert resp.status_code == 404


# repo_events-backed path: only orgs with a connected GitHub App installation get ingested events.


def _insert_repo_event(db, tenant_id, *, delivery_id, event_type, actor, repo, summary, occurred_at):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    db.execute(
        text(
            "INSERT INTO repo_events (tenant_id, delivery_id, event_type, actor, actor_avatar, repo, summary, occurred_at) "
            "VALUES (:tenant_id, :delivery_id, :event_type, :actor, '', :repo, :summary, :occurred_at)"
        ),
        {
            "tenant_id": tenant_id,
            "delivery_id": delivery_id,
            "event_type": event_type,
            "actor": actor,
            "repo": repo,
            "summary": summary,
            "occurred_at": occurred_at,
        },
    )
    db.commit()


@pytest.fixture()
def acme_org_with_installation(db, acme_org):
    installation_repo.create(db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=acme_org.id)
    return acme_org


def test_events_served_from_repo_events_when_an_installation_is_connected(events_client, db, acme_org_with_installation):
    now = datetime.now(timezone.utc)
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id,
        delivery_id="d1", event_type="push", actor="alice", repo="acme/api", summary="pushed 2 commits to main", occurred_at=now,
    )

    with patch("src.routers.github.GitHubClient") as mock_client:
        resp = events_client.post("/github/orgs/acme/events", json={})

    assert resp.status_code == 200
    mock_client.assert_not_called()
    events = resp.json()["events"]
    assert len(events) == 1
    assert events[0]["type"] == "PushEvent"  # mapped back from repo_events' lowercase "push"
    assert events[0]["actor"] == "alice"
    assert events[0]["summary"] == "pushed 2 commits to main"


def test_events_from_repo_events_orders_newest_first_and_respects_per_page(events_client, db, acme_org_with_installation):
    now = datetime.now(timezone.utc)
    for i in range(3):
        _insert_repo_event(
            db, acme_org_with_installation.tenant_id,
            delivery_id=f"d{i}", event_type="push", actor="alice", repo="acme/api", summary=f"push {i}",
            occurred_at=now - timedelta(minutes=3 - i),
        )

    resp = events_client.post("/github/orgs/acme/events", json={"per_page": 2})

    assert resp.status_code == 200
    summaries = [e["summary"] for e in resp.json()["events"]]
    assert summaries == ["push 2", "push 1"]  # newest first, capped at per_page


def test_events_from_repo_events_excludes_bot_actors(events_client, db, acme_org_with_installation):
    now = datetime.now(timezone.utc)
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id,
        delivery_id="d1", event_type="push", actor="alice", repo="acme/api", summary="pushed", occurred_at=now,
    )
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id,
        delivery_id="d2", event_type="push", actor="dependabot[bot]", repo="acme/api", summary="pushed", occurred_at=now,
    )

    resp = events_client.post("/github/orgs/acme/events", json={})

    events = resp.json()["events"]
    assert len(events) == 1
    assert events[0]["actor"] == "alice"


def test_events_from_repo_events_maps_all_five_tracked_types_back_to_github_style(
    events_client, db, acme_org_with_installation
):
    now = datetime.now(timezone.utc)
    for i, event_type in enumerate(["push", "pull_request", "issues", "release", "create"]):
        _insert_repo_event(
            db, acme_org_with_installation.tenant_id,
            delivery_id=f"t{i}", event_type=event_type, actor="alice", repo="acme/api", summary=event_type,
            occurred_at=now - timedelta(minutes=i),
        )

    resp = events_client.post("/github/orgs/acme/events", json={})

    types_by_summary = {e["summary"]: e["type"] for e in resp.json()["events"]}
    assert types_by_summary == {
        "push": "PushEvent",
        "pull_request": "PullRequestEvent",
        "issues": "IssuesEvent",
        "release": "ReleaseEvent",
        "create": "CreateEvent",
    }


def test_events_falls_back_to_live_github_when_the_installation_has_no_installation_id(events_client, db, acme_org):
    # An installation row with no installation_id has no real App behind it, so nothing ever
    # populated repo_events; it must not count as "connected".
    installation_repo.create(db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=None, org_id=acme_org.id)

    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        resp = events_client.post("/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    mock_client.assert_called_once()
    assert resp.json()["events"][0]["actor"] == "alice"


def test_events_fall_back_to_live_github_when_installation_connected_but_repo_events_empty(
    events_client, db, acme_org_with_installation
):
    # App-connected org with empty repo_events must fall through to live GitHub, not a blank feed.
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        resp = events_client.post(
            "/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"}
        )

    assert resp.status_code == 200
    mock_client.assert_called_once()
    assert resp.json()["events"][0]["actor"] == "alice"


def test_events_falls_back_to_live_github_when_no_installation_is_connected(events_client, acme_org):
    # PAT-only org (no installation) uses the live-GitHub path.

    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        resp = events_client.post("/github/orgs/acme/events", json={"token": "ghp_testtoken123456789012345678901234"})

    assert resp.status_code == 200
    mock_client.assert_called_once()
    assert resp.json()["events"][0]["actor"] == "alice"


@pytest.mark.parametrize(
    "path,field,bad",
    [
        ("events", "per_page", 0),
        ("events", "per_page", -1),
        ("events", "per_page", 101),
        ("failed-runs", "limit", 0),
        ("failed-runs", "limit", 101),
        ("release-timeline", "days", 0),
        ("release-timeline", "days", 366),
        ("release-timeline", "days", 10**12),
    ],
)
def test_org_feed_inputs_out_of_range_are_rejected_with_422(events_client, path, field, bad):
    resp = events_client.post(f"/github/orgs/acme/{path}", json={field: bad})
    assert resp.status_code == 422


# A heatmap week drills down to its events (#1286): since/until are inclusive UTC days.


def test_events_from_repo_events_can_be_limited_to_a_window(events_client, db, acme_org_with_installation):
    tenant = acme_org_with_installation.tenant_id
    for delivery, at in [
        ("before", datetime(2026, 11, 7, 23, 59, tzinfo=timezone.utc)),
        ("first", datetime(2026, 11, 8, 0, 0, tzinfo=timezone.utc)),
        ("last", datetime(2026, 11, 14, 23, 59, tzinfo=timezone.utc)),
        ("after", datetime(2026, 11, 15, 0, 0, tzinfo=timezone.utc)),
    ]:
        _insert_repo_event(
            db, tenant, delivery_id=delivery, event_type="push", actor="alice", repo="acme/api", summary=delivery, occurred_at=at
        )

    resp = events_client.post("/github/orgs/acme/events", json={"since": "2026-11-08", "until": "2026-11-14"})

    assert resp.status_code == 200
    assert [e["summary"] for e in resp.json()["events"]] == ["last", "first"]


def test_a_quiet_window_is_an_empty_answer_not_a_fall_through_to_live_github(events_client, acme_org_with_installation):
    with patch("src.routers.github.GitHubClient") as mock_client:
        resp = events_client.post("/github/orgs/acme/events", json={"since": "2020-01-01", "until": "2020-01-07"})

    assert resp.status_code == 200 and resp.json()["events"] == []
    mock_client.assert_not_called()


def test_a_window_narrows_the_live_github_events_too(events_client, acme_org):
    old = {**_PUSH_EVENT, "id": "99", "created_at": "2020-01-01T00:00:00Z"}
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT, old]
        resp = events_client.post(
            "/github/orgs/acme/events",
            json={"token": "ghp_testtoken123456789012345678901234", "since": "2020-01-01", "until": "2020-01-31"},
        )

    assert [e["id"] for e in resp.json()["events"]] == ["99"]
    # The window is applied after the call; one sentinel past the page is asked for so
    # a capped week is confirmed by an extra in-window event, not a merely full page.
    mock_client.return_value.request.assert_called_once_with("GET", "/orgs/acme/events", params={"per_page": 31})


@pytest.mark.parametrize(
    "body",
    [
        {"since": "2026-11-10", "until": "2026-11-09"},
        {"since": "2026-01-01", "until": "2026-12-31"},
        {"since": "not-a-date"},
    ],
)
def test_an_invalid_window_is_rejected(events_client, acme_org, body):
    assert events_client.post("/github/orgs/acme/events", json=body).status_code == 422



def _week_window(days_ago=14):
    start = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date()
    return start, {"since": start.isoformat(), "until": (start + timedelta(days=6)).isoformat()}


def test_a_bot_only_window_says_so_instead_of_no_events(events_client, db, acme_org_with_installation):
    start, window = _week_window()
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id, delivery_id="bot1", event_type="push",
        actor="dependabot[bot]", repo="acme/api", summary="pushed", occurred_at=datetime(start.year, start.month, start.day, 12, tzinfo=timezone.utc),
    )

    resp = events_client.post("/github/orgs/acme/events", json=window)

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "bots_only"


def test_a_window_before_the_retention_cutoff_says_so(events_client, acme_org_with_installation):
    resp = events_client.post("/github/orgs/acme/events", json={"since": "2020-01-01", "until": "2020-01-07"})

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "before_retention"


def test_a_window_with_more_events_than_the_page_is_marked_capped(events_client, db, acme_org_with_installation):
    start, window = _week_window()
    for i in range(3):
        _insert_repo_event(
            db, acme_org_with_installation.tenant_id, delivery_id=f"c{i}", event_type="push",
            actor="alice", repo="acme/api", summary=f"push {i}",
            occurred_at=datetime(start.year, start.month, start.day, 12, i, tzinfo=timezone.utc),
        )

    resp = events_client.post("/github/orgs/acme/events", json={**window, "per_page": 2})

    assert len(resp.json()["events"]) == 2 and resp.json()["window_note"] == "capped"


def test_a_live_window_older_than_the_fetched_page_says_so(events_client, acme_org):
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = [_PUSH_EVENT]
        resp = events_client.post(
            "/github/orgs/acme/events",
            json={"token": "ghp_test", "since": "2020-01-01", "until": "2020-01-07"},
        )

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "beyond_live_history"


def _live_window(events_client, raw_events, window, per_page=None):
    body = {"token": "ghp_test", **window}
    if per_page is not None:
        body["per_page"] = per_page
    with patch("src.routers.github.GitHubClient") as mock_client:
        mock_client.return_value.request.return_value = raw_events
        return events_client.post("/github/orgs/acme/events", json=body)


def test_a_live_week_only_partly_covered_by_a_full_page_says_so(events_client, acme_org):
    # No App: one full live page, its oldest event mid-week -- the week's start was
    # never searched, so the one event shown must not look like the whole week.
    newer = {**_PUSH_EVENT, "id": "20", "created_at": "2026-07-20T10:00:00Z"}
    sentinel = {**_PUSH_EVENT, "id": "22", "created_at": "2026-07-16T10:00:00Z"}
    resp = _live_window(
        events_client, [newer, _PUSH_EVENT, sentinel], {"since": "2026-07-13", "until": "2026-07-19"}, per_page=2
    )

    assert [e["id"] for e in resp.json()["events"]] == ["1", "22"]
    assert resp.json()["window_note"] == "partial_live_history"


def test_a_live_week_partly_covered_says_so_even_when_only_bots_were_found(events_client, acme_org):
    newer = {**_PUSH_EVENT, "id": "20", "created_at": "2026-07-20T10:00:00Z"}
    bot = {**_BOT_EVENT, "created_at": "2026-07-17T10:00:00Z"}
    older_bot = {**_BOT_EVENT, "id": "23", "created_at": "2026-07-16T10:00:00Z"}
    resp = _live_window(
        events_client, [newer, bot, older_bot], {"since": "2026-07-13", "until": "2026-07-19"}, per_page=2
    )

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "partial_live_history"


def test_a_live_week_filling_the_page_is_marked_capped(events_client, acme_org):
    # The sentinel (third event, also in the week) confirms the overflow.
    sentinel = {**_PUSH_EVENT, "id": "24", "created_at": "2026-07-16T10:00:00Z"}
    resp = _live_window(
        events_client,
        [_PUSH_EVENT, _PR_OPENED_EVENT, sentinel],
        {"since": "2026-07-13", "until": "2026-07-19"},
        per_page=2,
    )

    assert len(resp.json()["events"]) == 2 and resp.json()["window_note"] == "capped"


def test_a_merely_full_live_page_is_not_capped(events_client, acme_org):
    # Exactly per_page in the week and the sentinel slot came back empty: the week
    # may hold exactly that many, so no capped note.
    resp = _live_window(
        events_client,
        [_PUSH_EVENT, _PR_OPENED_EVENT],
        {"since": "2026-07-13", "until": "2026-07-19"},
        per_page=2,
    )

    assert len(resp.json()["events"]) == 2 and resp.json()["window_note"] is None


def test_a_live_bot_only_week_says_so(events_client, acme_org):
    resp = _live_window(events_client, [_BOT_EVENT], {"since": "2026-07-12", "until": "2026-07-18"})

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "bots_only"


def test_a_live_week_is_not_partial_when_the_page_was_not_full(events_client, acme_org):
    # GitHub returned everything it has (page not full): a quiet start to the week is
    # a real answer, not a partial list.
    resp = _live_window(events_client, [_PUSH_EVENT], {"since": "2026-07-13", "until": "2026-07-19"})

    assert len(resp.json()["events"]) == 1 and resp.json()["window_note"] is None


def test_a_live_week_is_not_partial_when_the_page_reaches_before_it(events_client, acme_org):
    older = {**_PUSH_EVENT, "id": "21", "created_at": "2026-07-10T10:00:00Z"}
    resp = _live_window(
        events_client, [_PUSH_EVENT, older], {"since": "2026-07-13", "until": "2026-07-19"}, per_page=2
    )

    assert [e["id"] for e in resp.json()["events"]] == ["1"]
    assert resp.json()["window_note"] is None


def test_a_live_page_reaching_exactly_the_window_start_is_partial(events_client, acme_org):
    # Boundary: the oldest fetched event sits exactly at since 00:00 UTC, so the
    # window start was reached, but more events may share that timestamp.
    at_start = {**_PUSH_EVENT, "id": "25", "created_at": "2026-07-13T00:00:00Z"}
    newer = {**_PUSH_EVENT, "id": "26", "created_at": "2026-07-20T10:00:00Z"}
    mid = {**_PUSH_EVENT, "id": "27", "created_at": "2026-07-17T10:00:00Z"}
    resp = _live_window(
        events_client, [newer, mid, at_start], {"since": "2026-07-13", "until": "2026-07-19"}, per_page=2
    )

    assert [e["id"] for e in resp.json()["events"]] == ["27", "25"]
    # A full page ending exactly at the start may hide more events at that
    # same timestamp, so the week cannot be called complete.
    assert resp.json()["window_note"] == "partial_live_history"


def test_a_short_live_page_straddling_the_age_limit_is_partial(events_client, acme_org):
    # The documented 30-day age limit falls inside this week: the one surviving
    # event makes the page short, but the week's first days were never searched.
    today = datetime.now(timezone.utc).date()
    since = today - timedelta(days=33)
    until = today - timedelta(days=27)
    survivor = {**_PUSH_EVENT, "created_at": f"{(today - timedelta(days=28)).isoformat()}T10:00:00Z"}
    resp = _live_window(
        events_client, [survivor], {"since": since.isoformat(), "until": until.isoformat()}
    )

    assert len(resp.json()["events"]) == 1
    assert resp.json()["window_note"] == "partial_live_history"


def test_an_empty_live_page_for_an_old_window_is_beyond_live_history(events_client, acme_org):
    # No oldest event to compare against, but the live feed's age limit alone says
    # a 2020 week was never searched, however empty the page is.
    resp = _live_window(events_client, [], {"since": "2020-01-01", "until": "2020-01-07"})

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "beyond_live_history"


def test_an_empty_live_page_for_a_recent_window_is_just_quiet(events_client, acme_org):
    start, window = _week_window(days_ago=7)
    resp = _live_window(events_client, [], window)

    assert resp.json()["events"] == [] and resp.json()["window_note"] is None


def test_a_short_live_page_does_not_hide_the_age_limit(events_client, acme_org):
    # One recent event, page far from full: a week ending past the live feed's age
    # limit was still never searched.
    resp = _live_window(events_client, [_PUSH_EVENT], {"since": "2020-01-01", "until": "2020-01-07"})

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "beyond_live_history"


def test_a_retained_event_from_the_era_clears_the_retention_note(
    events_client, db, acme_org_with_installation
):
    # A stored event older than the empty 2020 week proves retention never purged
    # that era, so the empty week is quiet, not a retention gap.
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id, delivery_id="old1", event_type="push",
        actor="alice", repo="acme/api", summary="pushed",
        occurred_at=datetime(2019, 12, 31, 12, tzinfo=timezone.utc),
    )

    resp = events_client.post("/github/orgs/acme/events", json={"since": "2020-01-01", "until": "2020-01-07"})

    assert resp.json()["events"] == [] and resp.json()["window_note"] is None


def test_a_window_straddling_the_retention_cutoff_is_before_retention(
    events_client, acme_org_with_installation
):
    from src.services.retention_sweep import REPO_EVENTS, retention_days

    days = retention_days(REPO_EVENTS)
    until = datetime.now(timezone.utc).date() - timedelta(days=days) + timedelta(days=2)
    since = until - timedelta(days=6)
    resp = events_client.post(
        "/github/orgs/acme/events", json={"since": since.isoformat(), "until": until.isoformat()}
    )

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "before_retention"


def test_a_survivor_after_the_retention_cutoff_still_flags_the_week(
    events_client, db, acme_org_with_installation
):
    # A human event surviving after the cutoff does not make the week complete:
    # its earlier days may have aged out of the stored history.
    from src.services.retention_sweep import REPO_EVENTS, retention_days

    days = retention_days(REPO_EVENTS)
    until = datetime.now(timezone.utc).date() - timedelta(days=days) + timedelta(days=2)
    since = until - timedelta(days=6)
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id, delivery_id="survivor1", event_type="push",
        actor="alice", repo="acme/api", summary="pushed",
        occurred_at=datetime(until.year, until.month, until.day, 12, tzinfo=timezone.utc),
    )
    resp = events_client.post(
        "/github/orgs/acme/events", json={"since": since.isoformat(), "until": until.isoformat()}
    )

    assert len(resp.json()["events"]) == 1
    assert resp.json()["window_note"] == "before_retention"


def test_a_row_that_aged_past_the_cutoff_between_sweeps_does_not_clear_a_purged_week(
    events_client, db, acme_org_with_installation
):
    from src.services.retention_sweep import REPO_EVENTS, retention_days

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days(REPO_EVENTS))
    _insert_repo_event(
        db, acme_org_with_installation.tenant_id, delivery_id="aged", event_type="push",
        actor="alice", repo="acme/api", summary="pushed", occurred_at=cutoff - timedelta(hours=3),
    )
    until = cutoff.date() - timedelta(days=3)

    resp = events_client.post(
        "/github/orgs/acme/events", json={"since": (until - timedelta(days=6)).isoformat(), "until": until.isoformat()}
    )

    assert resp.json()["events"] == [] and resp.json()["window_note"] == "before_retention"
