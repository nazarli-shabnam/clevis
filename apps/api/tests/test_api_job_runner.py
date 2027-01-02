"""`?async=1` on the long-running endpoints: 202 + a tracked job instead of a request-long GitHub loop.

The runner's pool is swapped for an inline executor and its session for the test session, so the job's
whole life (insert as `running`, work, `done`/`failed`) is observable through `GET /jobs/{id}`.
"""

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from fastapi.testclient import TestClient

from src.core.auth import UserOut, require_auth
from src.core.db import Job, User, get_db, set_session_user
from src.repositories import org_membership_repo, org_repo
from src.routers import analytics, jobs, org_activity, remediation_bulk
from src.services import api_job_runner, scan_limiter

CHECK = "repository_secret_scanning_enabled"


class _Inline:
    def submit(self, fn, *args):
        fn(*args)


class _Held:
    """An executor whose jobs wait until the test runs them, like a pool with every thread busy."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args):
        self.calls.append((fn, args))

    def run_all(self):
        calls, self.calls = self.calls, []
        for fn, args in calls:
            fn(*args)


@pytest.fixture()
def inline_jobs(db, monkeypatch):
    @contextmanager
    def shared_session():
        # The real job gets its own session, so the RLS context the runner sets and resets must not
        # disturb the request session this test keeps using: restore it afterwards.
        keys = ("app.tenant_id", "app.user_id")
        saved = {k: db.execute(text(f"SELECT current_setting('{k}', true)")).scalar() for k in keys}
        yield db
        for k, v in saved.items():
            if v:
                db.execute(text(f"SET {k} = {int(v)}"))

    # Fresh pools per test, so reservations a test leaves behind cannot leak into the next one.
    for name in ("_scan_pool", "_bulk_pool"):
        pool = api_job_runner._Pool(name, 1)
        pool.executor = _Inline()
        monkeypatch.setattr(api_job_runner, name, pool)
    monkeypatch.setattr(api_job_runner, "_open_session", shared_session)


@pytest.fixture()
def acme(db):
    admin = User(email="admin@e.com", name=None, password_hash=None, is_workspace_admin=False)
    other = User(email="other@e.com", name=None, password_hash=None, is_workspace_admin=False)
    db.add_all([admin, other])
    db.commit()
    org = org_repo.get_or_create(db, github_login="acme")
    org_membership_repo.get_or_create(db, org_id=org.id, user_id=admin.id, role="admin")
    return {"org": org, "admin": admin, "other": other}


def _client(db, user: User) -> TestClient:
    app = FastAPI()
    app.include_router(remediation_bulk.router)
    app.include_router(analytics.router)
    app.include_router(org_activity.router)
    app.include_router(jobs.router, prefix="/jobs")

    def signed_in_user():
        # Membership reads need the same RLS context require_auth sets on each request.
        set_session_user(db, user.id)
        return UserOut(id=user.id, email=user.email, name=None, is_workspace_admin=False)

    app.dependency_overrides[require_auth] = signed_in_user
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


class _GitHub:
    def __init__(self, error: Exception | None = None):
        self.error = error

    def request(self, method, path, params=None, json=None):
        if self.error:
            raise self.error
        if method == "GET":
            return {"default_branch": "main", "security_and_analysis": {"secret_scanning": {"status": "disabled"}}}
        return {}


def _forbidden():
    return httpx.HTTPStatusError(
        "403", request=httpx.Request("GET", "https://api.github.com"), response=httpx.Response(403)
    )


BODY = {"token": "ghp_x", "check_id": CHECK, "repos": ["a", "b"], "dry_run": False}
URL = "/orgs/acme/security/remediate/bulk?async=1"


def test_async_bulk_remediate_returns_202_and_the_job_holds_the_normal_result(db, acme, inline_jobs):
    client = _client(db, acme["admin"])
    with patch("src.routers.remediation_bulk.GitHubClient", return_value=_GitHub()):
        resp = client.post(URL, json=BODY)

    assert resp.status_code == 202
    job = client.get(f"/jobs/{resp.json()['job_id']}").json()
    assert job["status"] == "done"
    result = json.loads(job["result"])
    assert result["check_id"] == CHECK
    assert [i["status"] for i in result["items"]] == ["applied", "applied"]


def test_async_job_is_never_queued_for_the_worker(db, acme, inline_jobs):
    """The worker claims every `queued` row and fails types it has no handler for."""
    seen = {}
    real = api_job_runner._run

    def spy(job_id, *a):
        seen["status"] = db.get(Job, job_id).status
        real(job_id, *a)

    with patch.object(api_job_runner, "_run", spy), patch(
        "src.routers.remediation_bulk.GitHubClient", return_value=_GitHub()
    ):
        _client(db, acme["admin"]).post(URL, json=BODY)

    assert seen["status"] == "running"


def test_async_whole_batch_403_keeps_the_permission_hint_in_the_job_result(db, acme, inline_jobs):
    client = _client(db, acme["admin"])
    with patch("src.routers.remediation_bulk.GitHubClient", return_value=_GitHub(_forbidden())):
        job_id = client.post(URL, json=BODY).json()["job_id"]

    result = json.loads(client.get(f"/jobs/{job_id}").json()["result"])
    assert result["hint"] and "403" in result["hint"]


def test_async_job_that_raises_is_marked_failed_without_leaking_the_error(db, acme, inline_jobs):
    client = _client(db, acme["admin"])
    with patch("src.routers.remediation_bulk.GitHubClient", side_effect=RuntimeError("boom ghp_secret")):
        job_id = client.post(URL, json=BODY).json()["job_id"]

    job = client.get(f"/jobs/{job_id}").json()
    assert job["status"] == "failed" and job["result"] == "Internal error"


def test_job_is_only_readable_by_the_user_who_started_it(db, acme, inline_jobs):
    with patch("src.routers.remediation_bulk.GitHubClient", return_value=_GitHub()):
        job_id = _client(db, acme["admin"]).post(URL, json=BODY).json()["job_id"]

    assert _client(db, acme["other"]).get(f"/jobs/{job_id}").status_code == 404


def _job_with_payload(db, payload: dict) -> int:
    row = Job(job_type=api_job_runner.JOB_TYPE_BRANCH_PROTECTION, payload=json.dumps(payload), status="done")
    db.add(row)
    db.commit()
    return row.id


def test_job_is_not_readable_by_a_new_account_that_reuses_the_starters_email(db, acme):
    # The starter's id is recorded: another account holding the same email string must not read it.
    job_id = _job_with_payload(db, {"actor": acme["other"].email, "actor_user_id": acme["admin"].id})

    assert _client(db, acme["other"]).get(f"/jobs/{job_id}").status_code == 404
    assert _client(db, acme["admin"]).get(f"/jobs/{job_id}").status_code == 200


def test_job_written_before_the_user_id_was_recorded_still_matches_on_email(db, acme):
    job_id = _job_with_payload(db, {"actor": acme["admin"].email})

    assert _client(db, acme["admin"]).get(f"/jobs/{job_id}").status_code == 200
    assert _client(db, acme["other"]).get(f"/jobs/{job_id}").status_code == 404


def test_job_stays_readable_after_the_starter_changes_their_email(db, acme):
    job_id = _job_with_payload(db, {"actor": "old@e.com", "actor_user_id": acme["admin"].id})

    assert _client(db, acme["admin"]).get(f"/jobs/{job_id}").status_code == 200


def test_sync_call_without_the_flag_is_unchanged(db, acme):
    client = _client(db, acme["admin"])
    with patch("src.routers.remediation_bulk.GitHubClient", return_value=_GitHub()):
        resp = client.post("/orgs/acme/security/remediate/bulk", json=BODY)

    assert resp.status_code == 200 and resp.json()["items"][0]["status"] == "applied"


def test_async_org_scan_persists_the_score_in_the_job(db, acme, inline_jobs):
    overview = {
        "owner": "acme", "score": 100, "total_checks": 1, "failed_checks": 0, "repo_count": 1,
        "checks": [{"id": "c", "title": "C", "status": "pass", "value": {}, "severity": "low", "scored": True}],
    }
    client = _client(db, acme["admin"])
    with patch("src.routers.analytics.get_overview", return_value=overview), patch(
        "src.routers.analytics.resolve_org_token", return_value="tok"
    ):
        resp = client.post("/orgs/acme/analytics/overview?async=1", json={"owner": "acme"})
        assert resp.status_code == 202
        job = client.get(f"/jobs/{resp.json()['job_id']}").json()

    assert job["status"] == "done" and json.loads(job["result"])["score"] == 100
    assert client.get("/orgs/acme/analytics/history").json()[0]["score"] == 100


def test_reap_orphans_fails_only_old_running_api_jobs(db):
    def make(job_type, status, age):
        j = Job(job_type=job_type, payload="{}", status=status)
        db.add(j)
        db.commit()
        db.query(Job).filter(Job.id == j.id).update({"updated_at": datetime.now(timezone.utc) - age})
        db.commit()
        return j.id

    old = make(api_job_runner.JOB_TYPE_REMEDIATE, "running", timedelta(hours=3))
    fresh = make(api_job_runner.JOB_TYPE_REMEDIATE, "running", timedelta(minutes=5))
    foreign = make("github.clear_actions_cache", "running", timedelta(hours=3))

    assert api_job_runner.reap_orphans(db) == 1
    db.expire_all()
    assert db.get(Job, old).status == "failed"
    assert db.get(Job, fresh).status == "running"
    assert db.get(Job, foreign).status == "running"


def _running_job(db, age=timedelta(0), heartbeat_age=None):
    j = Job(job_type=api_job_runner.JOB_TYPE_REMEDIATE, payload="{}", status="running")
    db.add(j)
    db.commit()
    values = {"updated_at": datetime.now(timezone.utc) - age}
    if heartbeat_age is not None:
        values["heartbeat_at"] = datetime.now(timezone.utc) - heartbeat_age
    db.query(Job).filter(Job.id == j.id).update(values)
    db.commit()
    return j.id


def test_a_long_running_job_with_a_recent_heartbeat_is_not_reaped(db):
    alive = _running_job(db, age=timedelta(hours=3), heartbeat_age=timedelta(minutes=1))
    dead = _running_job(db, age=timedelta(hours=5), heartbeat_age=timedelta(hours=3))

    assert api_job_runner.reap_orphans(db) == 1
    db.expire_all()
    assert db.get(Job, alive).status == "running"
    assert db.get(Job, dead).status == "failed"


def test_a_shorter_cutoff_spares_a_legacy_job_still_waiting_for_a_thread(db):
    # Older replicas do not beat until the job gets a thread.
    waiting = _running_job(db, age=timedelta(minutes=30))
    assert api_job_runner.reap_orphans(db, timedelta(minutes=5)) == 0
    assert db.get(Job, waiting).status == "running"


def test_a_shorter_cutoff_reaps_a_job_whose_heartbeat_stopped_minutes_ago(db):
    # What the startup reap relies on: a restarted API's job went quiet, a live one on another replica beats each minute.
    dead = _running_job(db, age=timedelta(minutes=30), heartbeat_age=timedelta(minutes=10))
    alive = _running_job(db, age=timedelta(minutes=30), heartbeat_age=timedelta(seconds=30))

    assert api_job_runner.reap_orphans(db) == 0  # the 2 h backstop leaves both
    assert api_job_runner.reap_orphans(db, api_job_runner.STARTUP_ORPHAN_AFTER) == 1
    db.expire_all()
    assert db.get(Job, dead).status == "failed"
    assert db.get(Job, alive).status == "running"


@pytest.mark.asyncio
async def test_quick_restart_rechecks_recent_heartbeats_once(db, inline_jobs):
    stale = _running_job(db, heartbeat_age=timedelta(minutes=10))
    interrupted = _running_job(db, heartbeat_age=timedelta(seconds=30))
    live = _running_job(db, heartbeat_age=timedelta(seconds=30))
    waiting = _running_job(db, age=timedelta(minutes=30))
    start = datetime.now(timezone.utc)

    async def advance(seconds):
        db.expire_all()
        assert db.get(Job, stale).status == "failed"
        assert db.get(Job, interrupted).status == "running"
        clock.now.return_value = start + timedelta(seconds=seconds)
        db.get(Job, live).heartbeat_at = clock.now.return_value
        db.commit()

    # Keep both passes on the fixture session's thread and advance only the runner's clock.
    with (
        patch.object(api_job_runner, "datetime") as clock,
        patch("asyncio.to_thread", side_effect=lambda fn: fn()),
        patch("asyncio.sleep", side_effect=advance) as sleep,
    ):
        clock.now.return_value = start
        await api_job_runner.run_startup_reaps()

    sleep.assert_awaited_once_with(360)
    db.expire_all()
    assert db.get(Job, interrupted).status == "failed"
    assert db.get(Job, live).status == "running"
    assert db.get(Job, waiting).status == "running"


@pytest.mark.asyncio
async def test_shutdown_cancels_the_pending_startup_recheck():
    with (
        patch.object(api_job_runner, "reap_orphans_at_startup") as reap,
        patch("asyncio.sleep", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await api_job_runner.run_startup_reaps()
    reap.assert_called_once_with()


def test_a_beat_records_the_heartbeat_of_a_running_job_only(db):
    job_id = _running_job(db)
    api_job_runner._beat(db, job_id)
    db.expire_all()
    assert db.get(Job, job_id).heartbeat_at is not None

    db.query(Job).filter(Job.id == job_id).update({"status": "failed", "heartbeat_at": None})
    db.commit()
    api_job_runner._beat(db, job_id)
    db.expire_all()
    assert db.get(Job, job_id).heartbeat_at is None


def test_a_job_reaped_while_it_waited_in_the_pool_never_runs(db, inline_jobs):
    job_id = _running_job(db)
    db.query(Job).filter(Job.id == job_id).update({"status": "failed", "result": "Interrupted by an API restart"})
    db.commit()
    ran = []

    api_job_runner._run(job_id, None, 1, lambda session: ran.append(1), lambda: None)

    assert ran == []
    db.expire_all()
    assert db.get(Job, job_id).status == "failed"


def test_a_job_reaped_mid_run_keeps_its_failed_status(db, inline_jobs):
    # The user was already told to run it again; a late "done" would make the rerun apply the work twice.
    job_id = _running_job(db)

    def work(session):
        session.query(Job).filter(Job.id == job_id).update({"status": "failed", "result": "Interrupted"})
        session.commit()
        return {"ok": True}

    api_job_runner._run(job_id, None, 1, work, lambda: None)

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "failed" and job.result == "Interrupted"


def test_the_heartbeat_loop_beats_until_stopped_and_survives_a_failed_beat(monkeypatch):
    import threading

    beats = []

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def beat(_db, job_id):
        beats.append(job_id)
        if len(beats) == 1:
            raise RuntimeError("db blip")
        if len(beats) >= 3:
            stop.set()

    stop = threading.Event()
    monkeypatch.setattr(api_job_runner, "HEARTBEAT_INTERVAL", timedelta(seconds=0.01))
    monkeypatch.setattr(api_job_runner, "SessionLocal", _Session)
    monkeypatch.setattr(api_job_runner, "_beat", beat)

    api_job_runner._heartbeat_loop(7, stop)

    assert beats == [7, 7, 7]


EMPTY_OVERVIEW = {"owner": "acme", "score": 100, "total_checks": 0, "failed_checks": 0, "repo_count": 0, "checks": []}


@pytest.fixture()
def held_jobs(inline_jobs, monkeypatch):
    pools = {"scan": _Held(), "bulk": _Held()}
    api_job_runner._scan_pool.executor = pools["scan"]
    api_job_runner._bulk_pool.executor = pools["bulk"]
    return pools


def _submit(db, job_type=api_job_runner.JOB_TYPE_REMEDIATE, *, tenant_id=None, user_id=1, on_finish=None):
    return api_job_runner.submit(
        db, job_type, tenant_id=tenant_id, user_id=user_id, actor="a@e.com", work=lambda s: {}, on_finish=on_finish
    )


def _api_jobs(db):
    return db.query(Job).filter(Job.job_type.in_(api_job_runner.API_JOB_TYPES)).count()


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type", [api_job_runner.JOB_TYPE_ANALYTICS, api_job_runner.JOB_TYPE_REMEDIATE])
async def test_restart_fails_a_job_lost_before_its_first_pool_thread(db, held_jobs, job_type):
    lost = _submit(db, job_type)
    start = datetime.now(timezone.utc)

    async def advance(seconds):
        db.expire_all()
        assert db.get(Job, lost).status == "running"
        clock.now.return_value = start + timedelta(seconds=seconds)

    # The old process never got a thread. Only the replacement's two startup passes run.
    with (
        patch.object(api_job_runner, "datetime") as clock,
        patch("asyncio.to_thread", side_effect=lambda fn: fn()),
        patch("asyncio.sleep", side_effect=advance),
    ):
        clock.now.return_value = start
        await api_job_runner.run_startup_reaps()

    db.expire_all()
    assert db.get(Job, lost).status == "failed"


def test_waiting_heartbeat_protects_both_local_pools_but_not_another_process(db, held_jobs):
    scan = _submit(db, api_job_runner.JOB_TYPE_ANALYTICS)
    bulk = _submit(db)
    failed = _submit(db)
    lost = _running_job(db, heartbeat_age=timedelta(minutes=10))
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.query(Job).filter(Job.id.in_([scan, bulk, failed])).update({"heartbeat_at": old})
    db.query(Job).filter(Job.id == failed).update({"status": "failed"})
    db.commit()

    api_job_runner._beat_waiting()
    assert api_job_runner.reap_orphans_at_startup() == 1
    db.expire_all()
    assert db.get(Job, lost).status == "failed"
    assert db.get(Job, failed).heartbeat_at == old
    for job_id in (scan, bulk):
        assert db.get(Job, job_id).status == "running"
        assert db.get(Job, job_id).heartbeat_at > old

    held_jobs["scan"].run_all()
    held_jobs["bulk"].run_all()
    assert db.get(Job, scan).status == db.get(Job, bulk).status == "done"
    with patch.object(api_job_runner, "_open_session") as session:
        api_job_runner._beat_waiting()
        session.assert_not_called()


def test_job_that_cannot_open_its_session_stops_beating_when_it_leaves_the_queue(db, held_jobs):
    job_id = _submit(db)
    pool = api_job_runner._bulk_pool
    with patch.object(api_job_runner, "_open_session", side_effect=RuntimeError("db down")):
        held_jobs["bulk"].run_all()
    assert job_id not in pool.waiting_ids()
    assert pool._total == 0


def test_executor_rejection_leaves_no_waiting_heartbeat_or_reservation(db, held_jobs):
    with patch.object(held_jobs["bulk"], "submit", side_effect=RuntimeError("pool closed")):
        with pytest.raises(RuntimeError, match="pool closed"):
            _submit(db)
    assert not api_job_runner._bulk_pool.waiting_ids()
    assert api_job_runner._bulk_pool._total == 0


@pytest.mark.asyncio
async def test_waiting_heartbeat_retries_a_failed_tick_and_stops_on_shutdown():
    with (
        patch("asyncio.sleep", side_effect=[None, None, asyncio.CancelledError()]) as sleep,
        patch("asyncio.to_thread", side_effect=[RuntimeError("db down"), None]) as beat,
        pytest.raises(asyncio.CancelledError),
    ):
        await api_job_runner.waiting_heartbeat_loop()
    assert beat.await_count == 2
    beat.assert_awaited_with(api_job_runner._beat_waiting)
    sleep.assert_awaited_with(api_job_runner.HEARTBEAT_INTERVAL.total_seconds())


def test_one_tenant_cannot_queue_more_than_its_share_and_gets_429_without_a_job_row(db, acme, held_jobs, monkeypatch):
    """#1681: one caller looping on ?async=1 used to fill the shared pool's queue for everyone."""
    monkeypatch.setattr(api_job_runner, "MAX_PENDING_PER_KEY", 2)
    tenant = acme["org"].tenant_id
    _submit(db, tenant_id=tenant)
    _submit(db, tenant_id=tenant)
    before = _api_jobs(db)
    released = []

    with pytest.raises(HTTPException) as exc:
        _submit(db, tenant_id=tenant, on_finish=lambda: released.append(1))

    assert exc.value.status_code == 429
    assert _api_jobs(db) == before
    assert released == [1]  # a refused job still frees the caller's scan slot
    _submit(db, tenant_id=None, user_id=acme["admin"].id)  # another account is unaffected

    held_jobs["bulk"].run_all()
    _submit(db, tenant_id=tenant)  # finished jobs free the share


def test_a_full_pool_answers_429_for_everyone(db, acme, held_jobs, monkeypatch):
    monkeypatch.setattr(api_job_runner, "MAX_PENDING_PER_POOL", 2)
    _submit(db, user_id=1)
    _submit(db, user_id=2)

    with pytest.raises(HTTPException) as exc:
        _submit(db, user_id=3)

    assert exc.value.status_code == 429


def test_scans_and_bulk_jobs_do_not_share_a_pool(db, acme, held_jobs, monkeypatch):
    monkeypatch.setattr(api_job_runner, "MAX_PENDING_PER_POOL", 1)
    _submit(db, api_job_runner.JOB_TYPE_REMEDIATE)
    with pytest.raises(HTTPException):
        _submit(db, api_job_runner.JOB_TYPE_BRANCH_PROTECTION, user_id=2)

    _submit(db, api_job_runner.JOB_TYPE_ANALYTICS)  # a full bulk pool does not block scans

    assert len(held_jobs["bulk"].calls) == 1 and len(held_jobs["scan"].calls) == 1


def test_a_job_that_cannot_be_recorded_gives_its_reservation_back(db, acme, held_jobs, monkeypatch):
    monkeypatch.setattr(api_job_runner, "MAX_PENDING_PER_KEY", 1)
    released = []

    with patch.object(api_job_runner.job_repo, "enqueue", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError):
            _submit(db, on_finish=lambda: released.append(1))

    assert released == [1]
    _submit(db)  # the share was not leaked


def test_async_scan_takes_its_slot_at_submit_and_frees_it_when_the_job_ends(db, acme, held_jobs):
    client = _client(db, acme["admin"])
    key = f"org:{acme['org'].tenant_id}"
    with patch("src.routers.analytics.get_overview", return_value=EMPTY_OVERVIEW), patch(
        "src.routers.analytics.resolve_org_token", return_value="tok"
    ):
        resp = client.post("/orgs/acme/analytics/overview?async=1", json={"owner": "acme"})
        assert resp.status_code == 202
        assert scan_limiter._active[key] == 1  # held while the job waits for a thread

        held_jobs["scan"].run_all()

    assert key not in scan_limiter._active


def test_async_scan_at_the_slot_cap_gets_429_immediately_without_a_job(db, acme, held_jobs):
    """#1681: the slot used to be checked only when the job started, after the 202."""
    client = _client(db, acme["admin"])
    before = _api_jobs(db)
    with patch.object(scan_limiter, "MAX_CONCURRENT_PER_KEY", 0), patch(
        "src.routers.analytics.get_overview"
    ) as overview, patch("src.routers.analytics.resolve_org_token", return_value="tok"):
        resp = client.post("/orgs/acme/analytics/overview?async=1", json={"owner": "acme"})

    assert resp.status_code == 429
    assert _api_jobs(db) == before
    overview.assert_not_called()


@pytest.mark.parametrize("member", [True, False], ids=["member", "nonmember"])
def test_async_personal_scan_appears_in_org_jobs_only_for_members(db, acme, inline_jobs, member):
    user = acme["other"]
    if member:
        org_membership_repo.get_or_create(db, org_id=acme["org"].id, user_id=user.id, role="member")
    client = _client(db, user)
    with patch("src.routers.analytics.resolve_owner_token", return_value="tok"), patch(
        "src.routers.analytics.get_account_type", return_value="Organization"
    ), patch("src.routers.analytics.get_overview", return_value=EMPTY_OVERVIEW):
        resp = client.post("/me/analytics/overview?async=1", json={"owner": "acme"})

    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    assert client.get(f"/jobs/{job_id}").json()["status"] == "done"
    if member:
        mine = client.get("/orgs/acme/jobs/mine")
        assert mine.status_code == 200
        assert [job["id"] for job in mine.json()] == [job_id]
    else:
        assert db.get(Job, job_id).tenant_id is None

    admin = _client(db, acme["admin"])
    assert admin.get("/orgs/acme/jobs/mine").json() == []
    assert [job["id"] for job in admin.get("/orgs/acme/jobs").json()] == ([job_id] if member else [])


def test_async_personal_scan_takes_its_slot_at_submit(db, acme, held_jobs):
    client = _client(db, acme["other"])
    key = f"user:{acme['other'].id}"
    with patch("src.routers.analytics.resolve_owner_token", return_value="tok"), patch(
        "src.routers.analytics.get_account_type", return_value="Organization"
    ), patch.object(scan_limiter, "MAX_CONCURRENT_PER_KEY", 1):
        assert client.post("/me/analytics/overview?async=1", json={"owner": "someorg"}).status_code == 202
        assert scan_limiter._active[key] == 1
        assert client.post("/me/analytics/overview?async=1", json={"owner": "someorg"}).status_code == 429
        with patch("src.routers.analytics.get_overview", return_value={**EMPTY_OVERVIEW, "owner": "someorg"}):
            held_jobs["scan"].run_all()

    assert key not in scan_limiter._active


def test_a_job_that_raises_an_http_error_fails_with_its_redacted_detail_and_still_releases_its_slot(db, inline_jobs):
    from fastapi import HTTPException

    job_id = _running_job(db)
    released = []

    def work(session):
        raise HTTPException(status_code=403, detail="not allowed; token ghp_abcdefghijklmnopqrstuvwxyz0123456789")

    api_job_runner._run(job_id, None, 1, work, lambda: released.append(1))

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "failed" and "not allowed" in job.result and "ghp_abcdef" not in job.result
    assert released == [1]


def test_a_bulk_job_reports_per_repo_progress_and_the_final_result_replaces_it(db, acme, inline_jobs):
    seen = []
    real = api_job_runner.report_progress

    def spy(done, total):
        real(done, total)
        job = db.query(Job).order_by(Job.id.desc()).first()
        seen.append((done, total, json.loads(job.result)["progress"] if job.result else None))

    with patch("src.services.api_job_runner.report_progress", side_effect=spy), patch(
        "src.routers.remediation_bulk.GitHubClient", return_value=_GitHub()
    ):
        resp = _client(db, acme["admin"]).post(URL, json=BODY)
    assert resp.status_code == 202
    # One update before each of the two repos, recorded on the (still running) job row.
    assert seen == [(0, 2, {"done": 0, "total": 2}), (1, 2, {"done": 1, "total": 2})]
    job = db.get(Job, resp.json()["job_id"])
    db.refresh(job)
    assert job.status == "done" and "progress" not in json.loads(job.result) and json.loads(job.result)["items"]


def test_report_progress_is_a_no_op_outside_a_job():
    api_job_runner.report_progress(1, 2)  # no job on this thread: nothing to write, nothing raised


def test_an_async_scan_reports_how_many_checks_are_done_and_the_result_replaces_it(db, acme, inline_jobs):
    overview = {
        "owner": "acme", "score": 100, "total_checks": 1, "failed_checks": 0, "repo_count": 1,
        "checks": [{"id": "c", "title": "C", "status": "pass", "value": {}, "severity": "low", "scored": True}],
    }
    seen = []

    def fake_overview(**kwargs):
        # What run_all_checks does: report as it goes, here through the job runner's own callback.
        kwargs["on_progress"](0, 2, "Repositories listed")
        job = db.query(Job).order_by(Job.id.desc()).first()
        seen.append(json.loads(job.result)["progress"])
        kwargs["on_progress"](1, 2, "Org MFA required")
        db.expire_all()
        seen.append(json.loads(db.query(Job).order_by(Job.id.desc()).first().result)["progress"])
        return overview

    client = _client(db, acme["admin"])
    with patch("src.routers.analytics.get_overview", side_effect=fake_overview), patch(
        "src.routers.analytics.resolve_org_token", return_value="tok"
    ):
        resp = client.post("/orgs/acme/analytics/overview?async=1", json={"owner": "acme"})
        job = client.get(f"/jobs/{resp.json()['job_id']}").json()

    assert seen == [
        {"done": 0, "total": 2, "unit": "checks", "label": "Repositories listed"},
        {"done": 1, "total": 2, "unit": "checks", "label": "Org MFA required"},
    ]
    assert job["status"] == "done" and "progress" not in json.loads(job["result"])


def test_a_synchronous_scan_passes_no_progress_callback(db, acme):
    overview = {"owner": "acme", "score": 100, "total_checks": 0, "failed_checks": 0, "repo_count": 0, "checks": []}
    with patch("src.routers.analytics.get_overview", return_value=overview) as get_overview:
        analytics._overview_blocking("acme", "tok")
    assert "on_progress" not in get_overview.call_args.kwargs
