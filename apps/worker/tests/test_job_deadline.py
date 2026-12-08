"""A stuck job must not look alive forever (#1682): the job connection has statement/lock timeouts, and
_JobHeartbeat stops reporting a job alive (and cancels its statement) past _JOB_DEADLINE_SECONDS."""

import logging
import threading
import time
from unittest.mock import MagicMock

import psycopg
import pytest

import org_membership_store
import worker
from config import plain_db_url, settings
from worker import _JobHeartbeat, _set_job_session_timeouts, process_job

_DB_URL = plain_db_url(settings.database_url.get_secret_value())
_TENANT = 987654


def _insert_processing_job(conn, created_ids) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO jobs (job_type, payload, status, updated_at)
            VALUES ('test.stuck', '{}', 'processing', NOW())
            RETURNING id
            """
        )
        job_id = cur.fetchone()[0]
    conn.commit()
    created_ids.append(job_id)
    return job_id


def _job(conn, job_id):
    conn.commit()  # fresh snapshot
    with conn.cursor() as cur:
        cur.execute("SELECT status, retry_count, heartbeat_at FROM jobs WHERE id = %s", (job_id,))
        return cur.fetchone()


def _show(conn, name):
    with conn.cursor() as cur:
        cur.execute(f"SHOW {name}")
        return cur.fetchone()[0]


def test_job_session_timeouts_are_set_and_survive_a_rollback():
    with psycopg.connect(_DB_URL) as conn:
        _set_job_session_timeouts(conn)
        conn.rollback()
        assert _show(conn, "statement_timeout") == "5min"
        assert _show(conn, "lock_timeout") == "2min"


def test_a_job_waiting_on_the_tenant_lock_is_requeued_by_lock_timeout(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_id = _insert_processing_job(conn, created_ids)
    monkeypatch.setattr(worker, "_JOB_LOCK_TIMEOUT", "200ms")
    monkeypatch.setitem(
        worker.JOB_HANDLERS, "test.stuck", lambda c, *_: org_membership_store.acquire_tenant_lock(c, _TENANT)
    )

    with psycopg.connect(_DB_URL) as holder, psycopg.connect(_DB_URL) as job_conn:
        org_membership_store.acquire_tenant_lock(holder, _TENANT)
        try:
            _set_job_session_timeouts(job_conn)
            started = time.monotonic()
            process_job(job_conn, job_id, "test.stuck", "{}", 0)
        finally:
            org_membership_store.release_tenant_lock(holder, _TENANT)

    assert time.monotonic() - started < 5  # used to block until the holder let go
    status, retry_count, _ = _job(conn, job_id)
    assert (status, retry_count) == ("queued", 1)


def test_the_deadline_cancels_a_stuck_statement_and_stops_reporting_the_job_alive(
    worker_db, monkeypatch, tmp_path, caplog
):
    conn, created_ids = worker_db
    job_id = _insert_processing_job(conn, created_ids)
    heartbeat_file = tmp_path / "worker_heartbeat"
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", heartbeat_file)
    monkeypatch.setattr(worker, "_JOB_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(worker, "_JOB_DEADLINE_SECONDS", 0.3)
    monkeypatch.setitem(worker.JOB_HANDLERS, "test.stuck", lambda c, *_: c.execute("SELECT pg_sleep(30)"))

    with psycopg.connect(_DB_URL) as job_conn, caplog.at_level(logging.ERROR, logger="worker"):
        started = time.monotonic()
        with _JobHeartbeat(job_id, job_conn) as heartbeat:
            process_job(job_conn, job_id, "test.stuck", "{}", 0)
            beat_at_expiry = _job(conn, job_id)[2]
            file_at_expiry = heartbeat_file.stat().st_mtime
            # A post-expiry tick run here, rather than a sleep hoping the watchdog thread got to one.
            heartbeat._tick()
            assert _job(conn, job_id)[2] == beat_at_expiry  # no longer touched
            assert heartbeat_file.stat().st_mtime == file_at_expiry

    assert time.monotonic() - started < 10
    status, retry_count, _ = _job(conn, job_id)
    assert (status, retry_count) == ("queued", 1)
    assert "still running after" in caplog.text


def test_an_expired_heartbeat_without_a_connection_only_stops_ticking(monkeypatch):
    touched = []
    monkeypatch.setattr(worker, "_touch_job_heartbeat", lambda job_id: touched.append(job_id) or True)
    monkeypatch.setattr(worker, "_JOB_DEADLINE_SECONDS", 10)
    hb = _JobHeartbeat(1)
    hb._tick()
    hb._started -= 11

    hb._tick()
    hb._tick()

    assert touched == [1]


def test_a_failed_cancel_is_logged_and_not_raised(monkeypatch, caplog):
    conn = MagicMock()
    conn.cancel_safe.side_effect = psycopg.OperationalError("gone")
    monkeypatch.setattr(worker, "_JOB_DEADLINE_SECONDS", 10)
    hb = _JobHeartbeat(2, conn)
    hb._started -= 11

    with caplog.at_level(logging.WARNING, logger="worker"):
        hb._tick()

    conn.cancel_safe.assert_called_once()
    assert "could not cancel" in caplog.text


@pytest.mark.parametrize("error", [psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable])
def test_a_database_timeout_is_retried_not_failed(error, monkeypatch):
    conn = MagicMock()
    requeue = MagicMock()
    monkeypatch.setattr(worker, "_requeue_for_retry", requeue)
    monkeypatch.setitem(worker.JOB_HANDLERS, "test.stuck", MagicMock(side_effect=error("canceling statement")))

    process_job(conn, 5, "test.stuck", "{}", 2)

    conn.rollback.assert_called_once()
    assert requeue.call_args.args[:3] == (conn, 5, 2)


def test_a_job_still_running_long_after_its_deadline_exits_the_worker(monkeypatch, caplog):
    exits = []
    monkeypatch.setattr(worker, "_hard_exit", exits.append)
    monkeypatch.setattr(worker, "_JOB_DEADLINE_SECONDS", 10)
    monkeypatch.setattr(worker, "_JOB_KILL_GRACE_SECONDS", 5)
    monkeypatch.setattr(worker, "_touch_job_heartbeat", lambda job_id: True)
    hb = _JobHeartbeat(3)

    hb._started -= 11
    hb._tick()  # past the deadline: expired, not yet killed
    assert exits == []
    hb._started -= 2
    hb._tick()  # inside the grace period
    assert exits == []
    hb._started -= 4
    with caplog.at_level(logging.CRITICAL, logger="worker"):
        hb._tick()  # past deadline + grace

    assert exits == [1]


def test_a_row_lock_held_by_another_transaction_cannot_park_the_heartbeat(worker_db, monkeypatch):
    """The heartbeat thread also runs the deadline watchdog, so its UPDATE must give up instead of waiting."""
    conn, created_ids = worker_db
    job_id = _insert_processing_job(conn, created_ids)
    monkeypatch.setattr(worker, "_HEARTBEAT_DB_TIMEOUT_MS", 300)
    with psycopg.connect(_DB_URL) as holder:
        with holder.cursor() as cur:
            cur.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (job_id,))
        started = time.monotonic()
        assert worker._touch_job_heartbeat(job_id) is False
        elapsed = time.monotonic() - started
        holder.rollback()
    assert elapsed < 5  # the lock was never released: it returned because of lock_timeout
    assert worker._touch_job_heartbeat(job_id) is True  # and it works again once the lock is gone


def test_the_cancel_is_repeated_every_tick_after_the_deadline_so_one_that_lands_between_statements_is_not_lost(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(worker, "_JOB_DEADLINE_SECONDS", 10)
    monkeypatch.setattr(worker, "_JOB_KILL_GRACE_SECONDS", 1000)
    monkeypatch.setattr(worker, "_touch_job_heartbeat", lambda job_id: True)
    hb = _JobHeartbeat(4, conn)
    hb._started -= 11

    hb._tick()  # the deadline passes: first cancel
    hb._tick()  # the statement had not started yet, so it is cancelled again
    hb._tick()
    assert conn.cancel_safe.call_count == 3

    hb.handler_done()  # recovery (rollback, requeue) is running now: no further cancel may hit it
    hb._tick()
    assert conn.cancel_safe.call_count == 3


def test_a_heartbeat_write_that_never_returns_cannot_stall_the_watchdog(monkeypatch, caplog):
    release = threading.Event()
    monkeypatch.setattr(worker, "_HEARTBEAT_DB_TIMEOUT_MS", 50)  # the helper is abandoned after 4 x this
    monkeypatch.setattr(worker, "_touch_job_heartbeat", lambda job_id: release.wait(10) or True)
    hb = _JobHeartbeat(5)
    try:
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="worker"):
            hb._tick()  # a connection that accepts and then never answers
        assert time.monotonic() - started < 3
        assert hb._consecutive_failures == 1
        assert "did not finish in time" in caplog.text
    finally:
        release.set()


def test_the_heartbeat_connection_sets_client_side_limits_too(monkeypatch):
    seen = {}

    class _Conn:
        def __enter__(self):
            raise psycopg.OperationalError("stop here")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(worker.psycopg, "connect", lambda url, **kw: seen.update(kw) or _Conn())
    assert worker._touch_job_heartbeat(1) is False
    assert seen["tcp_user_timeout"] > 0 and seen["keepalives"] == 1 and seen["connect_timeout"] >= 1


def test_only_one_heartbeat_helper_is_outstanding_and_it_cannot_refresh_the_container_file(monkeypatch, tmp_path):
    release = threading.Event()
    started = []
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", tmp_path / "hb")
    monkeypatch.setattr(worker, "_HEARTBEAT_DB_TIMEOUT_MS", 50)

    def stuck(job_id):
        started.append(job_id)
        release.wait(10)
        return True

    monkeypatch.setattr(worker, "_touch_job_heartbeat", stuck)
    hb = _JobHeartbeat(6)
    try:
        hb._tick()
        hb._tick()
        hb._tick()
        assert started == [6]  # not one helper per tick
        assert not (tmp_path / "hb").exists()
    finally:
        release.set()
