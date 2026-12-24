"""Tests for the org-membership reconciliation roster fetch and its worker job handler."""

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import os

import psycopg
import pytest

import membership_reconcile
import org_membership_store
import worker
from _crypto import encrypt_job_token
from config import settings

_DB_URL = settings.database_url.get_secret_value().replace("postgresql+psycopg://", "postgresql://")


class _FakeResponse:
    def __init__(self, json_data, links=None, status_code=200, headers=None):
        self._json_data = json_data
        self.links = links or {}
        self.status_code = status_code
        self.headers = headers or {}
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=MagicMock(), response=self)

    def json(self):
        return self._json_data


class _FakeClient:
    def __init__(self, responses_by_path):
        # {path_substring: [responses...]}: each endpoint gets its own response queue.
        self._responses = {k: list(v) for k, v in responses_by_path.items()}
        self.calls = []

    def get(self, url, headers=None, params=None):
        self.calls.append((url, params))
        for path, queue in self._responses.items():
            if path in url and queue:
                return queue.pop(0)
        raise AssertionError(f"no fake response queued for {url} {params}")


def _member(login, avatar_url="https://example.com/a.png"):
    return {"login": login, "avatar_url": avatar_url}


def test_fetch_org_roster_resolves_role_via_admin_cross_reference():
    client = _FakeClient(
        {
            "/orgs/acme/members": [
                _FakeResponse([_member("owner1")]),  # role=admin (first call)
                _FakeResponse([_member("owner1"), _member("plain-member")]),  # role=all
                _FakeResponse([]),  # filter=2fa_disabled
            ],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )

    roster = membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")

    roles = {m["login"]: m["role"] for m in roster["members"]}
    assert roles == {"owner1": "admin", "plain-member": "member"}
    assert roster["two_factor_disabled_logins"] == set()
    assert roster["outside_logins"] == set()


def test_fetch_org_roster_2fa_overlay_is_none_when_the_call_fails():
    forbidden = _FakeResponse({}, status_code=403)  # no Retry-After/X-RateLimit-Remaining -> genuine 403, no retry
    client = _FakeClient(
        {
            "/orgs/acme/members": [
                _FakeResponse([]),  # role=admin
                _FakeResponse([_member("someone")]),  # role=all
                forbidden,  # filter=2fa_disabled
            ],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )

    with patch("membership_reconcile.time.sleep"):
        roster = membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")

    assert roster["two_factor_disabled_logins"] is None
    assert [m["login"] for m in roster["members"]] == ["someone"]


def test_fetch_org_roster_populates_outside_collaborators():
    client = _FakeClient(
        {
            "/orgs/acme/members": [_FakeResponse([]), _FakeResponse([]), _FakeResponse([])],
            "/orgs/acme/outside_collaborators": [_FakeResponse([_member("contractor")])],
        }
    )

    roster = membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")

    assert roster["outside_logins"] == {"contractor"}


def test_get_all_pages_follows_the_link_header():
    page1 = _FakeResponse([_member("a")], links={"next": {"url": "https://api.github.com/orgs/acme/members?page=2"}})
    page2 = _FakeResponse([_member("b")])
    client = _FakeClient({"/orgs/acme/members": [page1, page2]})

    results = membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})

    assert [m["login"] for m in results] == ["a", "b"]


def test_get_all_pages_retries_a_429_and_succeeds():
    rate_limited = _FakeResponse({}, status_code=429)
    success = _FakeResponse([_member("a")])
    client = _FakeClient({"/orgs/acme/members": [rate_limited, success]})

    with patch("membership_reconcile.time.sleep") as mock_sleep:
        results = membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})

    assert [m["login"] for m in results] == ["a"]
    mock_sleep.assert_called_once()


def test_get_all_pages_raises_after_exhausting_retries():
    responses = [_FakeResponse({}, status_code=429) for _ in range(3)]
    client = _FakeClient({"/orgs/acme/members": responses})

    with patch("membership_reconcile.time.sleep"), pytest.raises(httpx.HTTPStatusError):
        membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})


def test_get_all_pages_raises_roster_incomplete_on_a_non_list_page():
    # A non-list body must never read as "zero results"; reconcile would delete everyone.
    client = _FakeClient({"/orgs/acme/members": [_FakeResponse({"message": "unexpected"})]})

    with pytest.raises(membership_reconcile.RosterIncomplete):
        membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})


def test_get_all_pages_follows_more_pages_than_the_old_fixed_cap_used_to_allow():
    # Large orgs can exceed 20 pages; pagination must not stop at a fixed count.
    page_count = 25
    pages = [
        _FakeResponse(
            [_member(f"m{i}")],
            links={"next": {"url": f"https://api.github.com/orgs/acme/members?page={i + 2}"}} if i < page_count - 1 else None,
        )
        for i in range(page_count)
    ]
    client = _FakeClient({"/orgs/acme/members": pages})

    results = membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})

    assert [m["login"] for m in results] == [f"m{i}" for i in range(page_count)]


def test_get_all_pages_raises_roster_incomplete_on_a_pagination_loop():
    # A next link back to an already-fetched URL must raise, not loop forever.
    looping_url = "https://api.github.com/orgs/acme/members?page=2"
    page1 = _FakeResponse([_member("a")], links={"next": {"url": looping_url}})
    page2 = _FakeResponse([_member("b")], links={"next": {"url": looping_url}})
    client = _FakeClient({"/orgs/acme/members": [page1, page2]})

    with pytest.raises(membership_reconcile.RosterIncomplete):
        membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})


def test_get_all_pages_raises_roster_incomplete_on_a_malformed_entry():
    # A login-less entry would be silently dropped and look like a departure.
    client = _FakeClient({"/orgs/acme/members": [_FakeResponse([_member("a"), {"avatar_url": "https://example.com/b.png"}])]})

    with pytest.raises(membership_reconcile.RosterIncomplete):
        membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})


def test_get_all_pages_raises_roster_incomplete_on_invalid_json():
    bad_json = _FakeResponse([])
    bad_json.json = MagicMock(side_effect=ValueError("Expecting value: line 1 column 1 (char 0)"))
    client = _FakeClient({"/orgs/acme/members": [bad_json]})

    with pytest.raises(membership_reconcile.RosterIncomplete):
        membership_reconcile._get_all_pages(client, "https://api.github.com", {}, "/orgs/acme/members", {})


def test_fetch_org_roster_2fa_overlay_propagates_roster_incomplete():
    client = _FakeClient(
        {
            "/orgs/acme/members": [
                _FakeResponse([]),  # role=admin
                _FakeResponse([_member("someone")]),  # role=all
                _FakeResponse({"message": "unexpected"}),  # filter=2fa_disabled -- non-list page
            ],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )

    with pytest.raises(membership_reconcile.RosterIncomplete):
        membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")


@pytest.mark.parametrize("status", [429, 502])
def test_fetch_org_roster_2fa_overlay_propagates_transient_errors(status):
    client = _FakeClient(
        {
            "/orgs/acme/members": [
                _FakeResponse([]),  # role=admin
                _FakeResponse([_member("someone")]),  # role=all
                *[_FakeResponse({}, status_code=status)] * 3,  # filter=2fa_disabled, all retries
            ],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )

    with patch("membership_reconcile.time.sleep"), pytest.raises(httpx.HTTPStatusError):
        membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")


def test_fetch_org_roster_2fa_overlay_propagates_network_errors():
    class _Down(_FakeClient):
        def get(self, url, headers=None, params=None):
            if params and params.get("filter") == "2fa_disabled":
                raise httpx.ConnectError("boom")
            return super().get(url, headers=headers, params=params)

    client = _Down(
        {
            "/orgs/acme/members": [_FakeResponse([]), _FakeResponse([_member("someone")])],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )

    with patch("membership_reconcile.time.sleep"), pytest.raises(httpx.RequestError):
        membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")


def test_fetch_org_roster_propagates_roster_incomplete_for_the_members_call():
    # Unlike the 2FA overlay, an incomplete core fetch must propagate.
    client = _FakeClient(
        {
            "/orgs/acme/members": [_FakeResponse({"message": "unexpected"})],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )

    with pytest.raises(membership_reconcile.RosterIncomplete):
        membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")


class _FakeCursor:
    def __init__(self):
        self.calls = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return None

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
    enc = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    return json.dumps({"tenant_id": 1, "org_login": "acme", "token": enc, **kwargs})


def test_handler_marks_failed_on_invalid_payload():
    conn = _FakeConn()
    worker._handle_reconcile_org_membership(conn, 1, "{}", 0)
    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql


def test_handler_marks_failed_on_undecryptable_token():
    conn = _FakeConn()
    bad_payload = json.dumps({"tenant_id": 1, "org_login": "acme", "token": "not-encrypted"})
    worker._handle_reconcile_org_membership(conn, 1, bad_payload, 0)
    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql
    assert params[0] == worker.TOKEN_DECRYPT_FAILED_MESSAGE


def test_handler_marks_failed_on_4xx_from_github():
    conn = _FakeConn()
    with patch("worker.membership_reconcile.fetch_org_roster") as mock_fetch, patch("worker.httpx.Client"), patch(
        "worker.org_membership_store.acquire_tenant_lock"
    ), patch("worker.org_membership_store.release_tenant_lock"):
        mock_response = MagicMock(status_code=404)
        mock_fetch.side_effect = httpx.HTTPStatusError("error", request=MagicMock(), response=mock_response)
        worker._handle_reconcile_org_membership(conn, 2, _payload(), 0)

    sql, params = conn._cursor.calls[0]
    assert "status='failed'" in sql


def test_handler_requeues_on_5xx_from_github():
    conn = _FakeConn()
    with patch("worker.membership_reconcile.fetch_org_roster") as mock_fetch, patch("worker.httpx.Client"), patch(
        "worker.org_membership_store.acquire_tenant_lock"
    ), patch("worker.org_membership_store.release_tenant_lock"):
        mock_response = MagicMock(status_code=502)
        mock_fetch.side_effect = httpx.HTTPStatusError("error", request=MagicMock(), response=mock_response)
        worker._handle_reconcile_org_membership(conn, 3, _payload(), 0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql


def test_handler_requeues_on_an_exhausted_429_from_github():
    # Still rate-limited after internal retries: must requeue, not fail permanently.
    conn = _FakeConn()
    with patch("worker.membership_reconcile.fetch_org_roster") as mock_fetch, patch("worker.httpx.Client"), patch(
        "worker.org_membership_store.acquire_tenant_lock"
    ), patch("worker.org_membership_store.release_tenant_lock"):
        mock_response = MagicMock(status_code=429, headers={})
        mock_fetch.side_effect = httpx.HTTPStatusError("error", request=MagicMock(), response=mock_response)
        worker._handle_reconcile_org_membership(conn, 6, _payload(), 0)

    sql, _params = conn._cursor.calls[0]
    assert "status='queued'" in sql


def test_handler_requeues_on_an_exhausted_secondary_rate_limit_403():
    conn = _FakeConn()
    with patch("worker.membership_reconcile.fetch_org_roster") as mock_fetch, patch("worker.httpx.Client"), patch(
        "worker.org_membership_store.acquire_tenant_lock"
    ), patch("worker.org_membership_store.release_tenant_lock"):
        mock_response = MagicMock(status_code=403, headers={"Retry-After": "30"})
        mock_fetch.side_effect = httpx.HTTPStatusError("error", request=MagicMock(), response=mock_response)
        worker._handle_reconcile_org_membership(conn, 7, _payload(), 0)

    sql, _params = conn._cursor.calls[0]
    assert "status='queued'" in sql


def test_handler_marks_failed_on_a_genuine_403_not_a_rate_limit():
    # A plain permission-denied 403 is terminal, not requeued.
    conn = _FakeConn()
    with patch("worker.membership_reconcile.fetch_org_roster") as mock_fetch, patch("worker.httpx.Client"), patch(
        "worker.org_membership_store.acquire_tenant_lock"
    ), patch("worker.org_membership_store.release_tenant_lock"):
        mock_response = MagicMock(status_code=403, headers={})
        mock_fetch.side_effect = httpx.HTTPStatusError("error", request=MagicMock(), response=mock_response)
        worker._handle_reconcile_org_membership(conn, 8, _payload(), 0)

    sql, _params = conn._cursor.calls[0]
    assert "status='failed'" in sql


def test_handler_requeues_on_network_error():
    conn = _FakeConn()
    with patch("worker.membership_reconcile.fetch_org_roster", side_effect=httpx.RequestError("connection reset")), patch(
        "worker.httpx.Client"
    ), patch("worker.org_membership_store.acquire_tenant_lock"), patch("worker.org_membership_store.release_tenant_lock"):
        worker._handle_reconcile_org_membership(conn, 4, _payload(), 0)

    sql, params = conn._cursor.calls[0]
    assert "status='queued'" in sql


def test_handler_requeues_on_roster_incomplete():
    conn = _FakeConn()
    with patch(
        "worker.membership_reconcile.fetch_org_roster",
        side_effect=membership_reconcile.RosterIncomplete("pagination looped back to an already-fetched page"),
    ), patch("worker.httpx.Client"), patch("worker.org_membership_store.acquire_tenant_lock"), patch(
        "worker.org_membership_store.release_tenant_lock"
    ):
        worker._handle_reconcile_org_membership(conn, 4, _payload(), 0)

    sql, _params = conn._cursor.calls[0]
    assert "status='queued'" in sql


def test_handler_requeues_when_a_roster_page_is_not_json():
    conn = _FakeConn()
    with patch(
        "worker.membership_reconcile.fetch_org_roster", side_effect=json.JSONDecodeError("Expecting value", "<html>", 0)
    ), patch("worker.httpx.Client"), patch("worker.org_membership_store.acquire_tenant_lock"), patch(
        "worker.org_membership_store.release_tenant_lock"
    ) as release:
        worker._handle_reconcile_org_membership(conn, 4, _payload(), 0)

    sql, _params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    release.assert_called_once()


class _FailingCursor(_FakeCursor):
    has_failed = False

    def execute(self, sql, params=None):
        if not self.has_failed:
            self.has_failed = True
            raise psycopg.OperationalError("simulated database failure")
        super().execute(sql, params)


class _FailingConn(_FakeConn):
    def __init__(self):
        super().__init__()
        self._cursor = _FailingCursor()


def test_handler_rolls_back_and_requeues_on_a_db_error():
    conn = _FailingConn()
    roster = {"members": [], "two_factor_disabled_logins": set(), "outside_logins": set()}

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch(
        "worker.httpx.Client"
    ), patch("worker.org_membership_store.acquire_tenant_lock"), patch("worker.org_membership_store.release_tenant_lock"):
        worker._handle_reconcile_org_membership(conn, 5, _payload(), 0)

    assert conn.rolled_back is True
    sql, _params = conn._cursor.calls[0]
    assert "status='queued'" in sql
    assert not any("org_membership_sync_cursors" in sql for sql, _params in conn._cursor.calls)


def _purge_audit_logs(where, params):
    """Audit rows are append-only for the runtime roles (0122), so cleanup connects as the owner."""
    url = os.environ.get("TEST_OWNER_DATABASE_URL", _DB_URL).replace("+psycopg", "")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"DELETE FROM audit_logs WHERE {where}", params)


@pytest.fixture()
def pg_conn():
    conn = psycopg.connect(_DB_URL, autocommit=False)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture()
def tenant_id(pg_conn):
    email = "s6b-reconcile-tests@example.com"
    with pg_conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE lower(email) = lower(%s)", (email,))
        row = cur.fetchone()
        user_id = row[0] if row else None
        if user_id is None:
            cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING id", (email,))
            user_id = cur.fetchone()[0]
        cur.execute("SELECT id FROM tenants WHERE personal_user_id = %s", (user_id,))
        row = cur.fetchone()
        result = row[0] if row else None
        if result is None:
            cur.execute("INSERT INTO tenants (kind, personal_user_id) VALUES ('personal', %s) RETURNING id", (user_id,))
            result = cur.fetchone()[0]
    pg_conn.commit()
    return result


def _payload_for(tenant_id: int, org_login: str = "acme") -> str:
    enc = encrypt_job_token("secret", settings.job_secret_key.get_secret_value())
    return json.dumps({"tenant_id": tenant_id, "org_login": org_login, "token": enc})


def _org_members(conn, tenant_id):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT login, role, two_factor_enabled FROM org_members WHERE tenant_id = %s ORDER BY login", (tenant_id,)
        )
        return cur.fetchall()


def _sync_cursor(conn, tenant_id):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT org_login, last_synced_at FROM org_membership_sync_cursors WHERE tenant_id = %s", (tenant_id,)
        )
        return cur.fetchone()


def test_handler_inserts_members_and_upserts_cursor(pg_conn, tenant_id):
    roster = {
        "members": [
            {"login": "reconcile-owner", "avatar_url": "a", "role": "admin"},
            {"login": "reconcile-member", "avatar_url": "b", "role": "member"},
        ],
        # Overlay succeeded: only reconcile-member has 2FA disabled.
        "two_factor_disabled_logins": {"reconcile-member"},
        "outside_logins": set(),
    }

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 100, _payload_for(tenant_id), 0)

    rows = _org_members(pg_conn, tenant_id)
    assert rows == [
        ("reconcile-member", "member", False),
        ("reconcile-owner", "admin", True),
    ]
    cursor = _sync_cursor(pg_conn, tenant_id)
    assert cursor[0] == "acme"
    assert cursor[1] is not None


def test_handler_requeues_without_advancing_the_cursor_when_the_2fa_overlay_returns_502(pg_conn, tenant_id):
    # Real fetch_org_roster against a fake GitHub: only the filter=2fa_disabled call fails (#1489).
    client = _FakeClient(
        {
            "/orgs/acme/members": [
                _FakeResponse([]),  # role=admin
                _FakeResponse([_member("reconcile-overlay-member")]),  # role=all
                *[_FakeResponse({}, status_code=502)] * 3,  # filter=2fa_disabled, all retries
            ],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )
    http_client = MagicMock()
    http_client.__enter__.return_value = client
    cursor_before = _sync_cursor(pg_conn, tenant_id)  # the shared tenant may carry one from other tests

    with patch("worker.httpx.Client", return_value=http_client), patch("membership_reconcile.time.sleep"), patch(
        "worker._requeue_for_retry"
    ) as requeue, patch("worker._mark_done") as mark_done:
        worker._handle_reconcile_org_membership(pg_conn, 103, _payload_for(tenant_id), 0)

    requeue.assert_called_once()
    mark_done.assert_not_called()
    assert "reconcile-overlay-member" not in [row[0] for row in _org_members(pg_conn, tenant_id)]
    assert _sync_cursor(pg_conn, tenant_id) == cursor_before


def test_a_status_write_that_times_out_still_frees_the_lock_and_surfaces_the_timeout(pg_conn, tenant_id):
    roster = {
        "members": [{"login": "reconcile-timeout", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": set(),
        "outside_logins": set(),
    }

    def timed_out(conn, *_args):
        # What a lock_timeout on the jobs row does: the statement fails and the transaction is left aborted.
        with pytest.raises(psycopg.errors.DivisionByZero):
            conn.execute("SELECT 1/0")
        raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch(
        "worker.httpx.Client"
    ), patch("worker._mark_done", side_effect=timed_out):
        with pytest.raises(psycopg.errors.LockNotAvailable):
            worker._handle_reconcile_org_membership(pg_conn, 101, _payload_for(tenant_id), 0)

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = %s AND granted", (tenant_id,)
        )
        assert cur.fetchone()[0] == 0
    pg_conn.rollback()


def test_handler_removes_a_member_no_longer_in_the_roster(pg_conn, tenant_id):
    first = {
        "members": [
            {"login": "reconcile-leaver", "avatar_url": "a", "role": "member"},
            {"login": "reconcile-stayer", "avatar_url": "b", "role": "member"},
        ],
        "two_factor_disabled_logins": {"reconcile-leaver", "reconcile-stayer"},
        "outside_logins": set(),
    }
    # reconcile-leaver dropped from a still-non-empty roster: a missed removal.
    second = {
        "members": [{"login": "reconcile-stayer", "avatar_url": "b", "role": "member"}],
        "two_factor_disabled_logins": {"reconcile-stayer"},
        "outside_logins": set(),
    }

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=first), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 101, _payload_for(tenant_id, "leaver-org"), 0)
    assert {r[0] for r in _org_members(pg_conn, tenant_id)} == {"reconcile-leaver", "reconcile-stayer"}

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=second), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 102, _payload_for(tenant_id, "leaver-org"), 0)
    assert {r[0] for r in _org_members(pg_conn, tenant_id)} == {"reconcile-stayer"}


def test_handler_empty_roster_does_not_wipe_existing_members(pg_conn, tenant_id):
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO repo_collaborators (tenant_id, repo, login, permission, source, is_outside_collaborator, granted_at) "
            "VALUES (%s, 'acme/empty-org-repo', 'reconcile-survivor', 'push', 'direct', FALSE, %s) "
            "ON CONFLICT (tenant_id, repo, login) DO UPDATE SET is_outside_collaborator = FALSE",
            (tenant_id, datetime.now(timezone.utc)),
        )

    seeded = {
        "members": [{"login": "reconcile-survivor", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": set(),
        "outside_logins": set(),
    }
    empty = {"members": [], "two_factor_disabled_logins": set(), "outside_logins": set()}

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=seeded), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 110, _payload_for(tenant_id, "empty-org"), 0)
    assert len(_org_members(pg_conn, tenant_id)) == 1

    # An empty roster is a no-op for both org_members and repo_collaborators outside status.
    with patch("worker.membership_reconcile.fetch_org_roster", return_value=empty), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 111, _payload_for(tenant_id, "empty-org"), 0)
    assert len(_org_members(pg_conn, tenant_id)) == 1

    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT is_outside_collaborator FROM repo_collaborators WHERE tenant_id = %s AND login = 'reconcile-survivor'",
            (tenant_id,),
        )
        (is_outside,) = cur.fetchone()
    assert is_outside is False


def test_handler_backfills_is_outside_collaborator_on_existing_repo_collaborators(pg_conn, tenant_id):
    # ON CONFLICT DO UPDATE: the handler commits, so a plain INSERT would collide on reruns;
    # this also reseeds is_outside_collaborator to NULL.
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO repo_collaborators (tenant_id, repo, login, permission, source, is_outside_collaborator, granted_at) "
            "VALUES (%s, 'acme/widgets', 'direct-member', 'push', 'direct', NULL, %s), "
            "(%s, 'acme/widgets', 'contractor', 'push', 'direct', NULL, %s) "
            "ON CONFLICT (tenant_id, repo, login) DO UPDATE SET is_outside_collaborator = NULL",
            (tenant_id, datetime.now(timezone.utc), tenant_id, datetime.now(timezone.utc)),
        )

    roster = {
        "members": [{"login": "direct-member", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": set(),
        "outside_logins": {"contractor"},
    }

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 103, _payload_for(tenant_id, "outside-org"), 0)

    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        # Scoped to this test's repo: the shared tenant has other tests' committed rows.
        cur.execute(
            "SELECT login, is_outside_collaborator FROM repo_collaborators "
            "WHERE tenant_id = %s AND repo = 'acme/widgets' ORDER BY login",
            (tenant_id,),
        )
        rows = cur.fetchall()
    assert rows == [("contractor", True), ("direct-member", False)]


@pytest.mark.parametrize("overlay_available", [True, False])
def test_handler_prunes_collaborators_that_are_neither_members_nor_outside_but_spares_newer_grants(
    pg_conn, tenant_id, overlay_available
):
    from datetime import timedelta

    repo = f"acme/prune-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO repo_collaborators (tenant_id, repo, login, permission, source, is_outside_collaborator, granted_at) "
            "VALUES (%s, %s, 'prune-member', 'push', 'direct', NULL, %s), "
            "(%s, %s, 'prune-contractor', 'push', 'direct', NULL, %s), "
            "(%s, %s, 'prune-ghost', 'admin', 'direct', TRUE, %s), "
            "(%s, %s, 'prune-just-granted', 'admin', 'direct', NULL, %s)",
            (
                tenant_id, repo, now - timedelta(hours=1),
                tenant_id, repo, now - timedelta(hours=1),
                tenant_id, repo, now - timedelta(hours=1),  # removal webhook missed
                tenant_id, repo, now + timedelta(hours=1),  # granted after the roster snapshot
            ),
        )
    roster = {
        "members": [{"login": "prune-member", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": set() if overlay_available else None,  # None: roster may be public-only
        "outside_logins": {"prune-contractor"},
    }

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 140, _payload_for(tenant_id, "prune-org"), 0)

    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT login FROM repo_collaborators WHERE tenant_id = %s AND repo = %s ORDER BY login", (tenant_id, repo))
        remaining = [r[0] for r in cur.fetchall()]
    expected = ["prune-contractor", "prune-just-granted", "prune-member"]
    assert remaining == (expected if overlay_available else ["prune-contractor", "prune-ghost", "prune-just-granted", "prune-member"])


def test_handler_preserves_two_factor_enabled_when_the_overlay_is_unavailable(pg_conn, tenant_id):
    first = {
        "members": [{"login": "reconcile-2fa", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": set(),  # overlay succeeded, nobody disabled -> enabled=True
        "outside_logins": set(),
    }
    with patch("worker.membership_reconcile.fetch_org_roster", return_value=first), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 104, _payload_for(tenant_id, "twofa-org"), 0)
    assert _org_members(pg_conn, tenant_id)[0][2] is True

    # Overlay failed on the second poll: two_factor_enabled must stay True, not NULL.
    second = {
        "members": [{"login": "reconcile-2fa", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": None,
        "outside_logins": set(),
    }
    with patch("worker.membership_reconcile.fetch_org_roster", return_value=second), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 105, _payload_for(tenant_id, "twofa-org"), 0)
    assert _org_members(pg_conn, tenant_id)[0][2] is True


def test_removal_received_during_the_roster_fetch_still_deletes_the_new_member(pg_conn, tenant_id):
    # The roster still lists the user; the member_removed webhook arrives while it is being
    # fetched, and the consumer applies it only after the reconcile commits.
    received = {}
    login = f"reconcile-raced-{uuid.uuid4().hex[:8]}"  # fixtures commit; a reused login keeps its old added_at

    def fetch(*_args, **_kwargs):
        # webhook_deliveries.received_at is stamped by the database, so the stand-in uses its clock too
        with pg_conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp()")
            received["at"] = cur.fetchone()[0]
        pg_conn.commit()
        return {
            "members": [{"login": login, "avatar_url": "a", "role": "member"}],
            "two_factor_disabled_logins": set(),
            "outside_logins": set(),
        }

    with patch("worker.membership_reconcile.fetch_org_roster", side_effect=fetch), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 120, _payload_for(tenant_id, "raced-org"), 0)
    assert login in {r[0] for r in _org_members(pg_conn, tenant_id)}

    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        org_membership_store.remove_org_member(
            cur, tenant_id=tenant_id, login=login, event_received_at=received["at"]
        )
    assert login not in {r[0] for r in _org_members(pg_conn, tenant_id)}


def test_fetch_org_roster_outside_logins_is_none_when_the_app_lacks_permission():
    forbidden = _FakeResponse({}, status_code=403)  # genuine 403: no rate-limit headers, so no retry
    client = _FakeClient(
        {
            "/orgs/acme/members": [_FakeResponse([]), _FakeResponse([_member("someone")]), _FakeResponse([])],
            "/orgs/acme/outside_collaborators": [forbidden],
        }
    )

    roster = membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")

    assert roster["outside_logins"] is None
    assert [m["login"] for m in roster["members"]] == ["someone"]


def test_fetch_org_roster_still_raises_when_outside_collaborators_hits_a_server_error():
    client = _FakeClient(
        {
            "/orgs/acme/members": [_FakeResponse([]), _FakeResponse([_member("someone")]), _FakeResponse([])],
            "/orgs/acme/outside_collaborators": [_FakeResponse({}, status_code=502)] * 3,
        }
    )

    with patch("membership_reconcile.time.sleep"), pytest.raises(httpx.HTTPStatusError):
        membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")


def test_handler_keeps_outside_flags_when_the_outside_collaborators_call_was_refused(pg_conn, tenant_id):
    login = f"reconcile-keep-{uuid.uuid4().hex[:8]}"
    repo = f"acme/keep-{uuid.uuid4().hex[:8]}"
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO repo_collaborators (tenant_id, repo, login, permission, source, is_outside_collaborator, granted_at) "
            "VALUES (%s, %s, %s, 'push', 'direct', FALSE, %s)",
            (tenant_id, repo, login, datetime.now(timezone.utc)),
        )
    roster = {
        "members": [{"login": "someone-else", "avatar_url": "a", "role": "member"}],
        "two_factor_disabled_logins": set(),
        "outside_logins": None,
    }

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 130, _payload_for(tenant_id, "keep-org"), 0)

    assert "someone-else" in {r[0] for r in _org_members(pg_conn, tenant_id)}
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT is_outside_collaborator FROM repo_collaborators WHERE tenant_id = %s AND repo = %s", (tenant_id, repo))
        assert cur.fetchone() == (False,)  # not flipped to outside by a missing list


@pytest.mark.parametrize(
    "status, headers, body, expected",
    [
        (403, {"X-RateLimit-Remaining": "4999"}, '{"message": "You have exceeded a secondary rate limit."}', True),
        (403, {"X-RateLimit-Remaining": "4999"}, '{"message": "Resource not accessible by integration"}', False),
        (403, {"Retry-After": "30"}, "", True),
        (404, {}, '{"message": "secondary rate limit"}', False),
    ],
    ids=["message-only", "permission-refusal", "retry-after", "not-a-403"],
)
def test_secondary_rate_limit_is_detected_from_the_message_too(status, headers, body, expected):
    resp = httpx.Response(status, headers=headers, text=body)

    assert membership_reconcile._is_secondary_rate_limit(resp) is expected


def test_a_message_only_secondary_rate_limit_is_not_slept_on_in_line():
    limited = _FakeResponse({}, status_code=403)
    limited.text = '{"message": "You have exceeded a secondary rate limit."}'
    client = _FakeClient({"/orgs/acme/members": [limited]})

    with patch("membership_reconcile.time.sleep") as mock_sleep:
        resp = membership_reconcile._get_with_retry(client, "https://api.github.com/orgs/acme/members", {}, None)

    assert resp is limited
    mock_sleep.assert_not_called()
    assert membership_reconcile._is_secondary_rate_limit(resp) is True


# --- applying the roster to Clevis memberships (#805) ---

def _roster_member(login, github_id, role="member"):
    return {"login": login, "avatar_url": "", "role": role, "github_user_id": github_id}


@pytest.fixture()
def gh_users(pg_conn, tenant_id):
    """Three users with GitHub ids, memberships in the tenant: gh-admin (github), gh-gone (github),
    inv-gone (invite); cleaned up afterwards."""
    suffix = uuid.uuid4().hex[:8]
    base = 960_000 + int(suffix[:4], 16)
    ids = {}
    with pg_conn.cursor() as cur:
        for key, offset in (("admin", 1), ("gone", 2), ("invited", 3)):
            cur.execute(
                "INSERT INTO users (email, github_user_id) VALUES (%s, %s) RETURNING id",
                (f"s805-{key}-{suffix}@example.com", base + offset),
            )
            ids[key] = (cur.fetchone()[0], base + offset)
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO memberships (tenant_id, user_id, role, source) VALUES "
            "(%s, %s, 'admin', 'github'), (%s, %s, 'admin', 'github'), (%s, %s, 'admin', 'invite')",
            (tenant_id, ids["admin"][0], tenant_id, ids["gone"][0], tenant_id, ids["invited"][0]),
        )
    pg_conn.commit()
    try:
        yield ids
    finally:
        pg_conn.rollback()
        user_ids = [v[0] for v in ids.values()]
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute("DELETE FROM memberships WHERE user_id = ANY(%s)", (user_ids,))
            pg_conn.commit()
            _purge_audit_logs("tenant_id = %s AND target = ANY(%s)", (tenant_id, [f"github_user:{v[1]}" for v in ids.values()]))
            cur.execute("DELETE FROM users WHERE id = ANY(%s)", (user_ids,))
        pg_conn.commit()


def _memberships(pg_conn, tenant_id, user_ids):
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT user_id, role, source FROM memberships WHERE user_id = ANY(%s)", (user_ids,))
        return {row[0]: (row[1], row[2]) for row in cur.fetchall()}


def test_reconcile_revokes_github_membership_of_a_user_missing_from_the_roster(pg_conn, tenant_id, gh_users):
    members = [_roster_member("gh-admin", gh_users["admin"][1], "admin")]
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        org_membership_store.reconcile_github_memberships(cur, tenant_id=tenant_id, members=members)
    pg_conn.commit()

    left = _memberships(pg_conn, tenant_id, [v[0] for v in gh_users.values()])
    # the removed github-sourced member is gone; the roster member and the invite-sourced one stay
    assert set(left) == {gh_users["admin"][0], gh_users["invited"][0]}
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT actor, payload FROM audit_logs WHERE action = 'membership.github_revoked' AND target = %s AND tenant_id = %s",
            (f"github_user:{gh_users['gone'][1]}", tenant_id),
        )
        actor, audit_payload = cur.fetchone()
    assert actor == "github-reconcile"
    assert json.loads(audit_payload)["reason"] == "reconcile"


def test_removing_a_member_revokes_their_api_tokens_when_the_org_opted_in(pg_conn, gh_users):
    suffix = uuid.uuid4().hex[:8]
    gone_id, admin_id = gh_users["gone"][0], gh_users["admin"][0]
    with pg_conn.cursor() as cur:
        cur.execute("INSERT INTO orgs (github_login, revoke_tokens_on_creator_leave) VALUES (%s, TRUE) RETURNING id", (f"tok-org-{suffix}",))
        org_row = cur.fetchone()[0]
        cur.execute("INSERT INTO tenants (kind, org_id) VALUES ('org', %s) RETURNING id", (org_row,))
        tid = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tid)}")
        cur.execute("UPDATE orgs SET tenant_id = %s WHERE id = %s", (tid, org_row))
        # gone is a second github admin so the last-admin guard does not apply.
        cur.execute(
            "INSERT INTO memberships (tenant_id, user_id, role, source) VALUES (%s, %s, 'admin', 'github'), (%s, %s, 'admin', 'github')",
            (tid, gone_id, tid, admin_id),
        )
        for who, uid in (("gone", gone_id), ("admin", admin_id)):
            cur.execute(
                "INSERT INTO api_tokens (tenant_id, name, token_hash, prefix, created_by, created_by_user_id) "
                "VALUES (%s, %s, %s, 'clv_', 'x', %s)",
                (tid, f"{who}-{suffix}", f"hash-{who}-{suffix}", uid),
            )
    pg_conn.commit()
    try:
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tid)}")
            org_membership_store.revoke_github_membership(cur, tenant_id=tid, github_user_id=gh_users["gone"][1], login="gh-gone")
        pg_conn.commit()
        with pg_conn.cursor() as cur:
            cur.execute("SELECT name, revoked_at IS NOT NULL FROM api_tokens WHERE tenant_id = %s", (tid,))
            revoked = dict(cur.fetchall())
            cur.execute("SELECT count(*) FROM audit_logs WHERE tenant_id = %s AND action = 'api_token.auto_revoked'", (tid,))
            audited = cur.fetchone()[0]
        assert revoked == {f"gone-{suffix}": True, f"admin-{suffix}": False}
        assert audited == 1
    finally:
        pg_conn.rollback()
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tid)}")
            _purge_audit_logs("tenant_id = %s", (tid,))
            for table in ("api_tokens", "memberships"):
                cur.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tid,))
            cur.execute("UPDATE orgs SET tenant_id = NULL WHERE id = %s", (org_row,))
            cur.execute("DELETE FROM tenants WHERE id = %s", (tid,))
            cur.execute("DELETE FROM orgs WHERE id = %s", (org_row,))
        pg_conn.commit()


def test_reconcile_demotes_a_github_admin_that_github_lists_as_member(pg_conn, tenant_id, gh_users):
    members = [
        _roster_member("someone-else", 1, "admin"),
        _roster_member("gh-admin", gh_users["admin"][1], "member"),
        _roster_member("gh-gone", gh_users["gone"][1], "admin"),
        _roster_member("inv", gh_users["invited"][1], "member"),
    ]
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        org_membership_store.reconcile_github_memberships(cur, tenant_id=tenant_id, members=members)
    pg_conn.commit()

    left = _memberships(pg_conn, tenant_id, [v[0] for v in gh_users.values()])
    assert left[gh_users["admin"][0]] == ("member", "github")
    assert left[gh_users["gone"][0]] == ("admin", "github")  # still an admin on GitHub: untouched
    assert left[gh_users["invited"][0]] == ("admin", "invite")  # invite-sourced rows are never touched


def _make_gh_admin_the_only_admin(pg_conn, tenant_id, gh_users):
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "UPDATE memberships SET role = 'member' WHERE tenant_id = %s AND user_id = ANY(%s)",
            (tenant_id, [gh_users["gone"][0], gh_users["invited"][0]]),
        )
        cur.execute("SELECT count(*) FROM memberships WHERE tenant_id = %s AND role = 'admin'", (tenant_id,))
        assert cur.fetchone()[0] == 1  # the fixture tenant is otherwise empty: gh-admin is the one admin


def _refusals(pg_conn, tenant_id, action):
    with pg_conn.cursor() as cur:
        cur.execute("SELECT payload FROM audit_logs WHERE action = %s AND tenant_id = %s", (action, tenant_id))
        return [json.loads(row[0]) for row in cur.fetchall()]


def test_reconcile_never_revokes_the_last_admin(pg_conn, tenant_id, gh_users):
    _make_gh_admin_the_only_admin(pg_conn, tenant_id, gh_users)
    # GitHub lists a different admin and no longer lists gh-admin, who is the org's only Clevis admin.
    members = [_roster_member("someone-else", 1, "admin"), _roster_member("gh-gone", gh_users["gone"][1], "member")]
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        org_membership_store.reconcile_github_memberships(cur, tenant_id=tenant_id, members=members)
    pg_conn.commit()

    assert _memberships(pg_conn, tenant_id, [gh_users["admin"][0]])[gh_users["admin"][0]] == ("admin", "github")
    assert _refusals(pg_conn, tenant_id, "membership.github_revoke_refused")[0]["refused"] == "last_admin"


def test_reconcile_never_demotes_the_last_admin(pg_conn, tenant_id, gh_users):
    _make_gh_admin_the_only_admin(pg_conn, tenant_id, gh_users)
    members = [_roster_member("someone-else", 1, "admin"), _roster_member("gh-admin", gh_users["admin"][1], "member")]
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        org_membership_store.reconcile_github_memberships(cur, tenant_id=tenant_id, members=members)
    pg_conn.commit()

    assert _memberships(pg_conn, tenant_id, [gh_users["admin"][0]])[gh_users["admin"][0]] == ("admin", "github")
    assert _refusals(pg_conn, tenant_id, "membership.github_demote_refused")[0]["refused"] == "last_admin"


@pytest.mark.parametrize(
    "members",
    [
        [],  # empty roster
        [{"login": "m", "avatar_url": "", "role": "member", "github_user_id": 1}],  # no admin: likely public-only
        [{"login": "a", "avatar_url": "", "role": "admin", "github_user_id": None}],  # entry without a GitHub id
    ],
)
def test_reconcile_changes_nothing_on_an_untrustworthy_roster(pg_conn, tenant_id, gh_users, members):
    before = _memberships(pg_conn, tenant_id, [v[0] for v in gh_users.values()])
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        org_membership_store.reconcile_github_memberships(cur, tenant_id=tenant_id, members=members)
    pg_conn.commit()
    assert _memberships(pg_conn, tenant_id, [v[0] for v in gh_users.values()]) == before


def test_fetch_org_roster_keeps_the_github_user_id():
    client = _FakeClient(
        {
            "/orgs/acme/members": [
                _FakeResponse([{**_member("owner1"), "id": 11}]),
                _FakeResponse([{**_member("owner1"), "id": 11}, {**_member("plain"), "id": 22}]),
                _FakeResponse([]),
            ],
            "/orgs/acme/outside_collaborators": [_FakeResponse([])],
        }
    )
    roster = membership_reconcile.fetch_org_roster(client, "https://api.github.com", {}, "acme")
    assert {m["login"]: m["github_user_id"] for m in roster["members"]} == {"owner1": 11, "plain": 22}


def test_handler_leaves_memberships_alone_when_the_2fa_overlay_failed():
    conn = _FakeConn()
    roster = {"members": [_roster_member("a", 1, "admin")], "two_factor_disabled_logins": None, "outside_logins": set()}
    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch("worker.httpx.Client"), patch(
        "worker.org_membership_store.acquire_tenant_lock"
    ), patch("worker.org_membership_store.release_tenant_lock"), patch(
        "worker.org_membership_store.reconcile_github_memberships"
    ) as mock_apply:
        worker._handle_reconcile_org_membership(conn, 9, _payload(), 0)
    mock_apply.assert_not_called()


def test_reconcile_also_revokes_a_pat_sourced_membership_of_a_user_missing_from_the_roster(
    pg_conn, tenant_id, gh_users
):
    """A membership created by pasting a PAT (source 'pat') mirrors GitHub too, so the worker's safety net must not skip it."""
    suffix = uuid.uuid4().hex[:8]
    gh_id = 970_000 + int(suffix[:4], 16)
    with pg_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (email, github_user_id) VALUES (%s, %s) RETURNING id", (f"pat-{suffix}@example.com", gh_id)
        )
        pat_user = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO memberships (tenant_id, user_id, role, source) VALUES (%s, %s, 'admin', 'pat')",
            (tenant_id, pat_user),
        )
    pg_conn.commit()
    try:
        members = [_roster_member("gh-admin", gh_users["admin"][1], "admin")]
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            org_membership_store.reconcile_github_memberships(cur, tenant_id=tenant_id, members=members)
        pg_conn.commit()
        assert pat_user not in _memberships(pg_conn, tenant_id, [pat_user])
    finally:
        pg_conn.rollback()
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute("DELETE FROM memberships WHERE user_id = %s", (pat_user,))
            pg_conn.commit()
            _purge_audit_logs("tenant_id = %s AND target = %s", (tenant_id, f"github_user:{gh_id}"))
            cur.execute("DELETE FROM users WHERE id = %s", (pat_user,))
        pg_conn.commit()


def test_without_the_2fa_overlay_only_listed_outside_collaborators_are_marked_outside(pg_conn, tenant_id):
    """#1688: a public-only roster lacks concealed members, so it must not mark them outside collaborators."""
    repo = f"acme/concealed-{uuid.uuid4().hex[:8]}"
    granted = datetime.now(timezone.utc)
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO repo_collaborators (tenant_id, repo, login, permission, source, is_outside_collaborator, granted_at) "
            "VALUES (%s, %s, 'concealed-member', 'admin', 'direct', NULL, %s), "
            "(%s, %s, 'listed-contractor', 'push', 'direct', NULL, %s), "
            "(%s, %s, 'public-member', 'push', 'direct', NULL, %s)",
            (tenant_id, repo, granted, tenant_id, repo, granted, tenant_id, repo, granted),
        )
    roster = {
        "members": [{"login": "public-member", "avatar_url": "a", "role": "admin"}],
        "two_factor_disabled_logins": None,  # overlay unavailable: the member list may be public-only
        "outside_logins": {"listed-contractor"},
    }

    with patch("worker.membership_reconcile.fetch_org_roster", return_value=roster), patch("worker.httpx.Client"):
        worker._handle_reconcile_org_membership(pg_conn, 150, _payload_for(tenant_id, "concealed-org"), 0)

    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT login, is_outside_collaborator FROM repo_collaborators WHERE tenant_id = %s AND repo = %s ORDER BY login",
            (tenant_id, repo),
        )
        rows = cur.fetchall()
    assert rows == [("concealed-member", None), ("listed-contractor", True), ("public-member", False)]
