"""Tests for the S6 aggregates-first activity-summary endpoints (JSON + SSE), the first
concrete piece of the feat/aggregates-api-sse foundation -- see docs/plan.md's S6 section."""

import asyncio
import json
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.auth import UserOut, current_session_claims, require_auth
from src.core.db import User, get_db
from src.repositories import installation_repo, org_membership_repo, org_repo
from src.routers.github import _activity_summary_stream, router as github_router
from src.schemas.github import ActivitySummaryResponse

_MEMBER = UserOut(id=1, email="member@example.com", name=None, is_workspace_admin=False)


@pytest.fixture()
def acme_org(db):
    user = User(id=_MEMBER.id, email=_MEMBER.email, name=None, password_hash=None, is_workspace_admin=False)
    db.add(user)
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=user.id, role="member")
    return org


@pytest.fixture()
def acme_org_with_installation(db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=7, org_id=acme_org.id
    )
    return acme_org


@pytest.fixture()
def client(db, acme_org):
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: _MEMBER
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _insert_daily_count(db, tenant_id, *, repo, event_type, day, count):
    db.execute(text(f"SET app.tenant_id = {int(tenant_id)}"))
    db.execute(
        text(
            "INSERT INTO repo_event_daily_counts (tenant_id, repo, event_type, day, count) "
            "VALUES (:tenant_id, :repo, :event_type, :day, :count)"
        ),
        {"tenant_id": tenant_id, "repo": repo, "event_type": event_type, "day": day, "count": count},
    )
    db.commit()


def test_activity_summary_sums_counts_within_the_window(client, db, acme_org_with_installation):
    today = date.today()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today, count=3)
    _insert_daily_count(
        db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today - timedelta(days=1), count=2
    )

    resp = client.get("/github/orgs/acme/activity-summary")

    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is True
    assert body["totals"] == [{"repo": "acme/api", "event_type": "push", "count": 5}]


def test_activity_summary_excludes_counts_outside_the_window(client, db, acme_org_with_installation):
    today = date.today()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today, count=3)
    _insert_daily_count(
        db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today - timedelta(days=10), count=99
    )

    resp = client.get("/github/orgs/acme/activity-summary", params={"days": 7})

    assert resp.json()["totals"] == [{"repo": "acme/api", "event_type": "push", "count": 3}]


def test_activity_summary_cutoff_uses_utc_calendar_not_host_local_time(client, db, acme_org_with_installation, monkeypatch):
    """RepoEventDailyCount.day is always a UTC date, so the cutoff must be derived from the
    UTC calendar, not date.today()'s host-local one -- a host running behind UTC could
    otherwise treat the newest UTC day's row as not-yet-arrived and omit it."""
    import src.routers.github as github_module

    fixed_now = datetime(2026, 1, 10, 0, 30, tzinfo=timezone.utc)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(github_module, "datetime", _FixedDateTime)

    # days=1 -> cutoff must be the UTC date of fixed_now (Jan 10), not Jan 9, which is
    # what a host running e.g. US-Pacific local time (UTC-8) would compute at this same
    # instant via date.today().
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=date(2026, 1, 10), count=7)
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=date(2026, 1, 9), count=99)

    resp = client.get("/github/orgs/acme/activity-summary", params={"days": 1})

    assert resp.json()["totals"] == [{"repo": "acme/api", "event_type": "push", "count": 7}]


def test_activity_summary_groups_by_repo_and_event_type(client, db, acme_org_with_installation):
    today = date.today()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today, count=1)
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="issues", day=today, count=2)
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/worker", event_type="push", day=today, count=4)

    resp = client.get("/github/orgs/acme/activity-summary")

    totals = {(t["repo"], t["event_type"]): t["count"] for t in resp.json()["totals"]}
    assert totals == {("acme/api", "push"): 1, ("acme/api", "issues"): 2, ("acme/worker", "push"): 4}


def test_activity_summary_days_param_is_clamped_to_max(client, db, acme_org_with_installation):
    resp = client.get("/github/orgs/acme/activity-summary", params={"days": 100_000})
    assert resp.status_code == 200
    assert resp.json()["days"] == 90


def test_activity_summary_days_param_is_clamped_to_min(client, db, acme_org_with_installation):
    resp = client.get("/github/orgs/acme/activity-summary", params={"days": 0})
    assert resp.status_code == 200
    assert resp.json()["days"] == 1


def test_activity_summary_returns_empty_and_unconnected_for_legacy_pat_org(client, acme_org):
    # acme_org has no installation fixture -- repo_event_daily_counts is never populated
    # for a tenant without one (same gating as org_events' repo_events path).
    resp = client.get("/github/orgs/acme/activity-summary")

    assert resp.status_code == 200
    body = resp.json()
    assert body["connected"] is False
    assert body["totals"] == []


def test_activity_summary_treats_installation_without_installation_id_as_unconnected(client, db, acme_org):
    installation_repo.create(
        db, account_login="acme", account_type="Organization", auth_mode="app", installation_id=None, org_id=acme_org.id
    )

    resp = client.get("/github/orgs/acme/activity-summary")

    assert resp.json()["connected"] is False


def test_activity_summary_unknown_org_returns_404(client):
    resp = client.get("/github/orgs/does-not-exist/activity-summary")
    assert resp.status_code == 404


def test_activity_summary_non_member_forbidden(db, acme_org):
    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: UserOut(
        id=99, email="outsider@example.com", name=None, is_workspace_admin=False
    )
    app.dependency_overrides[get_db] = lambda: db
    outsider_client = TestClient(app)

    resp = outsider_client.get("/github/orgs/acme/activity-summary")
    assert resp.status_code == 403


# SSE stream tested against the generator function directly (not through TestClient's own
# streaming, which would require a real multi-second wait per poll interval); a tiny
# poll_interval keeps these tests fast.


async def _take(agen, n):
    out = []
    for _ in range(n):
        out.append(await agen.__anext__())
    return out


def _reuse_session(session):
    """A `session_scope` for _activity_summary_stream that hands each poll the test's own
    transaction-scoped fixture session (so it can see uncommitted fixture rows) and skips
    the real per-poll teardown, which would roll the fixture data back."""

    @contextmanager
    def _scope():
        yield session

    return _scope


@pytest.mark.asyncio
async def test_stream_emits_a_real_event_first_then_heartbeats_when_unchanged(db, acme_org_with_installation, rbac_ctx_factory):
    today = date.today()
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today, count=1)
    ctx = rbac_ctx_factory(acme_org_with_installation)

    gen = _activity_summary_stream("acme", ctx, days=7, poll_interval=0, session_scope=_reuse_session(db))
    first, second = await _take(gen, 2)
    await gen.aclose()

    assert first.startswith("event: activity_summary\ndata: ")
    payload = json.loads(first.removeprefix("event: activity_summary\ndata: ").strip())
    assert payload["totals"] == [{"repo": "acme/api", "event_type": "push", "count": 1}]
    assert second == ": heartbeat\n\n"


@pytest.mark.asyncio
async def test_stream_emits_a_new_event_when_the_aggregate_changes(db, acme_org_with_installation, rbac_ctx_factory):
    today = date.today()
    ctx = rbac_ctx_factory(acme_org_with_installation)

    gen = _activity_summary_stream("acme", ctx, days=7, poll_interval=0, session_scope=_reuse_session(db))
    (first,) = await _take(gen, 1)
    _insert_daily_count(db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=today, count=1)
    (second,) = await _take(gen, 1)
    await gen.aclose()

    assert json.loads(first.removeprefix("event: activity_summary\ndata: ").strip())["totals"] == []
    assert second.startswith("event: activity_summary\ndata: ")


@pytest.mark.asyncio
async def test_stream_reports_unconnected_for_a_legacy_pat_org(db, acme_org, rbac_ctx_factory):
    ctx = rbac_ctx_factory(acme_org)

    gen = _activity_summary_stream("acme", ctx, days=7, poll_interval=0, session_scope=_reuse_session(db))
    (first,) = await _take(gen, 1)
    await gen.aclose()

    payload = json.loads(first.removeprefix("event: activity_summary\ndata: ").strip())
    assert payload["connected"] is False


@pytest.mark.asyncio
async def test_stream_opens_and_tears_down_a_fresh_session_per_poll(monkeypatch):
    """The SSE stream must not reuse the request-scoped `Depends(get_db)` session (FastAPI
    tears that down as soon as the handler returns the StreamingResponse), and it must not
    hold ONE session open across the whole stream either -- an open Session pins a pooled
    connection, so a few idle streams would exhaust the pool. Each poll gets its own
    SessionLocal(), closed before the next poll."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import src.routers.github as github_module

    sessions: list = []

    def _fake_session_local():
        s = MagicMock()
        sessions.append(s)
        return s

    monkeypatch.setattr(github_module, "SessionLocal", _fake_session_local)
    monkeypatch.setattr(
        github_module,
        "_activity_summary_snapshot",
        lambda db, org_login, ctx, days: ActivitySummaryResponse(
            org=org_login, days=days, connected=False, generated_at=datetime.now(timezone.utc), totals=[]
        ),
    )

    ctx = SimpleNamespace(org=SimpleNamespace(tenant_id=42), membership=SimpleNamespace(user_id=7))
    gen = github_module._activity_summary_stream("acme", ctx, days=1, poll_interval=0)
    await _take(gen, 2)
    await gen.aclose()

    # One session per poll, each closed (not left holding a connection across the sleep).
    assert len(sessions) >= 2
    for s in sessions:
        executed_sql = [c.args[0].text for c in s.execute.call_args_list]
        assert "SET LOCAL app.tenant_id = 42" in executed_sql
        assert "SET LOCAL app.user_id = 7" in executed_sql
        assert any(sql.startswith("SET LOCAL statement_timeout") for sql in executed_sql)
        assert "RESET app.tenant_id" in executed_sql
        s.close.assert_called_once()


def test_teardown_stream_session_invalidates_connection_when_reset_fails():
    """app.tenant_id/app.user_id are session context, so a teardown that fails partway
    (RESET or commit raises) must discard the pooled connection rather than close() it back
    into the pool still tenant-scoped -- same contract as src.core.db.get_db's teardown."""
    from unittest.mock import MagicMock

    from src.routers.github import _teardown_stream_session

    db = MagicMock()
    db.execute.side_effect = RuntimeError("connection dropped mid-RESET")

    _teardown_stream_session(db)

    db.invalidate.assert_called_once()
    db.close.assert_not_called()


@pytest.fixture()
def rbac_ctx_factory(db):
    from src.core.rbac import OrgContext, set_tenant_session_context
    from src.repositories import tenant_repo

    def _make(org):
        set_tenant_session_context(db, org.tenant_id, _MEMBER.id)
        membership = tenant_repo.get_membership(db, org.tenant_id, _MEMBER.id)
        return OrgContext(org=org, membership=membership)

    return _make


@pytest.mark.asyncio
async def test_stream_route_survives_the_request_session_closing_before_the_body_streams(db, acme_org_with_installation, monkeypatch):
    """Regression for #642: FastAPI 0.116 tears down `Depends(get_db)` as soon as the handler
    returns the StreamingResponse, expiring and detaching the ORM objects in the OrgContext. The
    generator must read plain ints, not those instances. Drives the real route and dependency stack
    over raw ASGI (TestClient buffers the whole body, and this stream only ends after 15 minutes)."""
    import src.routers.github as github_module

    _insert_daily_count(
        db, acme_org_with_installation.tenant_id, repo="acme/api", event_type="push", day=date.today(), count=4
    )

    class _PollSession:
        """The test's transaction stands in for SessionLocal(); lifecycle calls are no-ops."""

        def __getattr__(self, name):
            return getattr(db, name)

        def close(self):
            pass

        def rollback(self):
            pass

        def commit(self):
            pass

    monkeypatch.setattr(github_module, "SessionLocal", _PollSession)

    def _closing_get_db():
        try:
            yield db
        finally:  # what get_db's teardown does to the request's instances
            db.expire_all()
            db.expunge_all()

    app = FastAPI()
    app.include_router(github_router)
    app.dependency_overrides[require_auth] = lambda: _MEMBER
    app.dependency_overrides[current_session_claims] = lambda: {"token_version": 0, "exp": time.time() + 600}
    app.dependency_overrides[get_db] = _closing_get_db

    class _Enough(Exception):
        pass

    sent: list[dict] = []

    async def receive():
        await asyncio.Event().wait()  # no client disconnect

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            raise _Enough

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/github/orgs/acme/activity-summary/stream",
        "raw_path": b"/github/orgs/acme/activity-summary/stream",
        "query_string": b"",
        "headers": [],
        "client": ("testclient", 5000),
        "server": ("testserver", 80),
    }
    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=20)
    except BaseException:  # noqa: BLE001 - the send hook aborts the endless stream (wrapped by the ASGI stack)
        pass
    assert any(m["type"] == "http.response.body" and m.get("body") for m in sent), "the stream sent no data"

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 200
    body = next(m["body"] for m in sent if m["type"] == "http.response.body" and m.get("body")).decode()
    assert body.startswith("event: activity_summary\ndata: ")
    payload = json.loads(body.split("data: ", 1)[1].strip())
    assert payload["totals"] == [{"repo": "acme/api", "event_type": "push", "count": 4}]


def _remove_member(db, org):
    from src.repositories import tenant_repo

    tenant_repo.delete_membership(db, org.tenant_id, _MEMBER.id, commit=False)


@pytest.mark.asyncio
async def test_stream_ends_with_unauthorized_once_the_member_is_removed(db, acme_org_with_installation, rbac_ctx_factory):
    from src.core.db import User
    from src.routers.github import _stream_authorization_check

    ctx = rbac_ctx_factory(acme_org_with_installation)
    check = _stream_authorization_check(acme_org_with_installation.tenant_id, _MEMBER.id, db.get(User, _MEMBER.id).token_version, None)

    gen = _activity_summary_stream(
        "acme", ctx, days=7, poll_interval=0, session_scope=_reuse_session(db), still_authorized=check
    )
    (first,) = await _take(gen, 1)
    assert first.startswith("event: activity_summary")
    _remove_member(db, acme_org_with_installation)
    (last,) = await _take(gen, 1)
    assert last.startswith("event: unauthorized")
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()


def test_authorization_check_rejects_a_bumped_token_version_and_a_revoked_session(db, acme_org_with_installation, rbac_ctx_factory):
    from datetime import datetime, timedelta, timezone

    from src.core.db import RevokedToken, User
    from src.routers.github import _stream_authorization_check

    rbac_ctx_factory(acme_org_with_installation)
    version = db.get(User, _MEMBER.id).token_version
    assert _stream_authorization_check(acme_org_with_installation.tenant_id, _MEMBER.id, version, "j1")(db) is True
    assert _stream_authorization_check(acme_org_with_installation.tenant_id, _MEMBER.id, version + 1, "j1")(db) is False
    db.add(RevokedToken(jti="j1", user_id=_MEMBER.id, expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))
    db.flush()
    assert _stream_authorization_check(acme_org_with_installation.tenant_id, _MEMBER.id, version, "j1")(db) is False


def test_authorization_check_rejects_a_token_past_its_expiry_even_with_no_denylist_row(db, acme_org_with_installation, rbac_ctx_factory):
    import time

    from src.core.db import User
    from src.routers.github import _stream_authorization_check

    rbac_ctx_factory(acme_org_with_installation)
    tenant_id, version = acme_org_with_installation.tenant_id, db.get(User, _MEMBER.id).token_version
    assert _stream_authorization_check(tenant_id, _MEMBER.id, version, "j1", time.time() + 60)(db) is True
    assert _stream_authorization_check(tenant_id, _MEMBER.id, version, "j1", time.time() - 1)(db) is False
