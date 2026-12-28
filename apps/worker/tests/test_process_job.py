"""Worker job processing: unit-style tests with mocked GitHub HTTP and psycopg connection."""

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import psycopg

from _crypto import encrypt_job_token
from config import settings
import worker
from worker import TOKEN_EXPIRED_MESSAGE, MAX_RETRIES, RECLAIM_TIMEOUT_MINUTES, _mark_done, _mark_failed, _reclaim_stale_jobs, _requeue_for_retry, process_job


class _FakeCursor:
    def __init__(self):
        self.calls = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class _FakeConn:
    def __init__(self):
        self.committed = False
        self.rolled_back = False
        self._cursor = _FakeCursor()

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _payload(**kwargs):
    """A targeted (single-key) clear payload — exercises GitHub's DELETE-by-key path."""
    enc = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    return json.dumps(
        {"owner": "acme", "repo": "demo", "token": enc, "key": "build-cache", "ref": "refs/heads/main", **kwargs}
    )


def _global_payload(**kwargs):
    """A global clear payload (no key) — exercises the list-then-delete-by-id path."""
    enc = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    return json.dumps({"owner": "acme", "repo": "demo", "token": enc, **kwargs})


def _mock_client(**methods):
    """Build a patched httpx.Client context manager whose get/delete are the given mocks."""
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    for name, value in methods.items():
        setattr(client, name, value)
    return client


def _resp(status_code, json_body=None):
    r = MagicMock()
    r.status_code = status_code
    r.text = ""
    if json_body is not None:
        r.json = MagicMock(return_value=json_body)
    return r


def test_process_job_marks_done_on_success():
    conn = _FakeConn()

    mock_response = MagicMock()
    mock_response.status_code = 204
    mock_response.text = ""

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 1, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert "status='done'" in sql
    assert params[1] == 1
    result = json.loads(params[0])
    assert result["ok"] is True
    assert result["status"] == 204
    assert conn.committed is True


def test_process_job_marks_failed_on_4xx_http_error():
    """4xx is a permanent failure (bad token, missing repo, etc.) — never worth retrying."""
    conn = _FakeConn()

    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.text = "not found"

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 2, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert params[1] == 2
    assert "GitHub API error" in params[0]
    assert conn.committed is True


def test_process_job_marks_failed_with_status_code_only_when_error_body_is_not_json():
    """_github_error_message falls back to a bare status code on a non-JSON body."""
    conn = _FakeConn()

    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.text = "not found"
    mock_response.json.side_effect = ValueError("not json")

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 9, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert params[0] == "GitHub API error: 404"
    assert conn.committed is True


def test_process_job_marks_failed_when_token_decryption_fails():
    """A payload with a token that fails to decrypt is a permanent failure, not a retry."""
    conn = _FakeConn()

    payload = json.dumps({"owner": "acme", "repo": "demo", "token": "not-a-valid-encrypted-token"})

    process_job(conn, 3, "github.clear_actions_cache", payload)

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert "retry_count=%s" in sql
    assert params[1] == 3
    assert params[2] == 0
    assert params[0] == worker.TOKEN_DECRYPT_FAILED_MESSAGE  # a non-empty reason the UI can show (#1390)
    assert conn.committed is True


def test_process_job_requeues_on_5xx_http_error():
    """5xx is presumed transient (GitHub-side issue) — worth a bounded retry, unlike 4xx."""
    conn = _FakeConn()

    mock_response = MagicMock()
    mock_response.status_code = 503
    mock_response.text = "upstream error"

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 6, "github.clear_actions_cache", _payload(), retry_count=0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    new_retry_count, result_text, job_id, expected_retry_count = params
    assert new_retry_count == 1
    assert job_id == 6
    assert expected_retry_count == 0  # fences against a job reclaimed/re-claimed since this worker started
    assert "GitHub API error" in result_text
    assert conn.committed is True


def test_process_job_requeues_on_httpx_request_error():
    """An httpx.RequestError (network failure) is transient and requeued."""
    conn = _FakeConn()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(side_effect=httpx.ConnectError("connection refused"))
        mock_client_cls.return_value = mock_client

        process_job(conn, 7, "github.clear_actions_cache", _payload(), retry_count=2)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    new_retry_count, result_text, job_id, expected_retry_count = params
    assert new_retry_count == 3  # incremented from the passed-in retry_count=2
    assert job_id == 7
    assert expected_retry_count == 2
    assert "connection refused" in result_text
    assert conn.committed is True


def test_process_job_fails_once_retry_cap_exceeded():
    conn = _FakeConn()

    mock_response = MagicMock()
    mock_response.status_code = 503

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 8, "github.clear_actions_cache", _payload(), retry_count=MAX_RETRIES)

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    new_retry_count, result_text, job_id, expected_retry_count = params
    assert new_retry_count == MAX_RETRIES + 1
    assert job_id == 8
    assert expected_retry_count == MAX_RETRIES
    assert "exceeded max retry attempts" in result_text
    assert conn.committed is True


def test_process_job_marks_failed_on_unrecognized_exception_safety_net():
    """An unrecognized exception fails the job immediately instead of waiting for reclaim."""
    conn = _FakeConn()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(side_effect=ConnectionError("timeout"))
        mock_client_cls.return_value = mock_client

        process_job(conn, 3, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert "timeout" in params[0]
    assert conn.committed is True


def test_process_job_truncates_long_error():
    conn = _FakeConn()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(side_effect=ConnectionError("x" * 1000))
        mock_client_cls.return_value = mock_client

        process_job(conn, 4, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert len(params[0]) <= 500
    assert params[0].endswith("...(truncated)")


def test_process_job_redacts_token_shaped_text_in_error():
    conn = _FakeConn()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(
            side_effect=ConnectionError("failed with ghp_abcdefghijklmnopqrstuvwxyz0123456789")
        )
        mock_client_cls.return_value = mock_client

        process_job(conn, 5, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert "ghp_" not in params[0]
    assert "[redacted]" in params[0]


def test_process_job_rejects_invalid_payload_without_calling_github():
    conn = _FakeConn()
    bad_payload = json.dumps({"owner": "acme"})  # missing repo/token

    with patch("worker.httpx.Client") as mock_client_cls:
        process_job(conn, 9, "github.clear_actions_cache", bad_payload)
        mock_client_cls.assert_not_called()

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert params[1] == 9
    assert conn.committed is True


def test_process_job_rejects_empty_string_fields():
    conn = _FakeConn()
    bad_payload = json.dumps({"owner": "", "repo": "demo", "token": "x"})

    with patch("worker.httpx.Client") as mock_client_cls:
        process_job(conn, 10, "github.clear_actions_cache", bad_payload)
        mock_client_cls.assert_not_called()

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert conn.committed is True


import pytest


@pytest.mark.parametrize("owner,repo", [
    ("acme", "x?"), ("acme", "x#y"), ("acme", "a/b"), ("acme", "x%2F"), ("acme", ".."), ("acme", "."),
    ("ac me", "demo"), ("acme/other", "demo"), ("-acme", "demo"),
])
def test_process_job_rejects_owner_or_repo_that_would_change_the_url(owner, repo):
    conn = _FakeConn()
    bad_payload = json.dumps({"owner": owner, "repo": repo, "token": "x"})

    with patch("worker.httpx.Client") as mock_client_cls:
        process_job(conn, 11, "github.clear_actions_cache", bad_payload)
        mock_client_cls.assert_not_called()

    sql, _ = conn._cursor.calls[0]
    assert "status='failed'" in sql


def test_process_job_terminal_write_is_a_noop_if_reclaimed_out_from_under_it(worker_db):
    """A reclaim while this call is in flight must turn the terminal write into a no-op."""
    conn, created_ids = worker_db
    stale = datetime.now(timezone.utc) - timedelta(minutes=RECLAIM_TIMEOUT_MINUTES + 5)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO jobs (job_type, payload, status, retry_count, updated_at)
            VALUES ('github.clear_actions_cache', '{}', 'processing', 0, %s)
            RETURNING id
            """,
            (stale,),
        )
        job_id = cur.fetchone()[0]
    conn.commit()
    created_ids.append(job_id)

    # Simulate the reclaim sweep firing while this worker is still mid-process_job for
    # the same job (e.g. this worker stalled past the reclaim timeout).
    _reclaim_stale_jobs(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM jobs WHERE id = %s", (job_id,))
        reclaimed_status, reclaimed_retry_count = cur.fetchone()
    assert reclaimed_status == "queued"
    assert reclaimed_retry_count == 1

    mock_response = MagicMock()
    mock_response.status_code = 204
    mock_response.text = ""
    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        # This worker's in-memory retry_count is stale (captured before the reclaim).
        process_job(conn, job_id, "github.clear_actions_cache", _payload(), retry_count=0)

    with conn.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM jobs WHERE id = %s", (job_id,))
        final_status, final_retry_count = cur.fetchone()
    assert final_status == "queued"
    assert final_retry_count == 1


def test_process_job_terminal_write_is_a_noop_if_a_second_worker_reclaimed_and_reprocessed_it(worker_db):
    """Reclaim plus a second worker re-claiming: the retry_count fence, not the status
    check alone, keeps this worker's stale completion from clobbering the new row."""
    conn, created_ids = worker_db
    stale = datetime.now(timezone.utc) - timedelta(minutes=RECLAIM_TIMEOUT_MINUTES + 5)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO jobs (job_type, payload, status, retry_count, updated_at)
            VALUES ('github.clear_actions_cache', '{}', 'processing', 0, %s)
            RETURNING id
            """,
            (stale,),
        )
        job_id = cur.fetchone()[0]
    conn.commit()
    created_ids.append(job_id)

    # Reclaim sweep fires (job -> 'queued', retry_count -> 1), then a second worker's
    # own claim query picks it back up (job -> 'processing' again, same bumped retry_count).
    _reclaim_stale_jobs(conn)
    with conn.cursor() as cur:
        cur.execute("UPDATE jobs SET status = 'processing', updated_at = NOW() WHERE id = %s", (job_id,))
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM jobs WHERE id = %s", (job_id,))
        reprocessed_status, reprocessed_retry_count = cur.fetchone()
    assert reprocessed_status == "processing"
    assert reprocessed_retry_count == 1

    mock_response = MagicMock()
    mock_response.status_code = 204
    mock_response.text = ""
    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        # This (first) worker's in-memory retry_count is stale (captured before the
        # reclaim) -- its completion must not touch the row the second worker now owns.
        process_job(conn, job_id, "github.clear_actions_cache", _payload(), retry_count=0)

    with conn.cursor() as cur:
        cur.execute("SELECT status, retry_count FROM jobs WHERE id = %s", (job_id,))
        final_status, final_retry_count = cur.fetchone()
    assert final_status == "processing"
    assert final_retry_count == 1


def test_process_job_marks_unknown_job_type_failed_without_calling_github():
    conn = _FakeConn()

    with patch("worker.httpx.Client") as mock_client_cls:
        process_job(conn, 6, "some.future.job_type", _payload())
        mock_client_cls.assert_not_called()

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert params[1] == 6
    assert "some.future.job_type" in params[0]
    assert conn.committed is True


def test_global_clear_lists_then_deletes_each_cache_by_id():
    """A global clear lists caches and DELETEs each by id, never a keyless DELETE (GitHub 422s it)."""
    conn = _FakeConn()

    get = MagicMock(return_value=_resp(200, {"actions_caches": [{"id": 1}, {"id": 2}]}))
    delete = MagicMock(return_value=_resp(204))

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 20, "github.clear_actions_cache", _global_payload())

    deleted_urls = [c.args[0] for c in delete.call_args_list]
    assert deleted_urls == [
        "https://api.github.com/repos/acme/demo/actions/caches/1",
        "https://api.github.com/repos/acme/demo/actions/caches/2",
    ]
    assert all(not url.endswith("/actions/caches") for url in deleted_urls)

    sql, params = conn._cursor.calls[0]
    assert "status='done'" in sql
    result = json.loads(params[0])
    assert result == {"ok": True, "deleted": 2}


def test_a_ref_without_a_key_lists_only_that_refs_caches():
    """ref alone must scope the bulk path to that ref, not delete every branch's caches."""
    conn = _FakeConn()

    get = MagicMock(return_value=_resp(200, {"actions_caches": [{"id": 7}]}))
    delete = MagicMock(return_value=_resp(204))

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 19, "github.clear_actions_cache", _global_payload(ref="refs/heads/feature-x"))

    assert get.call_args.kwargs["params"]["ref"] == "refs/heads/feature-x"
    assert [c.args[0] for c in delete.call_args_list] == ["https://api.github.com/repos/acme/demo/actions/caches/7"]


def test_global_clear_with_no_caches_marks_done_with_zero_deleted():
    conn = _FakeConn()

    get = MagicMock(return_value=_resp(200, {"actions_caches": []}))
    delete = MagicMock()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 21, "github.clear_actions_cache", _global_payload())

    delete.assert_not_called()
    sql, params = conn._cursor.calls[0]
    assert "status='done'" in sql
    assert json.loads(params[0]) == {"ok": True, "deleted": 0}


def test_global_clear_paginates_past_a_full_page():
    conn = _FakeConn()

    first = _resp(200, {"actions_caches": [{"id": i} for i in range(100)]})
    second = _resp(200, {"actions_caches": [{"id": 100}]})
    get = MagicMock(side_effect=[first, second])
    delete = MagicMock(return_value=_resp(204))

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 22, "github.clear_actions_cache", _global_payload())

    assert get.call_count == 2
    assert delete.call_count == 101
    assert json.loads(conn._cursor.calls[0][1][0]) == {"ok": True, "deleted": 101}


def test_global_clear_skips_a_cache_that_is_already_gone():
    conn = _FakeConn()

    get = MagicMock(return_value=_resp(200, {"actions_caches": [{"id": 1}, {"id": 2}]}))
    delete = MagicMock(side_effect=[_resp(404), _resp(204)])

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 23, "github.clear_actions_cache", _global_payload())

    sql, params = conn._cursor.calls[0]
    assert "status='done'" in sql
    assert json.loads(params[0]) == {"ok": True, "deleted": 1}


@pytest.mark.parametrize("failure", ["server", "quota", "network"])
def test_global_clear_counts_confirmed_deletes_across_retries(worker_db, failure):
    conn, created_ids = worker_db
    payload = _global_payload(ref="refs/heads/main")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (job_type, payload, status, retry_count, updated_at) "
            "VALUES ('github.clear_actions_cache', %s, 'processing', 0, NOW()) RETURNING id",
            (payload,),
        )
        job_id = cur.fetchone()[0]
    created_ids.append(job_id)
    conn.commit()

    error = _resp(500)
    if failure == "quota":
        error = _resp(403)
        error.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 1800)}
    elif failure == "network":
        error = httpx.ReadTimeout("connection lost")

    get = MagicMock(side_effect=[
        _resp(200, {"actions_caches": [{"id": 1}, {"id": 2}, {"id": 3}]}),
        _resp(200, {"actions_caches": [{"id": 3}]}),
    ])
    delete = MagicMock(side_effect=[_resp(204), _resp(204), error, _resp(204)])
    with patch("worker.httpx.Client", return_value=_mock_client(get=get, delete=delete)):
        process_job(conn, job_id, "github.clear_actions_cache", payload)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET status='processing' WHERE id=%s AND status='queued' RETURNING payload, retry_count",
                (job_id,),
            )
            retry_payload, count = cur.fetchone()
        conn.commit()
        process_job(conn, job_id, "github.clear_actions_cache", retry_payload, retry_count=count)

    with conn.cursor() as cur:
        cur.execute("SELECT result FROM jobs WHERE id=%s AND status='done'", (job_id,))
        assert json.loads(cur.fetchone()[0]) == {"ok": True, "deleted": 3}
    assert get.call_args.kwargs["params"]["ref"] == "refs/heads/main"


@pytest.mark.parametrize("timeout", [psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable])
@pytest.mark.parametrize("write", ["done", "queued"])
def test_cache_clear_keeps_progress_when_status_write_times_out(worker_db, timeout, write):
    conn, created_ids = worker_db
    payload = _global_payload()
    job_id = _insert_processing_job(conn, created_ids)
    with conn.cursor() as cur:
        cur.execute("UPDATE jobs SET job_type='github.clear_actions_cache', payload=%s WHERE id=%s", (payload, job_id))
    conn.commit()

    get = MagicMock(side_effect=[
        _resp(200, {"actions_caches": [{"id": 1}, {"id": 2}]}),
        _resp(200, {"actions_caches": [] if write == "done" else [{"id": 2}]}),
    ])
    delete = MagicMock(side_effect=[_resp(204), _resp(204 if write == "done" else 503), _resp(204)])
    original = worker._fenced_update
    writes = []

    def interrupt_once(*args):
        writes.append(args[2])
        if len(writes) == 1:
            raise timeout("database timeout")
        return original(*args)

    with patch("worker.httpx.Client", return_value=_mock_client(get=get, delete=delete)):
        with patch.object(worker, "_fenced_update", side_effect=interrupt_once):
            process_job(conn, job_id, "github.clear_actions_cache", payload)
        assert f"status='{write}'" in writes[0]
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET status='processing' WHERE id=%s AND status='queued' RETURNING payload, retry_count",
                (job_id,),
            )
            retry_payload, count = cur.fetchone()
        conn.commit()
        process_job(conn, job_id, "github.clear_actions_cache", retry_payload, retry_count=count)

    with conn.cursor() as cur:
        cur.execute("SELECT result FROM jobs WHERE id=%s AND status='done'", (job_id,))
        assert json.loads(cur.fetchone()[0]) == {"ok": True, "deleted": 2}


def test_global_clear_requeues_when_a_delete_returns_5xx():
    conn = _FakeConn()

    get = MagicMock(return_value=_resp(200, {"actions_caches": [{"id": 1}]}))
    delete = MagicMock(return_value=_resp(503))

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 24, "github.clear_actions_cache", _global_payload(), retry_count=0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    assert params[0] == 1  # new retry_count


def test_global_clear_fails_when_the_list_call_is_forbidden():
    conn = _FakeConn()

    get = MagicMock(return_value=_resp(403, {"message": "Resource not accessible by integration"}))
    delete = MagicMock()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=get, delete=delete)
        process_job(conn, 25, "github.clear_actions_cache", _global_payload())

    delete.assert_not_called()
    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert "Resource not accessible by integration" in params[0]


def test_clear_retries_on_a_429_rate_limit():
    """A primary rate limit (429) is transient — requeue, don't mark the job failed."""
    conn = _FakeConn()

    delete = MagicMock(return_value=_resp(429))
    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(delete=delete)
        process_job(conn, 26, "github.clear_actions_cache", _payload(), retry_count=0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    assert params[0] == 1  # new retry_count


def test_clear_retries_on_a_secondary_rate_limit_403():
    """GitHub's secondary/abuse rate limit is a 403 with a Retry-After header — transient,
    not a permission denial."""
    conn = _FakeConn()

    resp = MagicMock()
    resp.status_code = 403
    resp.text = ""
    resp.headers = {"Retry-After": "1"}

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(delete=MagicMock(return_value=resp))
        process_job(conn, 27, "github.clear_actions_cache", _payload(), retry_count=0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    assert params[0] == 1  # new retry_count


def test_targeted_clear_whose_retry_finds_the_cache_gone_is_done():
    conn = _FakeConn()
    delete = MagicMock(side_effect=[httpx.ReadTimeout("read timed out"), _resp(404)])

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(delete=delete)
        process_job(conn, 28, "github.clear_actions_cache", _payload(), retry_count=0)
        process_job(conn, 28, "github.clear_actions_cache", _payload(), retry_count=1)

    (requeue_sql, _), (done_sql, params) = conn._cursor.calls
    assert "status='queued'" in requeue_sql
    assert "status='done'" in done_sql
    assert json.loads(params[0]) == {"ok": True, "deleted": 0}


def test_targeted_clear_retry_still_fails_when_forbidden():
    conn = _FakeConn()

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(delete=MagicMock(return_value=_resp(403)))
        process_job(conn, 29, "github.clear_actions_cache", _payload(), retry_count=1)

    assert "status='failed'" in conn._cursor.calls[0][0]


def test_process_job_dispatches_known_job_type_to_its_handler():
    conn = _FakeConn()

    mock_response = MagicMock()
    mock_response.status_code = 204
    mock_response.text = ""

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 7, "github.clear_actions_cache", _payload())

    sql, params = conn._cursor.calls[0]
    assert "status='done'" in sql
    assert params[1] == 7


def test_fenced_status_update_reports_whether_it_applied(caplog):
    conn = _FakeConn()
    assert _mark_done(conn, 1, {"ok": True}, 0) is True
    assert _mark_failed(conn, 1, "boom", 0) is True
    assert _requeue_for_retry(conn, 1, 0, "boom") is True

    conn._cursor.rowcount = 0  # a second worker already reclaimed/finished the job
    with caplog.at_level("WARNING", logger="worker"):
        assert _mark_done(conn, 1, {"ok": True}, 0) is False
        assert _mark_failed(conn, 1, "boom", 0) is False
        assert _requeue_for_retry(conn, 1, MAX_RETRIES, "boom") is False
    assert caplog.text.count("already claimed by another worker") == 3


def test_handler_does_not_log_done_when_fence_no_ops(caplog):
    conn = _FakeConn()
    conn._cursor.rowcount = 0

    mock_response = MagicMock()
    mock_response.status_code = 204
    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client
        with caplog.at_level("INFO", logger="worker"):
            process_job(conn, 7, "github.clear_actions_cache", _payload())

    assert "job 7 done" not in caplog.text
    assert "already claimed by another worker" in caplog.text


def test_a_job_whose_installation_token_expired_is_failed_without_running_its_handler():
    conn = _FakeConn()
    handler = MagicMock()
    expired = _global_payload(token_expires_at=time.time() - 5)
    with patch.dict("worker.JOB_HANDLERS", {"github.clear_actions_cache": handler}):
        process_job(conn, 1, "github.clear_actions_cache", expired, retry_count=2)

    handler.assert_not_called()
    sql, params = conn._cursor.calls[-1]
    assert "status='failed'" in sql and "jobs_scrub_token" in sql
    assert params[0] == TOKEN_EXPIRED_MESSAGE


def test_a_job_with_a_live_or_unknown_token_expiry_still_runs():
    handler = MagicMock()
    with patch.dict("worker.JOB_HANDLERS", {"github.clear_actions_cache": handler}):
        process_job(_FakeConn(), 1, "github.clear_actions_cache", _global_payload(token_expires_at=time.time() + 3000))
        process_job(_FakeConn(), 2, "github.clear_actions_cache", _global_payload())  # a PAT: no expiry recorded
    assert handler.call_count == 2


def test_process_job_holds_a_job_until_a_spent_primary_quota_resets():
    """#1111: the hourly quota resets ~30 min out. Requeueing on the usual 60-480 s backoff burned every retry
    before then; the job is instead held until the reset, costing one retry."""
    conn = _FakeConn()
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.text = ""
    mock_response.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 1800)}

    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.delete = MagicMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        process_job(conn, 7, "github.clear_actions_cache", _payload(), retry_count=0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql and "make_interval" in sql
    new_retry_count, held_for, job_id, expected_retry_count = params[0], params[2], params[3], params[4]
    assert (new_retry_count, job_id, expected_retry_count) == (1, 7, 0)
    # ~1800 s to the reset + slack, less the 60 s the claim query adds back for retry 1.
    assert 1700 < held_for < 1800


# --- #1688: safety-net rollback, tenant cross-check, redirects and non-JSON bodies ---------------------------------


def _insert_processing_job(conn, created_ids):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (job_type, payload, status, retry_count, updated_at) "
            "VALUES ('test.half_done', '{}', 'processing', 0, NOW()) RETURNING id"
        )
        job_id = cur.fetchone()[0]
    conn.commit()
    created_ids.append(job_id)
    return job_id


def test_safety_net_discards_the_handlers_half_done_writes(worker_db):
    """An unexpected error after the handler wrote something must not commit that write with the 'failed' status."""
    conn, created_ids = worker_db
    job_id = _insert_processing_job(conn, created_ids)

    def half_done(c, jid, _payload_raw, _retry_count):
        with c.cursor() as cur:
            cur.execute("UPDATE jobs SET heartbeat_at = '2000-01-01T00:00:00Z' WHERE id = %s", (jid,))
        raise KeyError("boom")

    with patch.dict("worker.JOB_HANDLERS", {"test.half_done": half_done}):
        process_job(conn, job_id, "test.half_done", "{}", 0)

    with conn.cursor() as cur:
        cur.execute("SELECT status, heartbeat_at FROM jobs WHERE id = %s", (job_id,))
        status, heartbeat_at = cur.fetchone()
    assert status == "failed"
    assert heartbeat_at is None


def test_safety_net_rolls_back_before_marking_failed():
    conn = _FakeConn()
    with patch.dict("worker.JOB_HANDLERS", {"test.boom": MagicMock(side_effect=RuntimeError("boom"))}):
        process_job(conn, 5, "test.boom", "{}", 0)
    assert conn.rolled_back is True
    assert "status='failed'" in conn._cursor.calls[0][0]


def test_a_payload_naming_another_tenant_than_the_job_row_is_failed_without_running():
    handler = MagicMock()
    conn = _FakeConn()
    with patch.dict("worker.JOB_HANDLERS", {"github.backfill_repo_events": handler}):
        process_job(conn, 6, "github.backfill_repo_events", json.dumps({"tenant_id": 7}), 0, job_tenant_id=8)
    handler.assert_not_called()
    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert "tenant_id does not match" in params[0]


@pytest.mark.parametrize(
    "payload_raw, job_tenant_id",
    [
        (json.dumps({"tenant_id": 7}), 7),  # agrees
        (json.dumps({"tenant_id": 7}), None),  # a job row from before jobs.tenant_id
        (json.dumps({"owner": "acme"}), 7),  # a payload without a tenant (cache clear)
        ("not json", 7),
        (json.dumps(["a list"]), 7),
    ],
)
def test_a_payload_that_does_not_contradict_the_job_row_still_runs(payload_raw, job_tenant_id):
    handler = MagicMock()
    with patch.dict("worker.JOB_HANDLERS", {"github.backfill_repo_events": handler}):
        process_job(_FakeConn(), 6, "github.backfill_repo_events", payload_raw, 0, job_tenant_id=job_tenant_id)
    handler.assert_called_once()


def test_handlers_follow_redirects_for_renamed_or_transferred_repos():
    conn = _FakeConn()
    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(delete=MagicMock(return_value=_resp(204)))
        process_job(conn, 1, "github.clear_actions_cache", _payload())
    assert mock_client_cls.call_args.kwargs["follow_redirects"] is True


def _not_json():
    return json.JSONDecodeError("Expecting value", "<html>", 0)


def test_a_cache_listing_that_is_not_json_is_retried_not_failed():
    conn = _FakeConn()
    listing = _resp(200)
    listing.json = MagicMock(side_effect=_not_json())
    with patch("worker.httpx.Client") as mock_client_cls:
        mock_client_cls.return_value = _mock_client(get=MagicMock(return_value=listing))
        process_job(conn, 11, "github.clear_actions_cache", _global_payload())
    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    assert "not JSON" in params[1]


def _backfill_payload(**kwargs):
    enc = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    return json.dumps({"tenant_id": 1, "account_login": "acme", "account_type": "Organization", "token": enc, **kwargs})


def test_an_events_page_that_is_not_json_is_retried_not_failed():
    conn = _FakeConn()
    with patch("worker.httpx.Client"), patch("worker.backfill.fetch_all_events", side_effect=_not_json()):
        process_job(conn, 12, "github.backfill_repo_events", _backfill_payload())
    assert "status='queued'" in conn._cursor.calls[0][0]


def test_an_alert_listing_that_is_not_json_is_retried_not_failed():
    conn = _FakeConn()
    with (
        patch("worker.httpx.Client"),
        patch("worker.security_alerts_backfill.db_now", return_value=datetime.now(timezone.utc)),
        patch("worker.security_alerts_backfill.job_created_at", return_value=None),
        patch("worker.security_alerts_backfill.list_repos", side_effect=_not_json()),
    ):
        process_job(conn, 13, "github.backfill_security_alerts", _backfill_payload())
    assert "status='queued'" in conn._cursor.calls[0][0]


def test_requeue_unreadable_body_keeps_the_reason():
    conn = _FakeConn()
    worker._requeue_unreadable_body(conn, 14, 0, _not_json())
    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql and params[1].startswith("GitHub returned a response that is not JSON")
