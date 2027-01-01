"""Backfill of already-open Dependabot / code scanning / secret scanning alerts, and the per-(repo, kind) completeness record (#814)."""

import json
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import httpx
import psycopg
import pytest

import security_alerts_backfill as sab
import security_alerts_store
import worker
from _crypto import encrypt_job_token
from config import settings

_DB_URL = settings.database_url.get_secret_value().replace("postgresql+psycopg://", "postgresql://")
BASE = "https://api.github.com"


class _Resp:
    def __init__(self, body, status_code=200, links=None, headers=None):
        self._body, self.status_code, self.links, self.headers, self.text = body, status_code, links or {}, headers or {}, ""

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=MagicMock(), response=self)


class _Client:
    """Routes GETs by URL substring to a response or a list of responses (consumed in order)."""

    def __init__(self, routes):
        self.routes = {k: (list(v) if isinstance(v, list) else [v]) for k, v in routes.items()}
        self.calls = []

    def get(self, url, headers=None, params=None):
        self.calls.append(url)
        for fragment, queue in self.routes.items():
            if fragment in url:
                return queue.pop(0) if len(queue) > 1 else queue[0]
        raise AssertionError(f"no route for {url}")


def _alert(number, severity="critical", **extra):
    return {
        "number": number,
        "state": "open",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
        "security_advisory": {"severity": severity},
        "rule": {"severity": severity},
        **extra,
    }


# --- fetching ---

_NO_ANALYSIS = _Resp({"message": "no analysis found"}, status_code=404)


def test_fetch_open_alerts_follows_pages_and_treats_no_code_scanning_analysis_as_no_alerts():
    client = _Client({
        "acme/api/dependabot/alerts": [
            _Resp([_alert(1)], links={"next": {"url": f"{BASE}/repos/acme/api/dependabot/alerts?page=2"}}),
            _Resp([_alert(2)]),
        ],
        "acme/off/code-scanning/alerts": _NO_ANALYSIS,
    })

    assert [a["number"] for a in sab.fetch_open_alerts(client, BASE, {}, "acme/api", "dependabot")] == [1, 2]
    assert sab.fetch_open_alerts(client, BASE, {}, "acme/off", "code_scanning") == []


@pytest.mark.parametrize(
    "kind, response",
    [
        ("dependabot", _Resp({"message": "Not Found"}, status_code=404)),  # repo went private / left the installation
        ("code_scanning", _Resp({"message": "Not Found"}, status_code=404)),
        ("code_scanning", _Resp("<html>", status_code=404)),
        ("dependabot", _Resp({"message": "no analysis found"}, status_code=404)),  # only a code scanning answer
    ],
)
def test_any_other_404_is_unreadable_not_an_empty_list(kind, response):
    """#1688: a 404 that does not say "no analysis found" says nothing about the alerts, so it must not close them."""
    client = _Client({"alerts": response})
    with pytest.raises(httpx.HTTPStatusError) as exc:
        sab.fetch_open_alerts(client, BASE, {}, "acme/gone", kind)
    assert sab.is_unreadable(exc.value)


def test_a_404_body_that_is_not_json_is_not_a_missing_analysis():
    class _BadJson(_Resp):
        def json(self):
            raise ValueError("not json")

    assert sab._no_code_scanning_analysis(_BadJson(None, status_code=404)) is False


def test_an_invalid_token_is_not_unreadable():
    """#1688: a 401 (expired token) must fail the job, not be skipped like one repo it cannot read."""
    expired = httpx.HTTPStatusError("x", request=MagicMock(), response=_Resp({}, status_code=401))
    assert not sab.is_unreadable(expired)


def test_fetch_open_alerts_raises_for_other_failures_and_past_the_page_cap():
    forbidden = _Client({"dependabot/alerts": _Resp({}, status_code=403)})
    with pytest.raises(httpx.HTTPStatusError) as exc:
        sab.fetch_open_alerts(forbidden, BASE, {}, "acme/api", "dependabot")
    assert sab.is_unreadable(exc.value)

    server_error = _Client({"dependabot/alerts": _Resp({}, status_code=502)})
    with patch("backfill.time.sleep"), pytest.raises(httpx.HTTPStatusError) as exc:
        sab.fetch_open_alerts(server_error, BASE, {}, "acme/api", "dependabot")
    assert not sab.is_unreadable(exc.value)

    endless = _Client({"dependabot/alerts": _Resp([_alert(1)], links={"next": {"url": f"{BASE}/repos/acme/api/dependabot/alerts?page=2"}})})
    with pytest.raises(sab.IncompleteListing):
        sab.fetch_open_alerts(endless, BASE, {}, "acme/api", "dependabot")


def test_a_rate_limit_is_not_treated_as_unreadable():
    limited = httpx.HTTPStatusError("x", request=MagicMock(), response=_Resp({}, status_code=429))
    secondary = httpx.HTTPStatusError("x", request=MagicMock(), response=_Resp({}, status_code=403, headers={"Retry-After": "5"}))
    assert not sab.is_unreadable(limited) and not sab.is_unreadable(secondary)


def test_list_repos_for_an_org_and_a_personal_install():
    org_client = _Client({"/orgs/acme/repos": _Resp([{"full_name": "acme/api"}, {"full_name": "acme/web"}])})
    assert sab.list_repos(org_client, BASE, {}, "acme", "Organization") == ["acme/api", "acme/web"]

    user_client = _Client({"/installation/repositories": _Resp({"repositories": [{"full_name": "octo/dots"}]})})
    assert sab.list_repos(user_client, BASE, {}, "octo", "User") == ["octo/dots"]


# --- the job ---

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
    """A fresh tenant per test, so no cleanup is needed (the restricted role these tests run as in CI cannot
    DELETE from security_alerts or security_alert_syncs)."""
    email = f"s814-alert-backfill-{uuid.uuid4().hex}@example.com"
    with pg_conn.cursor() as cur:
        cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING id", (email,))
        user_id = cur.fetchone()[0]
        cur.execute("INSERT INTO tenants (kind, personal_user_id) VALUES ('personal', %s) RETURNING id", (user_id,))
        result = cur.fetchone()[0]
    pg_conn.commit()
    return result


def _payload(tenant_id, account_type="Organization", token="ghs_secret"):
    enc = encrypt_job_token(token, settings.job_secret_key.get_secret_value())
    return json.dumps({"tenant_id": tenant_id, "account_login": "acme", "account_type": account_type, "token": enc})


def _run(pg_conn, client, tenant_id, retry_count=0):
    with patch("worker.httpx.Client") as cls, patch("backfill.time.sleep"):
        cls.return_value.__enter__ = MagicMock(return_value=client)
        cls.return_value.__exit__ = MagicMock(return_value=False)
        worker._handle_backfill_security_alerts(pg_conn, 4242, _payload(tenant_id), retry_count)


def _rows(conn, tenant_id):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT repo, kind, number, severity, alert_notified_at FROM security_alerts WHERE tenant_id = %s ORDER BY repo, kind, number", (tenant_id,))
        alerts = cur.fetchall()
        cur.execute("SELECT repo, kind FROM security_alert_syncs WHERE tenant_id = %s ORDER BY repo, kind", (tenant_id,))
        return alerts, cur.fetchall()


def _routes(**over):
    routes = {
        "/orgs/acme/repos": _Resp([{"full_name": "acme/api"}, {"full_name": "acme/locked"}]),
        "acme/api/dependabot/alerts": _Resp([_alert(1), _alert(2, "low")]),
        "acme/api/code-scanning/alerts": _NO_ANALYSIS,  # code scanning never ran on this repo
        "acme/locked/dependabot/alerts": _Resp({}, status_code=403),  # the token cannot read these
        "acme/locked/code-scanning/alerts": _Resp([_alert(7, "error")]),
        "secret-scanning/alerts": _Resp({"message": "Secret scanning is disabled"}, status_code=404),
    }
    routes.update(over)
    return routes


def test_job_stores_open_alerts_and_records_only_the_lists_it_read_in_full(pg_conn, tenant_id):
    _run(pg_conn, _Client(_routes()), tenant_id)

    alerts, synced = _rows(pg_conn, tenant_id)
    assert [(r, k, n) for r, k, n, _s, _a in alerts] == [
        ("acme/api", "dependabot", 1), ("acme/api", "dependabot", 2), ("acme/locked", "code_scanning", 7),
    ]
    # api: dependabot read, code scanning "no analysis found" (=> complete with zero alerts); locked: dependabot 403 => NOT recorded
    assert synced == [("acme/api", "code_scanning"), ("acme/api", "dependabot"), ("acme/locked", "code_scanning")]


def test_backfilled_alerts_are_marked_announced_so_the_alert_sweep_does_not_flood_destinations(pg_conn, tenant_id):
    _run(pg_conn, _Client(_routes()), tenant_id)

    alerts, _ = _rows(pg_conn, tenant_id)
    assert all(announced is not None for *_rest, announced in alerts)


def test_an_alert_created_within_the_last_hour_is_left_for_the_alert_sweep_to_announce(pg_conn, tenant_id):
    from datetime import datetime, timedelta, timezone

    fresh = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    routes = _routes(**{"acme/api/dependabot/alerts": _Resp([_alert(1, created_at=fresh), _alert(2)])})

    _run(pg_conn, _Client(routes), tenant_id)

    announced = {n: a for repo, kind, n, _s, a in _rows(pg_conn, tenant_id)[0] if (repo, kind) == ("acme/api", "dependabot")}
    assert announced[1] is None  # created minutes ago: its webhook may not have been processed yet
    assert announced[2] is not None  # long-standing: not "new"


def test_backfill_stamps_sla_notified_for_alerts_of_either_kind_already_past_their_window(pg_conn, tenant_id):
    from datetime import datetime, timedelta, timezone

    inside = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")  # critical window is 7d
    critical_rule = {"rule": {"security_severity_level": "critical", "severity": "error"}}
    routes = _routes(**{
        "acme/api/dependabot/alerts": _Resp([_alert(1), _alert(2, created_at=inside), _alert(3, "low")]),
        "acme/locked/code-scanning/alerts": _Resp([_alert(7, "error"), _alert(8, **critical_rule), _alert(9, created_at=inside, **critical_rule)]),
    })

    _run(pg_conn, _Client(routes), tenant_id)

    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT kind, number, sla_notified_at FROM security_alerts WHERE tenant_id = %s", (tenant_id,))
        stamped = {(k, n): a is not None for k, n, a in cur.fetchall()}
    assert stamped[("dependabot", 1)] is True  # old critical: already breached
    assert stamped[("dependabot", 2)] is False  # 2 days old: still inside the 7-day window, breaches later
    assert stamped[("dependabot", 3)] is False  # low severity has no SLA window
    # A long-standing code-scanning alert is as past its (own) window as a Dependabot one: without the stamp the
    # SLA sweep would announce the whole backlog at once (#1273).
    assert stamped[("code_scanning", 8)] is True  # old critical code-scanning alert: past its own 7-day window
    assert stamped[("code_scanning", 9)] is False  # still inside it
    assert stamped[("code_scanning", 7)] is False  # no security severity tier, so no window


def test_the_sla_windows_are_read_per_alert_kind_from_their_own_config_keys():
    config = {"dependabot_sla_critical_days": "3", "code_scanning_sla_critical_days": "10", "code_scanning_sla_high_days": "oops"}
    windows = sab.sla_windows(lambda key, default: config.get(key, default))
    assert windows == {"dependabot": {"critical": 3, "high": 30}, "code_scanning": {"critical": 10, "high": 30}}


def _insert_open_alert(conn, tenant_id, number, ingested_offset_sql, updated_offset_sql="now() - interval '1 minute'"):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, severity, created_at, updated_at, ingested_at) "
            f"VALUES (%s, 'acme/api', 'dependabot', %s, 'open', 'critical', now(), {updated_offset_sql}, {ingested_offset_sql})",
            (tenant_id, number),
        )
    conn.commit()


def _state(conn, tenant_id, number):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT state FROM security_alerts WHERE tenant_id = %s AND repo = 'acme/api' AND kind = 'dependabot' AND number = %s", (tenant_id, number))
        return cur.fetchone()[0]


def test_a_complete_listing_closes_stored_open_alerts_it_no_longer_contains(pg_conn, tenant_id):
    _insert_open_alert(pg_conn, tenant_id, 99, "now() - interval '1 day'")  # stored long ago; its close webhook was missed
    _insert_open_alert(pg_conn, tenant_id, 98, "now() + interval '1 hour'")  # stored after the listing began

    _run(pg_conn, _Client(_routes()), tenant_id)  # api/dependabot lists only #1 and #2

    assert _state(pg_conn, tenant_id, 99) == "fixed"
    assert _state(pg_conn, tenant_id, 98) == "open"  # newer than what was read: left alone
    assert _state(pg_conn, tenant_id, 1) == "open"  # still listed


def test_an_alert_reopened_by_a_webhook_while_the_listing_was_read_stays_open(pg_conn, tenant_id):
    # Stored long ago (old ingested_at) but updated by a reopen webhook after the listing began.
    _insert_open_alert(pg_conn, tenant_id, 97, "now() - interval '1 day'", "now() + interval '1 hour'")

    _run(pg_conn, _Client(_routes()), tenant_id)

    assert _state(pg_conn, tenant_id, 97) == "open"


def _insert_alert_in(conn, tenant_id, repo, number):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "INSERT INTO security_alerts (tenant_id, repo, kind, number, state, severity, created_at, updated_at, ingested_at) "
            "VALUES (%s, %s, 'dependabot', %s, 'open', 'critical', now(), now() - interval '1 minute', now() - interval '1 day')",
            (tenant_id, repo, number),
        )
    conn.commit()


def _state_in(conn, tenant_id, repo, number):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute("SELECT state FROM security_alerts WHERE tenant_id = %s AND repo = %s AND number = %s", (tenant_id, repo, number))
        return cur.fetchone()[0]


def test_open_alerts_of_a_repo_that_left_the_listing_are_closed_but_other_accounts_are_not(pg_conn, tenant_id):
    _insert_alert_in(pg_conn, tenant_id, "acme/old-name", 5)  # renamed away: no longer listed
    _insert_alert_in(pg_conn, tenant_id, "other/elsewhere", 6)  # another account's repo on the same tenant

    _run(pg_conn, _Client(_routes()), tenant_id)

    assert _state_in(pg_conn, tenant_id, "acme/old-name", 5) == "fixed"
    assert _state_in(pg_conn, tenant_id, "other/elsewhere", 6) == "open"
    assert _state_in(pg_conn, tenant_id, "acme/api", 1) == "open"  # still listed


def test_a_listing_read_with_a_pasted_token_closes_nothing(pg_conn, tenant_id):
    _insert_alert_in(pg_conn, tenant_id, "acme/old-name", 5)  # a PAT may simply not see this repo
    with patch("worker.httpx.Client") as cls, patch("backfill.time.sleep"):
        cls.return_value.__enter__ = MagicMock(return_value=_Client(_routes()))
        cls.return_value.__exit__ = MagicMock(return_value=False)
        worker._handle_backfill_security_alerts(pg_conn, 4243, _payload(tenant_id, token="ghp_pat"), 0)

    assert _state_in(pg_conn, tenant_id, "acme/old-name", 5) == "open"


def test_a_repo_listing_cut_off_at_the_cap_closes_nothing(pg_conn, tenant_id, monkeypatch):
    _insert_alert_in(pg_conn, tenant_id, "acme/old-name", 5)
    monkeypatch.setattr(sab, "_MAX_REPOS", 2)  # the two listed repos fill the cap, so more may exist

    _run(pg_conn, _Client(_routes()), tenant_id)

    assert _state_in(pg_conn, tenant_id, "acme/old-name", 5) == "open"


def test_a_list_that_could_not_be_read_closes_nothing(pg_conn, tenant_id):
    _insert_open_alert(pg_conn, tenant_id, 99, "now() - interval '1 day'")
    routes = _routes(**{"acme/api/dependabot/alerts": _Resp({}, status_code=403)})  # unreadable: not a complete listing

    _run(pg_conn, _Client(routes), tenant_id)

    assert _state(pg_conn, tenant_id, 99) == "open"


def test_rerunning_is_idempotent_and_leaves_an_existing_alerts_announced_state_alone(pg_conn, tenant_id):
    _run(pg_conn, _Client(_routes()), tenant_id)
    first, _ = _rows(pg_conn, tenant_id)
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        # a webhook-ingested alert that was never announced must stay un-announced when the backfill sees it
        cur.execute("UPDATE security_alerts SET alert_notified_at = NULL WHERE tenant_id = %s AND number = 2", (tenant_id,))
    pg_conn.commit()

    _run(pg_conn, _Client(_routes()), tenant_id)

    second, synced = _rows(pg_conn, tenant_id)
    assert len(second) == len(first) == 3 and len(synced) == 3
    assert [a for *_r, a in second if a is None] != []  # number 2 kept its NULL: only newly inserted rows are stamped


def _processing_job(worker_db, tenant_id, payload, retry_count):
    # The handler fences updates on both status and retry count. Give it a real claim.
    conn, created_ids = worker_db
    job_id, = conn.execute(
        "INSERT INTO jobs (tenant_id, job_type, payload, status, retry_count) "
        "VALUES (%s, 'github.backfill_security_alerts', %s, 'processing', %s) RETURNING id",
        (tenant_id, payload, retry_count),
    ).fetchone()
    created_ids.append(job_id)
    conn.commit()
    return job_id


@pytest.mark.parametrize(("step", "error"), [
    ("fetch_open_alerts", httpx.RequestError),
    ("list_repos", sab.IncompleteListing),
    ("mark_synced", psycopg.Error),
])
def test_backfill_requeues_with_a_redacted_reason(worker_db, pg_conn, tenant_id, step, error):
    payload = _payload(tenant_id)
    retry_count = 2
    job_id = _processing_job(worker_db, tenant_id, payload, retry_count)
    with patch("worker.httpx.Client") as cls, patch.object(sab, step, side_effect=error("interrupted: Bearer test-only")):
        cls.return_value.__enter__.return_value = _Client(_routes())
        worker._handle_backfill_security_alerts(worker_db[0], job_id, payload, retry_count)

    # Read through another connection so an uncommitted retry cannot pass.
    status, retries, reason, stored = pg_conn.execute(
        "SELECT status, retry_count, result, payload FROM jobs WHERE id = %s", (job_id,),
    ).fetchone()
    assert (status, retries) == ("queued", retry_count + 1)
    assert reason == "interrupted: [redacted]"
    assert json.loads(stored) == json.loads(payload)
    # mark_synced fails after the alerts have been written. The retry must roll those writes back.
    assert _rows(pg_conn, tenant_id) == ([], [])


def test_invalid_backfill_payload_fails_without_retrying(worker_db, pg_conn, tenant_id):
    invalid = json.loads(_payload(tenant_id))
    del invalid["account_login"]
    payload = json.dumps(invalid)
    job_id = _processing_job(worker_db, tenant_id, payload, 0)
    with patch("worker.httpx.Client") as client:
        worker._handle_backfill_security_alerts(worker_db[0], job_id, payload, 0)
    client.assert_not_called()

    status, retries, reason, stored = pg_conn.execute(
        "SELECT status, retry_count, result, payload FROM jobs WHERE id = %s", (job_id,),
    ).fetchone()
    assert (status, retries) == ("failed", 0)
    assert "account_login" in reason and invalid["token"] not in reason
    assert "token" not in json.loads(stored)


def test_nothing_is_recorded_when_a_rate_limit_interrupts_the_run(pg_conn, tenant_id):
    routes = _routes(**{"acme/api/dependabot/alerts": _Resp({}, status_code=429)})

    _run(pg_conn, _Client(routes), tenant_id)

    alerts, synced = _rows(pg_conn, tenant_id)
    assert alerts == [] and synced == []  # the job is requeued whole; no partial completeness claim


def test_a_retry_resumes_after_the_repos_an_earlier_attempt_finished(pg_conn, tenant_id):
    # The job row is not inserted by these tests, so its enqueue time is supplied: anything synced since counts.
    from datetime import datetime, timezone

    enqueued = datetime.now(timezone.utc) - timedelta(minutes=5)
    api_secrets = {"acme/api/secret-scanning/alerts": _Resp([])}
    rate_limited = _routes(**{"acme/locked/dependabot/alerts": _Resp({}, status_code=429)})
    # Listed before the catch-all secret route, so the fake client matches it first.
    rate_limited = {**api_secrets, **rate_limited}
    with patch.object(sab, "job_created_at", return_value=enqueued):
        _run(pg_conn, _Client(rate_limited), tenant_id)

    # The first repo was committed before the second one hit the limit.
    _alerts, synced = _rows(pg_conn, tenant_id)
    assert synced == [("acme/api", "code_scanning"), ("acme/api", "dependabot"), ("acme/api", "secret_scanning")]

    retry = _Client(_routes())
    with patch.object(sab, "job_created_at", return_value=enqueued):
        _run(pg_conn, retry, tenant_id, retry_count=1)

    assert not [u for u in retry.calls if "acme/api/" in u]  # acme/api is not read again
    _alerts, synced = _rows(pg_conn, tenant_id)
    assert ("acme/locked", "code_scanning") in synced


# --- #1688 ---

def test_a_404_alert_list_closes_nothing_and_is_not_recorded_complete(pg_conn, tenant_id):
    _insert_open_alert(pg_conn, tenant_id, 99, "now() - interval '1 day'")

    _run(pg_conn, _Client(_routes(**{"acme/api/dependabot/alerts": _Resp({"message": "Not Found"}, status_code=404)})), tenant_id)

    assert _state(pg_conn, tenant_id, 99) == "open"
    _alerts, synced = _rows(pg_conn, tenant_id)
    assert ("acme/api", "dependabot") not in synced


def test_an_expired_token_fails_the_job_instead_of_finishing_done(pg_conn, tenant_id):
    routes = _routes(**{"acme/api/dependabot/alerts": _Resp({"message": "Bad credentials"}, status_code=401)})
    with patch.object(worker, "_mark_failed") as failed, patch.object(worker, "_mark_done") as done:
        _run(pg_conn, _Client(routes), tenant_id)

    done.assert_not_called()
    assert "401" in failed.call_args.args[2]
    assert _rows(pg_conn, tenant_id) == ([], [])


def test_db_now_reads_the_database_clock_and_leaves_no_transaction_open(pg_conn):
    value = sab.db_now(pg_conn)
    assert value.tzinfo is not None
    assert pg_conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with pg_conn.cursor() as cur:
        cur.execute("SELECT clock_timestamp() >= %s", (value,))
        assert cur.fetchone()[0] is True
    pg_conn.rollback()


def _updated_at(conn, tenant_id, number):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT state, updated_at FROM security_alerts WHERE tenant_id = %s AND repo = 'acme/api' AND number = %s",
            (tenant_id, number),
        )
        return cur.fetchone()


def test_a_close_is_stamped_with_the_listing_start_so_a_later_reopen_webhook_still_applies(pg_conn, tenant_id):
    """#1688: stamping the close with the commit time made a reopen GitHub stamped in between look older than the
    close, and the webhook upsert dropped it."""
    _insert_open_alert(pg_conn, tenant_id, 96, "now() - interval '1 day'", "now() - interval '1 day'")
    with pg_conn.cursor() as cur:
        cur.execute("SELECT now() - interval '1 hour'")
        fetched_before = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        sab.close_missing(cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", open_numbers=[], fetched_before=fetched_before)
    pg_conn.commit()

    assert _updated_at(pg_conn, tenant_id, 96) == ("fixed", fetched_before)

    reopened_at = fetched_before + timedelta(minutes=30)  # after the listing began, before "now"
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        security_alerts_store.upsert_security_alert(
            cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", number=96, state="open",
            severity="critical", details={}, created_at=reopened_at, updated_at=reopened_at,
        )
    pg_conn.commit()

    assert _updated_at(pg_conn, tenant_id, 96) == ("open", reopened_at)


def test_closing_an_unlisted_repo_is_stamped_with_the_listing_start(pg_conn, tenant_id):
    _insert_open_alert(pg_conn, tenant_id, 95, "now() - interval '1 day'", "now() - interval '1 day'")
    with pg_conn.cursor() as cur:
        cur.execute("SELECT now() - interval '1 hour'")
        fetched_before = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        sab.close_unlisted_repos(
            cur, tenant_id=tenant_id, account_login="acme", listed_repos=["acme/other"], fetched_before=fetched_before
        )
    pg_conn.commit()

    assert _updated_at(pg_conn, tenant_id, 95) == ("fixed", fetched_before)


def test_a_sync_close_is_marked_and_a_later_webhook_for_the_alert_clears_the_mark(pg_conn, tenant_id):
    """The burn-down keeps a closure the sync only inferred out of its fix times; GitHub's own word replaces the mark."""
    _insert_open_alert(pg_conn, tenant_id, 97, "now() - interval '2 days'", "now() - interval '2 days'")
    with pg_conn.cursor() as cur:
        cur.execute("SELECT now() - interval '1 hour'")
        fetched_before = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        sab.close_missing(cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", open_numbers=[], fetched_before=fetched_before)
    pg_conn.commit()

    def marked():
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute("SELECT details FROM security_alerts WHERE tenant_id = %s AND repo = 'acme/api' AND number = 97", (tenant_id,))
            return cur.fetchone()[0].get("closed_by_sync")

    assert marked() is True

    # GitHub's own close happened before the sync noticed, so it is older than the inferred stamp.
    confirmed_at = fetched_before - timedelta(minutes=30)
    with pg_conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        security_alerts_store.upsert_security_alert(
            cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", number=97, state="fixed",
            severity="critical", details={}, created_at=fetched_before - timedelta(days=2), updated_at=confirmed_at,
        )
    pg_conn.commit()

    assert marked() is None



def _state_and_mark(conn, tenant_id, number):
    with conn.cursor() as cur:
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        cur.execute(
            "SELECT state, details ? 'closed_by_sync' FROM security_alerts "
            "WHERE tenant_id = %s AND repo = 'acme/api' AND kind = 'dependabot' AND number = %s",
            (tenant_id, number),
        )
        return cur.fetchone()


def test_an_alert_closed_while_its_repo_was_unlisted_reopens_when_listed_again(pg_conn, tenant_id):
    """#2200: GitHub's updated_at is older than the inferred close, so the listing itself must count as newer."""
    _run(pg_conn, _Client(_routes()), tenant_id)
    _run(pg_conn, _Client(_routes(**{"/orgs/acme/repos": _Resp([{"full_name": "acme/locked"}])})), tenant_id)
    assert _state_and_mark(pg_conn, tenant_id, 1) == ("fixed", True)

    _run(pg_conn, _Client(_routes()), tenant_id)

    assert _state_and_mark(pg_conn, tenant_id, 1) == ("open", False)


@pytest.mark.parametrize(
    "listed_offset",
    [None, timedelta(hours=-1)],
    ids=["late-webhook", "listing-read-before-the-close"],
)
def test_a_sync_close_is_not_reopened_by_older_evidence(pg_conn, tenant_id, listed_offset):
    _insert_open_alert(pg_conn, tenant_id, 98, "now() - interval '2 days'", "now() - interval '2 days'")
    with pg_conn.cursor() as cur:
        cur.execute("SELECT now()")
        closed_at = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        sab.close_missing(cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", open_numbers=[], fetched_before=closed_at)
        old = closed_at - timedelta(days=1)
        security_alerts_store.upsert_security_alert(
            cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", number=98, state="open",
            severity="critical", details={}, created_at=old, updated_at=old,
            listed_at=None if listed_offset is None else closed_at + listed_offset,
        )
    pg_conn.commit()

    assert _state_and_mark(pg_conn, tenant_id, 98) == ("fixed", True)


def test_a_listing_does_not_reopen_an_alert_github_itself_closed(pg_conn, tenant_id):
    _insert_open_alert(pg_conn, tenant_id, 99, "now() - interval '2 days'", "now() - interval '2 days'")
    with pg_conn.cursor() as cur:
        cur.execute("SELECT now()")
        now_ = cur.fetchone()[0]
        cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
        for state, at, listed_at in (("fixed", now_ - timedelta(hours=1), None), ("open", now_ - timedelta(days=1), now_)):
            security_alerts_store.upsert_security_alert(
                cur, tenant_id=tenant_id, repo="acme/api", kind="dependabot", number=99, state=state,
                severity="critical", details={}, created_at=now_ - timedelta(days=2), updated_at=at, listed_at=listed_at,
            )
    pg_conn.commit()

    assert _state_and_mark(pg_conn, tenant_id, 99) == ("fixed", False)


def test_open_secret_alerts_are_stored_announced_and_never_carry_the_secret(pg_conn, tenant_id):
    seen = {}

    class _Recording(_Client):
        def get(self, url, headers=None, params=None):
            seen[url] = dict(params or {})
            return super().get(url, headers, params)

    def row():
        with pg_conn.cursor() as cur:
            cur.execute(f"SET app.tenant_id = {int(tenant_id)}")
            cur.execute(
                "SELECT state, details::text, alert_notified_at FROM security_alerts "
                "WHERE tenant_id = %s AND repo = 'acme/api' AND kind = 'secret_scanning'",
                (tenant_id,),
            )
            return cur.fetchone()

    secret = {"number": 3, "state": "open", "secret_type": "aws_key", "secret": "AKIA-LITERAL",
              "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z"}
    _run(pg_conn, _Recording(_routes(**{"secret-scanning/alerts": _Resp([secret])})), tenant_id)

    assert seen[f"{BASE}/repos/acme/api/secret-scanning/alerts"]["hide_secret"] == "true"
    assert ("acme/api", "secret_scanning") in _rows(pg_conn, tenant_id)[1]
    state, details, announced = row()
    assert state == "open" and announced is not None
    assert "aws_key" in details and "AKIA-LITERAL" not in details

    # Missing from the list is not proof it was resolved (the list leaves out generic patterns).
    _run(pg_conn, _Client(_routes(**{"secret-scanning/alerts": _Resp([])})), tenant_id)
    assert row()[0] == "open"

    # GitHub listing it as resolved is proof (the webhook for that was missed).
    resolved = {**secret, "state": "resolved", "resolution": "revoked", "updated_at": "2026-01-03T00:00:00Z"}

    class _Resolved(_Recording):
        def get(self, url, headers=None, params=None):
            resp = super().get(url, headers, params)
            return _Resp(resolved) if url.endswith("/secret-scanning/alerts/3") else resp

    _run(pg_conn, _Resolved(_routes(**{"secret-scanning/alerts": _Resp([])})), tenant_id)
    assert seen[f"{BASE}/repos/acme/api/secret-scanning/alerts/3"] == {"hide_secret": "true"}
    assert row()[0] == "resolved"
    _run(pg_conn, _Client(_routes(**{"secret-scanning/alerts": _Resp([{**secret, "updated_at": "2026-01-04T00:00:00Z"}])})), tenant_id)

    # A repo that left the listing altogether does close it.
    _run(pg_conn, _Client(_routes(**{"/orgs/acme/repos": _Resp([{"full_name": "acme/locked"}])})), tenant_id)
    assert row()[0] == "resolved"
