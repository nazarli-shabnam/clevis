"""run()'s single-iteration behavior against real Postgres, incl. _JobHeartbeat wrapping.

The loop is broken after one iteration by making worker._wait raise a sentinel.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import worker
from _crypto import encrypt_job_token
from config import settings


class _StopLoop(Exception):
    pass


def _insert_queued_job(conn, created_ids) -> int:
    enc = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    # Key-scoped clear: single DELETE path, which the mock below stubs (no cache-list GET).
    payload = json.dumps({"owner": "acme", "repo": "demo", "token": enc, "key": "build-cache"})
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO jobs (job_type, payload, status, updated_at)
            VALUES ('github.clear_actions_cache', %s, 'queued', NOW())
            RETURNING id
            """,
            (payload,),
        )
        job_id = cur.fetchone()[0]
    conn.commit()
    created_ids.append(job_id)
    return job_id


def _fetch(conn, job_id):
    with conn.cursor() as cur:
        cur.execute("SELECT status, heartbeat_at FROM jobs WHERE id = %s", (job_id,))
        return cur.fetchone()


def test_run_wraps_a_claimed_job_in_a_job_heartbeat(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_id = _insert_queued_job(conn, created_ids)

    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 1)
    monkeypatch.setattr(worker, "_wait", MagicMock(side_effect=_StopLoop))

    mock_response = MagicMock()
    mock_response.status_code = 204
    mock_response.text = ""

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        try:
            worker.run()
        except _StopLoop:
            pass

    status, heartbeat_at = _fetch(conn, job_id)
    assert status == "done"
    # _JobHeartbeat ticks immediately, proving run() wrapped the claimed job.
    assert heartbeat_at is not None
    assert heartbeat_at > datetime.now(timezone.utc) - timedelta(seconds=10)


def test_run_logs_full_exception_on_generic_poll_error(monkeypatch, caplog):
    # The generic `except Exception` branch must log the full exception, not just its class name.
    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 1)
    monkeypatch.setattr(worker, "_reclaim_stale_jobs", MagicMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(worker, "_wait", MagicMock(side_effect=_StopLoop))

    with caplog.at_level("ERROR", logger="worker"):
        try:
            worker.run()
        except _StopLoop:
            pass

    assert any("boom" in r.exc_text for r in caplog.records if r.exc_info)


def test_run_does_not_claim_a_retried_job_before_its_backoff_elapses(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_id = _insert_queued_job(conn, created_ids)
    with conn.cursor() as cur:
        cur.execute("UPDATE jobs SET retry_count = 1, updated_at = NOW() WHERE id = %s", (job_id,))
    conn.commit()

    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 1)
    monkeypatch.setattr(worker, "_wait", MagicMock(side_effect=_StopLoop))
    with patch.object(worker, "process_job") as process:
        try:
            worker.run()
        except _StopLoop:
            pass

    assert _fetch(conn, job_id)[0] == "queued"
    assert not any(c.args[1] == job_id for c in process.call_args_list)


# --- throughput: no sleep between jobs ------------------------------------------------------------

def test_run_drains_a_backlog_without_sleeping_between_jobs(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_ids = [_insert_queued_job(conn, created_ids) for _ in range(3)]
    sleep = MagicMock(side_effect=_StopLoop)
    process = MagicMock()
    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 5)
    monkeypatch.setattr(worker, "_wait", sleep)
    monkeypatch.setattr(worker, "process_job", process)

    try:
        worker.run()
    except _StopLoop:
        pass

    # All three were claimed one poll after another; the only sleep is the empty poll after the last one.
    assert [c.args[1] for c in process.call_args_list] == job_ids
    # The job row's tenant (NULL here) is handed over for the payload cross-check (#1688).
    assert [c.kwargs for c in process.call_args_list] == [{"job_tenant_id": None}] * 3
    sleep.assert_called_once_with(5)


def test_run_sleeps_when_the_queue_is_empty(worker_db, monkeypatch):
    sleep = MagicMock(side_effect=_StopLoop)
    process = MagicMock()
    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 5)
    monkeypatch.setattr(worker, "_wait", sleep)
    monkeypatch.setattr(worker, "process_job", process)

    try:
        worker.run()
    except _StopLoop:
        pass

    process.assert_not_called()
    sleep.assert_called_once_with(5)


def test_run_still_backs_off_after_a_poll_error(worker_db, monkeypatch):
    """The no-sleep fast path is only for a job that was processed, never for a failing poll."""
    conn, created_ids = worker_db
    first, second = _insert_queued_job(conn, created_ids), _insert_queued_job(conn, created_ids)
    sleep = MagicMock(side_effect=_StopLoop)
    process = MagicMock(side_effect=RuntimeError("handler blew up"))
    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 5)
    monkeypatch.setattr(worker, "_wait", sleep)
    monkeypatch.setattr(worker, "process_job", process)

    try:
        worker.run()
    except _StopLoop:
        pass

    assert [c.args[1] for c in process.call_args_list] == [first]  # the loop slept instead of spinning on
    sleep.assert_called_once_with(5)
    assert _fetch(conn, second)[0] == "queued"


def test_run_backs_off_when_the_database_is_unreachable(monkeypatch, caplog):
    sleep = MagicMock(side_effect=_StopLoop)
    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 7)
    monkeypatch.setattr(worker, "_wait", sleep)
    monkeypatch.setattr(worker.psycopg, "connect", MagicMock(side_effect=worker.psycopg.OperationalError("down")))

    with caplog.at_level("ERROR", logger="worker"):
        try:
            worker.run()
        except _StopLoop:
            pass

    sleep.assert_called_once_with(7)
    assert "database connection failed" in caplog.text


def test_run_reads_the_poll_interval_only_when_it_is_about_to_sleep(worker_db, monkeypatch):
    conn, created_ids = worker_db
    for _ in range(3):
        _insert_queued_job(conn, created_ids)
    read = MagicMock(return_value=5)
    monkeypatch.setattr(worker, "_read_poll_seconds", read)
    monkeypatch.setattr(worker, "_wait", MagicMock(side_effect=_StopLoop))
    monkeypatch.setattr(worker, "process_job", MagicMock())

    try:
        worker.run()
    except _StopLoop:
        pass

    # Once at start-up for the log line, once for the single sleep: not once per job.
    assert read.call_count == 2


# --- graceful shutdown (#800) ---------------------------------------------------------------------

def _row(conn, job_id):
    with conn.cursor() as cur:
        cur.execute("SELECT status, retry_count, updated_at <= NOW() - interval '480 seconds' FROM jobs WHERE id = %s", (job_id,))
        return cur.fetchone()


def test_run_returns_without_claiming_when_shutdown_is_already_requested(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_id = _insert_queued_job(conn, created_ids)
    process = MagicMock()
    monkeypatch.setattr(worker, "process_job", process)
    worker._shutdown.set()
    try:
        worker.run()
    finally:
        worker._shutdown.clear()

    process.assert_not_called()
    assert _row(conn, job_id)[0] == "queued"


def test_a_job_in_flight_finishes_and_then_the_loop_exits_without_sleeping(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_id = _insert_queued_job(conn, created_ids)
    second = _insert_queued_job(conn, created_ids)
    wait = MagicMock(side_effect=_StopLoop)  # would fail the test if the loop idled instead of exiting
    monkeypatch.setattr(worker, "_wait", wait)
    monkeypatch.setattr(worker, "_read_poll_seconds", lambda: 5)

    def finish_then_signal(c, jid, *args, **_kwargs):
        worker._mark_done(c, jid, {"ok": True}, args[-1] if args else 0)
        worker._request_shutdown(15, None)  # SIGTERM arrives while the job is running

    monkeypatch.setattr(worker, "process_job", finish_then_signal)
    try:
        worker.run()
    finally:
        worker._shutdown.clear()

    wait.assert_not_called()
    assert _row(conn, job_id)[0] == "done"
    assert _row(conn, second)[0] == "queued"  # not claimed after the signal


def test_a_job_claimed_as_shutdown_begins_goes_back_without_using_a_retry(worker_db, monkeypatch):
    conn, created_ids = worker_db
    job_id = _insert_queued_job(conn, created_ids)
    process = MagicMock()
    monkeypatch.setattr(worker, "process_job", process)
    monkeypatch.setattr(worker, "_wait", MagicMock())  # returns at once, as the real wait does once shutdown is set
    # Shutdown lands in the window between the loop check and the claim.
    real_reclaim = worker._reclaim_stale_jobs
    monkeypatch.setattr(worker, "_reclaim_stale_jobs", lambda c: (real_reclaim(c), worker._shutdown.set()))
    try:
        worker.run()
    finally:
        worker._shutdown.clear()

    process.assert_not_called()
    status, retry_count, backoff_cleared = _row(conn, job_id)
    assert (status, retry_count) == ("queued", 0)
    assert backoff_cleared  # claimable by the next worker at once


def test_wait_wakes_immediately_when_shutdown_is_requested():
    import time as _t

    worker._shutdown.set()
    try:
        start = _t.monotonic()
        worker._wait(30)
        assert _t.monotonic() - start < 1
    finally:
        worker._shutdown.clear()


def test_request_shutdown_sets_the_flag():
    try:
        worker._request_shutdown(15, None)
        assert worker._shutdown.is_set()
    finally:
        worker._shutdown.clear()
